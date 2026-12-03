#!/usr/bin/env python3
"""
Build, pin, fetch and check the RUI3 framework packages used by this platform.

The upstream RUI3 BSP repositories ship no PlatformIO manifest, so each
upstream release tag is repackaged once: the tag's source tree, a package.json,
and the changes from bsp_patches.py, as one .tar.gz per MCU
family. The tarballs are published as assets of a "bsp-<upstream tag>" GitHub
release of this repository, and platform.json points at those assets.

Published files never change. To repackage a tag that already has a release
(a packaging fix), give a packaging revision of 2 or more: --revision 2 gives
release bsp-v4.3.0_400-2, assets framework-rui3-<family>-v4.3.0_400-2.tar.gz
and package version 4.3.0+400.2. A revision always covers all three families.

  package       build the framework tarballs for an upstream tag into dist/
  pin           point platform.json at the release assets for an upstream tag
  pinned        print the upstream tag (and revision) platform.json points at
  release-name  print the release tag for an upstream tag and revision
  fetch         download published tarballs and check their SHA-256
  compare       compare two folders of tarballs member by member
  notes         write release notes for a folder of freshly built tarballs
  upstream      list upstream tags newer than the pinned one

Examples:

  python tools/bsp.py package --tag v4.3.0_400
  python tools/bsp.py package --tag v4.3.0_400 --git-root ~/src/rui3
  python tools/bsp.py pin --tag v4.3.0_400 --platform-version 4.3.0
  python tools/bsp.py fetch --pinned --out published
  python tools/bsp.py compare dist published --tag v4.3.0_400
  python tools/bsp.py notes --tag v4.3.0_400 --dist dist
  python tools/bsp.py upstream

Standard library only. Packaging is supported on Linux and macOS (the release
workflow runs it on Ubuntu), not on Windows, where it is not tested; the unit
tests still run there. upstream also needs git on the PATH.
"""

import argparse
import gzip
import hashlib
import io
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bsp_patches  # noqa: E402

PLATFORM_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Where the repackaged framework tarballs are published. Changing the
# repository name only needs an edit here (or --repo) and a new `pin`.
DEFAULT_RELEASE_REPO = "RAKWireless/platform-rakwireless-rui3"

MCU_FAMILIES = {
    "stm32wle": {
        "package": "framework-rui3-stm32wle",
        "upstream": "RAKWireless/RAK-STM32-RUI",
        "core": "STM32WLE",
        "title": "RAKwireless RUI3 BSP for STM32WLE5 (RAK3172 family)",
        "keywords": ["rui3", "rakwireless", "stm32wle", "rak3172", "lorawan"],
    },
    "nrf52": {
        "package": "framework-rui3-nrf52",
        "upstream": "RAKWireless/RAK-nRF52-RUI",
        "core": "nRF5",
        "title": "RAKwireless RUI3 BSP for nRF52840 (RAK4631 family)",
        "keywords": ["rui3", "rakwireless", "nrf52", "rak4631", "lorawan", "ble"],
    },
    "apollo3": {
        "package": "framework-rui3-apollo3",
        "upstream": "RAKWireless/RAK-APOLLO3-RUI",
        "core": "apollo3",
        "title": "RAKwireless RUI3 BSP for Apollo3 (RAK11720)",
        "keywords": ["rui3", "rakwireless", "apollo3", "rak11720", "lorawan", "ble"],
    },
}

# The deepest path a package may hold, in characters below its root. PlatformIO
# unpacks a package into <core folder>\.cache\tmp\pkg-installing-XXXXXXXX\, 36
# characters below its core folder, and with long paths turned off (the
# Windows default) no path may exceed 259 characters. This budget leaves
# 259 - 36 - 150 = 73 characters for the core folder: with the default
# C:\Users\<user>\.platformio, user names of up to 52 characters. platform.py
# holds the same value, to stop before an install that would fail.
PACKAGE_PATH_BUDGET = 150
# Windows creates a folder only if an 8.3 file name (12 characters) would
# still fit below it, so folders get 12 characters less than files.
WINDOWS_FOLDER_RESERVE = 12

# Device names that Windows reserves in every folder, also with an extension
# (NUL.txt and nul.tar.gz both open the NUL device), as listed in Microsoft's
# "Naming Files, Paths, and Namespaces"; compared without case.
WINDOWS_RESERVED_NAMES = frozenset(
    ["CON", "PRN", "AUX", "NUL"]
    + ["COM" + c for c in "0123456789\u00b9\u00b2\u00b3"]
    + ["LPT" + c for c in "0123456789\u00b9\u00b2\u00b3"])
# Characters a Windows file name cannot hold. The backslash is a separator
# there, so a name containing one would unpack into another folder.
WINDOWS_FORBIDDEN_CHARS = frozenset('<>:"|?*\\') | frozenset(chr(c) for c in range(32))

TAG_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)_(\d+)$")
# bsp-<upstream tag>, or bsp-<upstream tag>-<revision> for a repackaging. The
# first packaging has no revision, so a revision is 2 or more.
RELEASE_TAG_RE = re.compile(r"^bsp-(v\d+\.\d+\.\d+_\d+)(?:-([1-9]\d*))?$")
RELEASE_URL_RE = re.compile(r"^https://github\.com/([^/]+/[^/]+)/releases/download/([^/]+)/([^/]+)$")


def parse_tag(tag):
    """Split an upstream tag such as v4.3.0_400 into (version, build)."""
    m = TAG_RE.match(tag or "")
    if not m:
        raise SystemExit("error: unexpected upstream tag format %r (expected vX.Y.Z_NNN)" % tag)
    return "%s.%s.%s" % m.group(1, 2, 3), int(m.group(4))


def tag_key(tag):
    """(major, minor, patch, build) of an upstream tag, for ordering."""
    m = TAG_RE.match(tag)
    if not m:
        raise SystemExit("error: unexpected upstream tag format %r (expected vX.Y.Z_NNN)" % tag)
    return tuple(int(g) for g in m.groups())


def check_revision(revision):
    """None, or a packaging revision of 2 or more."""
    if revision is None:
        return None
    if isinstance(revision, str):
        if not revision.strip():
            return None
        if not revision.strip().isdigit():
            raise SystemExit("error: packaging revision must be a number, got %r" % revision)
    revision = int(revision)
    if revision < 2:
        raise SystemExit("error: packaging revision must be 2 or more (the first packaging "
                         "of a tag has none), got %d" % revision)
    return revision


def _suffix(revision):
    return "" if revision is None else "-%d" % revision


def package_version(tag, revision=None):
    # The build number goes into semver build metadata: several upstream
    # builds share one X.Y.Z (v4.3.0_394 and v4.3.0_400, for instance). A
    # packaging revision is a second build-metadata field.
    version, build = parse_tag(tag)
    if revision is None:
        return "%s+%d" % (version, build)
    return "%s+%d.%d" % (version, build, revision)


def asset_name(family, tag, revision=None):
    return "%s-%s%s.tar.gz" % (MCU_FAMILIES[family]["package"], tag, _suffix(revision))


def release_tag(tag, revision=None):
    return "bsp-%s%s" % (tag, _suffix(revision))


def parse_release_tag(name):
    """Split a release tag such as bsp-v4.3.0_400-2 into (upstream tag, revision)."""
    m = RELEASE_TAG_RE.match(name or "")
    if not m:
        raise SystemExit("error: unexpected BSP release tag %r (expected bsp-vX.Y.Z_NNN "
                         "or bsp-vX.Y.Z_NNN-<revision>, revision 2 or more)" % name)
    revision = int(m.group(2)) if m.group(2) else None
    return m.group(1), check_revision(revision)


def asset_url(repo, family, tag, revision=None):
    return "https://github.com/%s/releases/download/%s/%s" % (
        repo, release_tag(tag, revision), asset_name(family, tag, revision))


def log(msg):
    print(msg, flush=True)


def err(msg):
    print(msg, file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# Fetching the upstream tree
# ---------------------------------------------------------------------------

def missing_members(names, dest):
    """The archive member names that are not under dest with exactly that spelling.

    A filesystem that ignores case (macOS and Windows by default) unpacks
    SPI.h and spi.h of one folder into a single file, and Foo/ and foo/ into
    one folder, without any error. The tree left behind would then pass the
    Windows checks with a file missing, so the loss has to be caught where it
    happens, while the archive still holds both names.
    """
    present = set()
    for dirpath, dirnames, filenames in os.walk(dest):
        rel = os.path.relpath(dirpath, dest)
        prefix = "" if rel == "." else "/".join(rel.split(os.sep)) + "/"
        present.update(prefix + name for name in dirnames + filenames)
    return sorted(name for name in (posixpath.normpath(n) for n in names)
                  if name != "." and name not in present)


def _safe_extract(tar, dest):
    if hasattr(tarfile, "data_filter"):
        tar.extractall(dest, filter="data")
    else:
        dest_real = os.path.realpath(dest)
        for member in tar.getmembers():
            target = os.path.realpath(os.path.join(dest, member.name))
            if not (target == dest_real or target.startswith(dest_real + os.sep)):
                raise SystemExit("error: archive member escapes destination: %s" % member.name)
            if member.issym() or member.islnk():
                link = os.path.realpath(os.path.join(os.path.dirname(target), member.linkname))
                if not link.startswith(dest_real + os.sep):
                    raise SystemExit("error: archive link escapes destination: %s" % member.name)
        tar.extractall(dest)
    lost = missing_members([m.name for m in tar.getmembers()], dest)
    if lost:
        raise SystemExit("\n".join(
            ["error: unpacking the upstream archive lost %d members, most likely names that "
             "differ only in case, which this filesystem stores as one file or folder:" % len(lost)]
            + ["    %s" % name for name in lost[:20]]
            + (["    ... and %d more" % (len(lost) - 20)] if len(lost) > 20 else [])
            + ["Package with the temporary folder (TMPDIR) on a case-sensitive filesystem, "
               "as on Linux, where the release workflow packages."]))


def _single_root(path):
    entries = os.listdir(path)
    if len(entries) == 1 and os.path.isdir(os.path.join(path, entries[0])):
        return os.path.join(path, entries[0])
    return path


def fetch_from_github(upstream, tag, workdir):
    url = "https://github.com/%s/archive/refs/tags/%s.tar.gz" % (upstream, tag)
    archive = os.path.join(workdir, "upstream.tar.gz")
    log("  downloading %s" % url)
    with urllib.request.urlopen(url) as resp, open(archive, "wb") as out:
        shutil.copyfileobj(resp, out, length=1 << 20)
    extract_dir = os.path.join(workdir, "src")
    os.makedirs(extract_dir)
    with tarfile.open(archive, "r:gz") as tar:
        # GitHub archives carry the commit id in the pax global header, which
        # is only parsed once the first member has been read.
        mtime = next((m.mtime for m in tar if m.isfile()), 0)
        commit = tar.pax_headers.get("comment")
    with tarfile.open(archive, "r:gz") as tar:
        _safe_extract(tar, extract_dir)
    os.remove(archive)
    return _single_root(extract_dir), commit, mtime


def fetch_from_git(git_dir, tag, workdir):
    log("  exporting %s from %s" % (tag, git_dir))
    commit = subprocess.run(
        ["git", "-C", git_dir, "rev-parse", "%s^{commit}" % tag],
        check=True, capture_output=True, text=True).stdout.strip()
    mtime = int(subprocess.run(
        ["git", "-C", git_dir, "log", "-1", "--format=%ct", commit],
        check=True, capture_output=True, text=True).stdout.strip())
    archive = os.path.join(workdir, "upstream.tar")
    with open(archive, "wb") as out:
        subprocess.run(["git", "-C", git_dir, "archive", "--format=tar", commit],
                       check=True, stdout=out)
    extract_dir = os.path.join(workdir, "src")
    os.makedirs(extract_dir)
    with tarfile.open(archive, "r:") as tar:
        _safe_extract(tar, extract_dir)
    os.remove(archive)
    return extract_dir, commit, mtime


# ---------------------------------------------------------------------------
# Packaging
# ---------------------------------------------------------------------------

def write_manifest(root, family, tag, commit, revision=None):
    info = MCU_FAMILIES[family]
    description = "%s, repackaged for PlatformIO from %s tag %s." % (
        info["title"], info["upstream"], tag)
    rui3 = {"upstream_tag": tag, "upstream_commit": commit}
    if revision is not None:
        description = description[:-1] + " (packaging revision %d)." % revision
        rui3["packaging_revision"] = revision
    manifest = {
        "name": info["package"],
        "version": package_version(tag, revision),
        "title": info["title"],
        "description": description,
        "keywords": info["keywords"],
        # BSD-3-Clause plus a clause restricting use to RAKwireless products;
        # the full text ships as LICENSE.txt at the package root.
        "license": "LicenseRef-RAKwireless-RUI3",
        "repository": {"type": "git", "url": "https://github.com/%s.git" % info["upstream"]},
        "homepage": "https://github.com/%s" % info["upstream"],
        "rui3": rui3,
    }
    if os.path.exists(os.path.join(root, "package.json")):
        log("  note: upstream now ships a package.json; replacing it with ours")
    with open(os.path.join(root, "package.json"), "w", newline="\n") as f:
        json.dump(manifest, f, indent=2)
        f.write("\n")
    return manifest


def _tree_entries(root):
    """(path on disk, member name) for everything under root, in archive order."""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        rel_dir = os.path.relpath(dirpath, root)
        for name in sorted(dirnames) + sorted(filenames):
            full = os.path.join(dirpath, name)
            arcname = name if rel_dir == "." else "/".join(rel_dir.split(os.sep) + [name])
            yield full, arcname


def tree_members(root):
    """The members write_tarball() would write for root: [(name, type)].

    The types are those of tar_members() ("file", "dir", "symlink",
    "hardlink"). They come from tarfile itself, which turns a symbolic link
    into a link member and a second name of a hard-linked file into a hardlink
    member, so the list matches the archive without writing it.
    """
    members = []
    with tarfile.open(fileobj=io.BytesIO(), mode="w", format=tarfile.PAX_FORMAT) as dry_run:
        for full, arcname in _tree_entries(root):
            info = dry_run.gettarinfo(full, arcname)
            # gettarinfo() returns None for what tar cannot store (a socket).
            kind = "unsupported" if info is None else _TYPE_NAMES.get(info.type, repr(info.type))
            members.append((arcname, kind))
    return members


def deepest_path(names):
    """{"path", "length"} of the longest of names (the first in sorted order on a tie)."""
    path = min(names, key=lambda n: (-len(n), n))
    return {"path": path, "length": len(path)}


def windows_problems(members, budget=PACKAGE_PATH_BUDGET):
    """What would keep a package from unpacking on Windows.

    members is [(name, type)] as from tree_members(). Returns
    {kind: [offending paths]} for the kinds that occur:
      "depth"      files longer than budget, folders longer than budget less
                   WINDOWS_FOLDER_RESERVE (with their length; folders end
                   with "/");
      "case"       names that differ only in case within one folder, which a
                   Windows folder cannot hold side by side;
      "reserved"   device names (CON, NUL, COM1, ... also with an extension);
      "characters" names with a character Windows forbids, or ending in a dot
                   or a space (Windows drops those, so two names could meet);
      "links"      symbolic and hard links, or anything but files and folders:
                   unpacking them on Windows needs privileges or fails.
    Every folder of a path is checked too, also when the list has no member
    for it.
    """
    problems = {}

    def add(kind, entry):
        problems.setdefault(kind, []).append(entry)

    files, folders = set(), set()
    for name, kind in members:
        name = name.rstrip("/")
        parts = name.split("/")
        folders.update("/".join(parts[:i]) for i in range(1, len(parts)))
        (folders if kind == "dir" else files).add(name)
        if kind not in ("file", "dir"):
            add("links", "%s (%s)" % (name, kind))
    for path in files:
        if len(path) > budget:
            add("depth", "%d %s" % (len(path), path))
    for path in folders:
        if len(path) > budget - WINDOWS_FOLDER_RESERVE:
            add("depth", "%d %s/" % (len(path), path))

    by_folder = {}
    for path in sorted(files | folders):
        folder, _, base = path.rpartition("/")
        by_folder.setdefault((folder, base.lower()), []).append(path)
        if base.split(".", 1)[0].upper() in WINDOWS_RESERVED_NAMES:
            add("reserved", path)
        if any(c in WINDOWS_FORBIDDEN_CHARS for c in base) or base.endswith((".", " ")):
            add("characters", repr(path) if any(ord(c) < 32 for c in base) else path)
    for names in by_folder.values():
        if len(names) > 1:
            add("case", ", ".join(names))

    if "depth" in problems:
        problems["depth"].sort(key=lambda e: (-int(e.split(" ", 1)[0]), e))
    return problems


_PROBLEM_TITLES = (
    ("depth", "paths deeper than %d characters (folders %d)"),
    ("case", "names that differ only in case within one folder"),
    ("reserved", "Windows device names"),
    ("characters", "characters Windows forbids, or a name ending in a dot or a space"),
    ("links", "links, or entries that are neither files nor folders"),
)


def describe_windows_problems(problems, budget=PACKAGE_PATH_BUDGET, max_listed=20):
    """windows_problems() as indented text lines, at most max_listed per kind."""
    lines = []
    for kind, title in _PROBLEM_TITLES:
        entries = problems.get(kind)
        if not entries:
            continue
        if kind == "depth":
            title = title % (budget, budget - WINDOWS_FOLDER_RESERVE)
        lines.append("  %s (%d):" % (title, len(entries)))
        lines.extend("    %s" % e for e in entries[:max_listed])
        if len(entries) > max_listed:
            lines.append("    ... and %d more" % (len(entries) - max_listed))
    return lines


def write_tarball(root, out_path, mtime):
    """Create a reproducible .tar.gz of root's contents (no top-level folder)."""
    def normalise(info):
        info.uid = info.gid = 0
        info.uname = info.gname = ""
        info.mtime = mtime
        if info.isdir():
            info.mode = 0o755
        elif info.isfile():
            info.mode = 0o755 if info.mode & 0o111 else 0o644
        return info

    tmp_path = out_path + ".partial"
    with open(tmp_path, "wb") as raw, \
            gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0, compresslevel=6) as gz, \
            tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for full, arcname in _tree_entries(root):
            tar.add(full, arcname=arcname, recursive=False, filter=normalise)
    os.replace(tmp_path, out_path)


def sha256_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def write_sha256_file(path, digest):
    with open(path + ".sha256", "w", newline="\n") as f:
        f.write("%s  %s\n" % (digest, os.path.basename(path)))


def cmd_package(args):
    out_dir = os.path.abspath(args.out)
    os.makedirs(out_dir, exist_ok=True)
    families = args.mcu or list(MCU_FAMILIES)
    parse_tag(args.tag)
    revision = check_revision(args.revision)
    if revision is not None and args.mcu:
        # Every BSP release is a consistent set, so `pinned` can insist that
        # the three packages come from one release.
        raise SystemExit("error: a packaging revision covers all three families; drop --mcu")
    index_path = os.path.join(out_dir, "%s.json" % release_tag(args.tag, revision))
    index = {}
    if os.path.isfile(index_path):
        with open(index_path) as f:
            index = json.load(f)

    for family in families:
        info = MCU_FAMILIES[family]
        log("%s @ %s%s" % (info["package"], args.tag,
                           "" if revision is None else " (revision %d)" % revision))
        workdir = tempfile.mkdtemp(prefix="rui3-bsp-")
        try:
            if args.git_root:
                git_dir = os.path.join(args.git_root, info["upstream"].split("/", 1)[1])
                root, commit, mtime = fetch_from_git(git_dir, args.tag, workdir)
            else:
                root, commit, mtime = fetch_from_github(info["upstream"], args.tag, workdir)
            if not os.path.isdir(os.path.join(root, "cores", info["core"])):
                raise SystemExit("error: %s has no cores/%s; not a RUI3 BSP?" % (args.tag, info["core"]))

            for path in bsp_patches.apply_all(root, info["core"], log=log):
                log("  patched %s" % path)
            manifest = write_manifest(root, family, args.tag, commit, revision)

            # Checked on the member list before anything is written, so a
            # package that would not unpack on Windows leaves no tarball.
            members = tree_members(root)
            problems = windows_problems(members)
            if problems:
                raise SystemExit("\n".join(
                    ["error: %s @ %s would not unpack on Windows:" % (info["package"], args.tag)]
                    + describe_windows_problems(problems)))
            deepest = deepest_path([name for name, _ in members])
            log("  %d members, Windows-safe; deepest path %d characters: %s"
                % (len(members), deepest["length"], deepest["path"]))

            out_path = os.path.join(out_dir, asset_name(family, args.tag, revision))
            log("  writing %s" % os.path.relpath(out_path))
            write_tarball(root, out_path, mtime)
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

        digest = sha256_of(out_path)
        write_sha256_file(out_path, digest)
        index[family] = {
            "package": info["package"],
            "version": manifest["version"],
            "upstream": info["upstream"],
            "upstream_tag": args.tag,
            "upstream_commit": commit,
            "file": os.path.basename(out_path),
            "size": os.path.getsize(out_path),
            "sha256": digest,
            "url": asset_url(args.repo, family, args.tag, revision),
            "deepest_path": deepest,
        }
        if revision is not None:
            index[family]["packaging_revision"] = revision
        log("  %d bytes, sha256 %s" % (index[family]["size"], digest))

    with open(index_path, "w", newline="\n") as f:
        json.dump(index, f, indent=2, sort_keys=True)
        f.write("\n")
    log("wrote %s" % os.path.relpath(index_path))


def cmd_pin(args):
    parse_tag(args.tag)
    revision = check_revision(args.revision)
    if revision is not None and args.mcu:
        raise SystemExit("error: a packaging revision covers all three families; drop --mcu")
    path = os.path.join(PLATFORM_DIR, "platform.json")
    with open(path, newline="") as f:
        raw = f.read()
    eol = "\r\n" if "\r\n" in raw else "\n"
    manifest = json.loads(raw)
    for family in args.mcu or list(MCU_FAMILIES):
        name = MCU_FAMILIES[family]["package"]
        manifest["packages"][name]["version"] = asset_url(args.repo, family, args.tag, revision)
        log("%s -> %s" % (name, manifest["packages"][name]["version"]))
    if args.platform_version:
        manifest["version"] = args.platform_version
        log("platform version -> %s" % args.platform_version)
    # Keep the file's existing line endings so the diff shows only real changes.
    with open(path, "w", newline=eol) as f:
        f.write(json.dumps(manifest, indent=2) + "\n")


# ---------------------------------------------------------------------------
# The pinned release
# ---------------------------------------------------------------------------

def pinned_release(platform_json=None):
    """The BSP release platform.json points at.

    Returns a dict with the upstream "tag", the packaging "revision" (None for
    the first packaging), the "release" tag and the GitHub "repo" hosting it.
    The three framework packages must point at the same release.
    """
    path = platform_json or os.path.join(PLATFORM_DIR, "platform.json")
    with open(path) as f:
        packages = json.load(f).get("packages", {})
    found = {}
    for family, info in MCU_FAMILIES.items():
        url = packages.get(info["package"], {}).get("version", "")
        m = RELEASE_URL_RE.match(url)
        if not m:
            raise SystemExit("error: %s in %s is not a release asset URL: %r"
                             % (info["package"], os.path.basename(path), url))
        repo, release, filename = m.groups()
        tag, revision = parse_release_tag(release)
        if filename != asset_name(family, tag, revision):
            raise SystemExit("error: %s points at %s in release %s; expected %s"
                             % (info["package"], filename, release, asset_name(family, tag, revision)))
        found[family] = (repo, release, tag, revision)
    if len(set(found.values())) != 1:
        raise SystemExit("error: the framework packages in %s point at different releases: %s"
                         % (os.path.basename(path),
                            ", ".join("%s %s/%s" % (MCU_FAMILIES[f]["package"], v[0], v[1])
                                      for f, v in found.items())))
    repo, release, tag, revision = next(iter(found.values()))
    return {"tag": tag, "revision": revision, "release": release, "repo": repo}


def cmd_release_name(args):
    parse_tag(args.tag)
    print(release_tag(args.tag, check_revision(args.revision)))


def cmd_pinned(args):
    pin = pinned_release(args.platform_json)
    fields = dict(pin, revision="" if pin["revision"] is None else pin["revision"])
    try:
        print(args.format.format(**fields))
    except (KeyError, IndexError, ValueError) as e:
        raise SystemExit("error: bad --format %r (%s); fields: %s"
                         % (args.format, e, ", ".join(sorted(fields))))


# ---------------------------------------------------------------------------
# Fetching published tarballs
# ---------------------------------------------------------------------------

def _open_url(url, opener=None):
    try:
        return (opener or urllib.request.urlopen)(url)
    except urllib.error.HTTPError as e:
        hint = " (a draft or missing release gives 404)" if e.code == 404 else ""
        raise SystemExit("error: %s: HTTP %d%s" % (url, e.code, hint))
    except (urllib.error.URLError, OSError) as e:
        raise SystemExit("error: %s: %s" % (url, getattr(e, "reason", e)))


def _download(url, path, opener=None):
    tmp = path + ".partial"
    try:
        with _open_url(url, opener) as resp, open(tmp, "wb") as out:
            shutil.copyfileobj(resp, out, length=1 << 20)
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise
    os.replace(tmp, path)


def _read_url(url, opener=None):
    with _open_url(url, opener) as resp:
        return resp.read().decode("utf-8")


def parse_sha256_file(text, filename):
    """The digest in a `sha256sum`-style line for filename."""
    for line in text.splitlines():
        parts = line.split()
        if not parts:
            continue
        digest = parts[0].lower()
        name = parts[1].lstrip("*") if len(parts) > 1 else filename
        if name == filename and re.match(r"^[0-9a-f]{64}$", digest):
            return digest
    raise SystemExit("error: no SHA-256 for %s in its .sha256 file" % filename)


def fetch_release(tag, revision, out_dir, repo=DEFAULT_RELEASE_REPO, base_url=None,
                  families=None, opener=None):
    """Download the tarballs of a published BSP release into out_dir.

    Each tarball is checked against the .sha256 file published beside it; a
    tarball already in out_dir with the right digest is kept. The release's
    index JSON is downloaded as well. Returns the tarball paths.
    """
    release = release_tag(tag, revision)
    base = (base_url or "https://github.com/%s/releases/download/%s" % (repo, release)).rstrip("/")
    os.makedirs(out_dir, exist_ok=True)
    paths = []
    for family in families or list(MCU_FAMILIES):
        name = asset_name(family, tag, revision)
        path = os.path.join(out_dir, name)
        expected = parse_sha256_file(_read_url("%s/%s.sha256" % (base, name), opener), name)
        if os.path.isfile(path) and sha256_of(path) == expected:
            log("%s: already present, sha256 matches" % name)
        else:
            if os.path.isfile(path):
                log("%s: present with another sha256; downloading again" % name)
            log("%s: downloading %s/%s" % (name, base, name))
            _download("%s/%s" % (base, name), path, opener)
            actual = sha256_of(path)
            if actual != expected:
                os.remove(path)
                raise SystemExit("error: %s: sha256 %s does not match the published %s"
                                 % (name, actual, expected))
            log("%s: sha256 %s ok" % (name, actual))
        write_sha256_file(path, expected)
        paths.append(path)
    index = "%s.json" % release
    _download("%s/%s" % (base, index), os.path.join(out_dir, index), opener)
    log("%s: downloaded" % index)
    return paths


def cmd_fetch(args):
    if args.pinned:
        pin = pinned_release()
        tag, revision = pin["tag"], pin["revision"]
        repo = args.repo or pin["repo"]
    else:
        parse_tag(args.tag)
        tag, revision = args.tag, check_revision(args.revision)
        repo = args.repo or DEFAULT_RELEASE_REPO
    log("fetching %s from %s" % (release_tag(tag, revision), args.base_url or repo))
    fetch_release(tag, revision, os.path.abspath(args.out), repo, args.base_url, args.mcu)


# ---------------------------------------------------------------------------
# Comparing tarballs
# ---------------------------------------------------------------------------

_TYPE_NAMES = {
    tarfile.REGTYPE: "file", tarfile.AREGTYPE: "file", tarfile.DIRTYPE: "dir",
    tarfile.SYMTYPE: "symlink", tarfile.LNKTYPE: "hardlink",
}
MEMBER_FIELDS = ("type", "mode", "size", "link", "sha256")


class _HashingReader(object):
    """File-like wrapper that hashes every byte read through it."""

    def __init__(self, fileobj):
        self.fileobj = fileobj
        self.hash = hashlib.sha256()

    def read(self, size=-1):
        data = self.fileobj.read(size)
        self.hash.update(data)
        return data


def tar_members(path):
    """Read a .tar.gz: ({member name: {type, mode, size, link, sha256}}, tar stream sha256).

    Owners and mtimes are left out: they are normalised when packaging. The
    stream digest covers the uncompressed tar, headers included.
    """
    members = {}
    with gzip.open(path, "rb") as gz:
        reader = _HashingReader(gz)
        with tarfile.open(fileobj=reader, mode="r|") as tar:
            for info in tar:
                entry = {
                    "type": _TYPE_NAMES.get(info.type, repr(info.type)),
                    "mode": "%04o" % info.mode,
                    "size": info.size if info.isfile() else 0,
                    "link": info.linkname if (info.issym() or info.islnk()) else "",
                    "sha256": "",
                }
                if info.isfile():
                    h = hashlib.sha256()
                    f = tar.extractfile(info)
                    for chunk in iter(lambda: f.read(1 << 20), b""):
                        h.update(chunk)
                    entry["sha256"] = h.hexdigest()
                members[info.name.rstrip("/")] = entry
        # Read what is left after the end-of-archive marker, so the digest
        # covers the whole stream.
        while reader.read(1 << 20):
            pass
    return members, reader.hash.hexdigest()


def compare_members(a, b):
    """(added, removed, changed) between two tar_members() dicts.

    changed is a list of (name, [(field, value in a, value in b), ...]).
    """
    added = sorted(set(b) - set(a))
    removed = sorted(set(a) - set(b))
    changed = []
    for name in sorted(set(a) & set(b)):
        diffs = [(k, a[name][k], b[name][k]) for k in MEMBER_FIELDS if a[name][k] != b[name][k]]
        if diffs:
            changed.append((name, diffs))
    return added, removed, changed


def compare_dirs(dir_a, dir_b, tag, revision=None, families=None, max_listed=50):
    """Compare the tarballs of one release in two folders.

    A changed member is shown as "value in dir_a -> value in dir_b", so dir_a
    is the reference (the published files) and dir_b the set being checked.
    Returns (identical, markdown report).
    """
    label_a, label_b = os.path.basename(os.path.normpath(dir_a)), os.path.basename(os.path.normpath(dir_b))
    if label_a == label_b:
        label_a, label_b = "A (%s)" % dir_a, "B (%s)" % dir_b
    rows, streams, details = [], [], []
    identical = True
    for family in families or list(MCU_FAMILIES):
        name = asset_name(family, tag, revision)
        package = MCU_FAMILIES[family]["package"]
        paths = [os.path.join(dir_a, name), os.path.join(dir_b, name)]
        missing = [label for label, p in zip((label_a, label_b), paths) if not os.path.isfile(p)]
        if missing:
            identical = False
            rows.append("| `%s` | | | | | | missing in %s |" % (package, " and ".join(missing)))
            continue
        (ma, sa), (mb, sb) = tar_members(paths[0]), tar_members(paths[1])
        added, removed, changed = compare_members(ma, mb)
        same = not (added or removed or changed)
        identical = identical and same
        rows.append("| `%s` | %d | %d | %d | %d | %d | %s |" % (
            package, len(ma), len(mb), len(added), len(removed), len(changed),
            "same contents" if same else "**differs**"))
        streams.append("| `%s` | `%s` | `%s` | `%s` | `%s` |" % (
            package, sa[:16], sb[:16], sha256_of(paths[0])[:16], sha256_of(paths[1])[:16]))
        if not same:
            details.append("")
            details.append("### `%s`" % package)
            for title, names in (("Only in %s" % label_b, added), ("Only in %s" % label_a, removed)):
                if names:
                    details.append("")
                    details.append("%s (%d):" % (title, len(names)))
                    details.extend("- `%s`" % n for n in names[:max_listed])
                    if len(names) > max_listed:
                        details.append("- ... and %d more" % (len(names) - max_listed))
            if changed:
                details.append("")
                details.append("Changed (%d):" % len(changed))
                for n, diffs in changed[:max_listed]:
                    details.append("- `%s`: %s" % (n, "; ".join(
                        "%s %s -> %s" % (k, _short(va), _short(vb)) for k, va, vb in diffs)))
                if len(changed) > max_listed:
                    details.append("- ... and %d more" % (len(changed) - max_listed))

    lines = [
        "## BSP contents: %s vs %s (%s)" % (label_a, label_b, release_tag(tag, revision)),
        "",
        "**%s**" % ("Same contents in every package." if identical else "The packages differ."),
        "",
        "| Package | Members in %s | Members in %s | Only in %s | Only in %s | Changed | Result |"
        % (label_a, label_b, label_b, label_a),
        "|---|---|---|---|---|---|---|",
    ] + rows
    if streams:
        lines += [
            "",
            "For information only: the uncompressed tar streams and the `.tar.gz` files can differ "
            "while every member is the same (Python versions write tar headers differently, and "
            "zlib builds compress differently).",
            "",
            "| Package | tar stream %s | tar stream %s | .tar.gz %s | .tar.gz %s |"
            % (label_a, label_b, label_a, label_b),
            "|---|---|---|---|---|",
        ] + streams
    lines += details
    return identical, "\n".join(lines) + "\n"


def _short(value):
    value = str(value)
    if re.match(r"^[0-9a-f]{64}$", value):
        return value[:12]
    return value if value else "(none)"


def cmd_compare(args):
    parse_tag(args.tag)
    identical, report = compare_dirs(args.dir_a, args.dir_b, args.tag,
                                     check_revision(args.revision), args.mcu)
    sys.stdout.write(report)
    sys.stdout.flush()
    sys.exit(0 if identical else 1)


# ---------------------------------------------------------------------------
# Release notes
# ---------------------------------------------------------------------------

_NUMBERS = ["no", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten"]


def render_notes(index, tag, revision=None, repo=DEFAULT_RELEASE_REPO):
    """Markdown release notes for a BSP release, from its index JSON."""
    release = release_tag(tag, revision)
    platform_link = "[RAKwireless RUI3 platform](https://github.com/%s)" % repo
    if revision is None:
        intro = ("RAKwireless's RUI3 BSPs at upstream tag `%s`, repackaged as PlatformIO framework "
                 "packages for the %s." % (tag, platform_link))
    else:
        previous = release_tag(tag, None if revision == 2 else revision - 1)
        intro = ("Revision %d of the packages for RAKwireless's RUI3 BSPs at upstream tag `%s`, "
                 "repackaged as PlatformIO framework packages for the %s. It repackages the same "
                 "upstream sources as `%s`, whose files stay as they were; the packaging changes "
                 "are listed in the platform's [CHANGELOG](https://github.com/%s/blob/master/CHANGELOG.md)."
                 % (revision, tag, platform_link, previous, repo))
    lines = [
        intro + " You don't need to download them yourself: the platform fetches the one for "
                "your board's MCU family on the first build.",
        "",
        "| Package | Version | Upstream | Upstream commit | SHA-256 |",
        "|---|---|---|---|---|",
    ]
    for family in MCU_FAMILIES:
        entry = index.get(family)
        if entry is None:
            raise SystemExit("error: the index has no %s package" % family)
        if entry.get("upstream_tag") != tag:
            raise SystemExit("error: the index's %s package is for %s, not %s"
                             % (family, entry.get("upstream_tag"), tag))
        upstream = entry["upstream"]
        lines.append("| `%s` | `%s` | [%s](https://github.com/%s/tree/%s) | `%s` | `%s` |" % (
            entry["package"], entry["version"], upstream.split("/", 1)[1], upstream, tag,
            (entry.get("upstream_commit") or "unknown")[:12], entry["sha256"]))
    count = len(bsp_patches.PATCH_NOTES)
    lines += [
        "",
        "Each package is the upstream tag's source tree with a PlatformIO `package.json` and %s "
        "change%s:" % (_NUMBERS[count] if count < len(_NUMBERS) else count,
                       "" if count == 1 else "s"),
        "",
    ]
    lines += ["- **%s:** %s" % (name, text) for name, text in bsp_patches.PATCH_NOTES]
    rebuild = "tools/bsp.py package --tag %s%s --git-root <clones>" % (
        tag, "" if revision is None else " --revision %d" % revision)
    lines += [
        "",
        "`%s.json` lists the same details in machine-readable form. The tarballs are reproducible: "
        "from clones of the three BSP repositories and this repository at tag `%s`, `%s` rebuilds "
        "them with the same contents. The `.tar.gz` bytes depend on the host's zlib, so compare "
        "rebuilt tarballs with `tools/bsp.py compare`, which checks every file inside them."
        % (release, release, rebuild),
        "",
        "The BSPs are Copyright Shenzhen RAKwireless Technology Co., Ltd., under RAKwireless's "
        "license, included in each package as `LICENSE.txt`.",
    ]
    return "\n".join(lines) + "\n"


def cmd_notes(args):
    parse_tag(args.tag)
    revision = check_revision(args.revision)
    index_path = os.path.join(args.dist, "%s.json" % release_tag(args.tag, revision))
    if not os.path.isfile(index_path):
        raise SystemExit("error: %s not found; run `tools/bsp.py package` first" % index_path)
    with open(index_path) as f:
        index = json.load(f)
    sys.stdout.write(render_notes(index, args.tag, revision, args.repo))


# ---------------------------------------------------------------------------
# Upstream tags
# ---------------------------------------------------------------------------

def list_upstream_tags(upstream, runner=subprocess.run):
    """The tag names of a GitHub repository, read with `git ls-remote` (no API token)."""
    out = runner(["git", "ls-remote", "--tags", "--refs", "https://github.com/%s.git" % upstream],
                 check=True, capture_output=True, text=True).stdout
    tags = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].startswith("refs/tags/"):
            tags.append(parts[1][len("refs/tags/"):])
    return tags


def newer_tags(tags_by_repo, pinned):
    """Upstream tags newer than pinned, on its major version.

    tags_by_repo maps a repository to its tag names. Newer means a higher
    (major, minor, patch, build): RAK's build number is one counter across
    chips and branches, and v4.2.1_430 was tagged before v4.2.1_345, so the
    build number alone would mis-order them. Returns [(tag, [repositories])],
    oldest first.
    """
    base = tag_key(pinned)
    found = {}
    for repo, tags in tags_by_repo.items():
        for tag in tags:
            if not TAG_RE.match(tag):
                continue
            key = tag_key(tag)
            if key[0] == base[0] and key > base:
                found.setdefault(tag, set()).add(repo)
    return [(tag, sorted(found[tag])) for tag in sorted(found, key=tag_key)]


def cmd_upstream(args):
    pinned = args.pinned_tag or pinned_release()["tag"]
    parse_tag(pinned)
    tags_by_repo = {}
    for info in MCU_FAMILIES.values():
        tags_by_repo[info["upstream"]] = list_upstream_tags(info["upstream"])
    newer = newer_tags(tags_by_repo, pinned)
    if args.json:
        json.dump({
            "pinned": pinned,
            "repositories": sorted(tags_by_repo),
            "newer": [{"tag": t, "repositories": r} for t, r in newer],
        }, sys.stdout, indent=2)
        sys.stdout.write("\n")
        return
    if not newer:
        log("no upstream tag newer than %s on RUI3 %d.x" % (pinned, tag_key(pinned)[0]))
    for tag, repos in newer:
        log("%s  %s" % (tag, ", ".join(repos)))


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------

def _revision_arg(p):
    p.add_argument("--revision", type=check_revision, metavar="N",
                   help="packaging revision (2 or more) when repackaging a tag that already "
                        "has a release")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)

    def mcu_arg(p):
        p.add_argument("--mcu", action="append", choices=sorted(MCU_FAMILIES),
                       help="limit to one MCU family (repeatable); default: all")

    def common(p):
        p.add_argument("--tag", required=True, help="upstream tag, e.g. v4.3.0_400")
        _revision_arg(p)
        mcu_arg(p)
        p.add_argument("--repo", default=DEFAULT_RELEASE_REPO,
                       help="GitHub repository hosting the release assets (default: %(default)s)")

    p = sub.add_parser("package", help="build framework tarballs into --out")
    common(p)
    p.add_argument("--out", default=os.path.join(PLATFORM_DIR, "dist"),
                   help="output directory (default: dist/)")
    p.add_argument("--git-root",
                   help="read tags from local clones under this folder (RAK-STM32-RUI/, "
                        "RAK-nRF52-RUI/, RAK-APOLLO3-RUI/) instead of downloading from GitHub")
    p.set_defaults(func=cmd_package)

    p = sub.add_parser("pin", help="point platform.json at the release assets for --tag")
    common(p)
    p.add_argument("--platform-version", help="also set the platform version, e.g. 4.3.0")
    p.set_defaults(func=cmd_pin)

    p = sub.add_parser("pinned", help="print the BSP release platform.json points at")
    p.add_argument("--format", default="{tag}",
                   help="output format, with the fields {tag}, {revision} (empty for the first "
                        "packaging), {release} and {repo} (default: %(default)s)")
    p.add_argument("--platform-json", help=argparse.SUPPRESS)
    p.set_defaults(func=cmd_pinned)

    p = sub.add_parser("release-name", help="print the release tag for --tag and --revision")
    p.add_argument("--tag", required=True, help="upstream tag, e.g. v4.3.0_400")
    _revision_arg(p)
    p.set_defaults(func=cmd_release_name)

    p = sub.add_parser("fetch", help="download a published BSP release and check its SHA-256")
    which = p.add_mutually_exclusive_group(required=True)
    which.add_argument("--tag", help="upstream tag, e.g. v4.3.0_400")
    which.add_argument("--pinned", action="store_true",
                       help="the release platform.json points at")
    _revision_arg(p)
    mcu_arg(p)
    p.add_argument("--out", default=os.path.join(PLATFORM_DIR, "dist"),
                   help="output directory (default: dist/)")
    p.add_argument("--repo", help="GitHub repository hosting the release (default: the one "
                                  "platform.json names with --pinned, else %s)" % DEFAULT_RELEASE_REPO)
    p.add_argument("--base-url", help="download from this base URL instead of the GitHub release")
    p.set_defaults(func=cmd_fetch)

    p = sub.add_parser("compare", help="compare the tarballs in two folders member by member")
    p.add_argument("dir_a", help="the reference folder, e.g. the published tarballs")
    p.add_argument("dir_b", help="the folder to check against it, e.g. dist")
    p.add_argument("--tag", required=True, help="upstream tag, e.g. v4.3.0_400")
    _revision_arg(p)
    mcu_arg(p)
    p.set_defaults(func=cmd_compare)

    p = sub.add_parser("notes", help="print release notes for freshly built tarballs")
    p.add_argument("--tag", required=True, help="upstream tag, e.g. v4.3.0_400")
    _revision_arg(p)
    p.add_argument("--dist", default=os.path.join(PLATFORM_DIR, "dist"),
                   help="folder with the tarballs and their index JSON (default: dist/)")
    p.add_argument("--repo", default=DEFAULT_RELEASE_REPO,
                   help="GitHub repository of the platform (default: %(default)s)")
    p.set_defaults(func=cmd_notes)

    p = sub.add_parser("upstream", help="list upstream tags newer than the pinned one")
    p.add_argument("--pinned-tag", help="compare against this upstream tag instead of the pinned one")
    p.add_argument("--json", action="store_true", help="print JSON")
    p.set_defaults(func=cmd_upstream)

    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
