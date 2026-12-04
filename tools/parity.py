#!/usr/bin/env python3
"""
Compare this platform's build of a sketch with the Arduino IDE's build of it.

The sketch is built twice, from the same BSP package and with the same compiler:
- by arduino-cli, the build engine of the Arduino IDE, running RAK's own
  recipes from a copy of the BSP package that PlatformIO installed;
- by PlatformIO, with this platform's working tree.

Then the tool compares, per source file, the compile commands (flags, defines,
include folders), the link command, and the two images (the allocated ELF
sections; symbols say where they differ). PlatformIO links the same objects in
another order than arduino-cli, which moves code and data. So when the links
differ only in order and driver, the tool checks that they link the same code:
arduino-cli's objects linked with PlatformIO's command must give PlatformIO's
image byte for byte, and both images must define the same functions and data,
call the same constructors in the same order, and pull the same library code.
It writes report.md and report.json for each board and exits with:
    0  the builds are the same, apart from the adjustments and accepted
       differences the report lists;
    1  a difference remains;
    2  the comparison was refused (a version or compiler mismatch, a folder
       outside the output folder), or a protected folder changed.

    python tools/parity.py --board rak3172 [--board rak4631 ...] [--sketch examples/system-info]
                           [--option supportcn470=1 ...] [--library DIR ...] [--out DIR]
                           [--cache DIR] [--keep] [--pio-build-flag=FLAG ...]

A maintainer tool for Linux and macOS, run on every BSP update (see AGENTS.md).
It downloads a pinned arduino-cli, checked against its SHA-256, into its cache,
and arduino-cli downloads its own builtin tools (ctags) there on the first run;
it runs arduino-cli and pio as external programs. It never writes to
~/.arduino15, the Arduino sketchbook, arduino-cli's default cache or the BSP
package: arduino-cli gets private folders inside the output and cache folders,
and builds a copy of the BSP, so no recipe can write into the installed one.
The PlatformIO side is an ordinary build of the working tree: PlatformIO
installs the pinned packages first if they are missing, as for any build.
"""

import argparse
import calendar
import collections
import difflib
import gzip
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request

TOOLS_DIR = os.path.dirname(os.path.abspath(__file__))
PLATFORM_DIR = os.path.dirname(TOOLS_DIR)
sys.path.insert(0, TOOLS_DIR)
sys.path.insert(0, os.path.join(PLATFORM_DIR, "builder"))
import bsp  # noqa: E402
import elf  # noqa: E402
import rui3_flags  # noqa: E402
import rui3_recipe  # noqa: E402

# The arduino-cli release the Arduino side runs, and the SHA-256 of each
# release asset the tool can use. Moving to another release means changing the
# version and the four hashes (from the release's <version>-checksums.txt).
ARDUINO_CLI_VERSION = "1.6.0"
ARDUINO_CLI_URL = "https://github.com/arduino/arduino-cli/releases/download/v{version}/{asset}"
ARDUINO_CLI_ASSETS = {
    ("Linux", "x86_64"): ("arduino-cli_1.6.0_Linux_64bit.tar.gz",
                          "321ee249f44c78053234fec0f36101092bc6021bf24939e15e0cc2449c5ed250"),
    ("Linux", "arm64"): ("arduino-cli_1.6.0_Linux_ARM64.tar.gz",
                         "2ed4e1436bb3be1265966af8eba95dd25e28f3a9f92d0a58d371ed14dbaf550f"),
    ("Darwin", "x86_64"): ("arduino-cli_1.6.0_macOS_64bit.tar.gz",
                           "af6a30cf5f57cc076b45fe55c6fd389440156f70706e7f8d3302a11a9fe32913"),
    ("Darwin", "arm64"): ("arduino-cli_1.6.0_macOS_ARM64.tar.gz",
                          "dc70f037fcbc8e7add892282bed5bab5eac317ff00bf0dd2f21e4a8e1d338a1c"),
}

# Both sides must compile with this toolchain package (ARM GCC 9-2019-q4, the
# release RAK's Arduino index lists for every RUI3 BSP).
TOOLCHAIN_PACKAGE = "toolchain-gccarmnoneeabi"
TOOLCHAIN_VERSION = "1.90201.191206"

VENDOR = "rak_rui_parity"   # the sketchbook vendor folder of the BSP copy
ENV_NAME = "parity"         # the PlatformIO environment

EXIT_SAME, EXIT_DIFFERENT, EXIT_REFUSED = 0, 1, 2

# Folders arduino-cli uses unless told otherwise; none of its folders may lie
# in or above one of them.
DEFAULT_ARDUINO_FOLDERS = [
    "~/.arduino15", "~/Library/Arduino15", "~/.cache/arduino", "~/Library/Caches/arduino",
    "~/Arduino", "~/Documents/Arduino",
]

# Differences the comparison accepts, each matched exactly and listed in the
# report with its reason. Anything else is a difference.
ACCEPTED = {
    "warnings": "PlatformIO compiles the project's own sources and its libraries without -w, so "
                "their warnings stay visible; only BSP sources get the recipes' -w (AGENTS.md, '-w "
                "only for BSP sources'). -w hides warnings and changes no code.",
    "platformio-define": "PlatformIO defines PLATFORMIO (its version) in every build.",
    "shadowed-core": "arduino-cli also compiles core sources whose object another core source of "
                     "the same name replaces in core.a, so they never reach the firmware; "
                     "PlatformIO leaves them out (builder/frameworks/rui3.py).",
    "sketch-include": "PlatformIO puts the project's source folder first on the include path of "
                      "the project's own sources; the BSP's sources do not get it.",
    "link-save-temps": "The platform leaves -save-temps out of the link (builder/rui3_recipe.py: "
                       "it would leave temporary files in the project folder); without -flto the "
                       "link has no temporary files that change the image.",
    "assembler-define": "PlatformIO passes assembler sources the C and C++ defines; RAK's .S "
                        "recipe passes fewer. The tool compared the two objects: the same code "
                        "and data, relocations and symbols, so the extra define is unused.",
    "library-include": "PlatformIO puts a library's include folders before the BSP's, so that a "
                       "library can replace a BSP header; arduino-cli puts them after. No file in "
                       "the library's include folders has a namesake in the other include folders "
                       "(the tool looked), so both orders find the same headers.",
    "link-layout": "PlatformIO links the same code in other places: it links with g++ rather than "
                   "gcc, puts the framework's objects before the sketch's and the core archive "
                   "first in the library group, keeps the core archive's members in source order, "
                   "and links libraries from archives. The tool checked it (see Layout): "
                   "arduino-cli's objects linked with PlatformIO's command give PlatformIO's image "
                   "byte for byte, and both images define the same functions and data with the "
                   "same sizes, call the same constructors in the same order, and pull the same "
                   "library members, or members with the same code.",
}


class Refused(Exception):
    """The comparison cannot be made, or a protected folder changed (exit 2)."""


def log(message):
    sys.stderr.write("parity: %s\n" % message)
    sys.stderr.flush()


# ---------------------------------------------------------------------------
# arduino-cli
# ---------------------------------------------------------------------------

def host_system():
    """(system, machine) as uname gives them. (Not the platform module: run
    from the repository root, `import platform` finds this platform's
    platform.py.)"""
    if hasattr(os, "uname"):
        uname = os.uname()
        return uname.sysname, uname.machine
    return "Windows", os.environ.get("PROCESSOR_ARCHITECTURE", "")


def host_asset(system=None, machine=None):
    """(asset name, sha256) of the arduino-cli release asset for this host."""
    if system is None or machine is None:
        host = host_system()
        system, machine = system or host[0], machine or host[1]
    machine = machine.lower()
    machine = {"amd64": "x86_64", "aarch64": "arm64"}.get(machine, machine)
    try:
        return ARDUINO_CLI_ASSETS[(system, machine)]
    except KeyError:
        raise Refused("arduino-cli %s has no supported download for %s %s; the parity tool "
                      "runs on Linux and macOS, on x86_64 or ARM64"
                      % (ARDUINO_CLI_VERSION, system, machine))


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def fetch_arduino_cli(cache, url=ARDUINO_CLI_URL, system=None, machine=None, opener=None):
    """The pinned arduino-cli executable in the cache, downloaded and checked
    against its SHA-256 if it is not there yet."""
    asset, digest = host_asset(system, machine)
    folder = os.path.join(cache, "arduino-cli-%s" % ARDUINO_CLI_VERSION)
    exe = os.path.join(folder, "arduino-cli")
    stamp = os.path.join(folder, "asset.sha256")
    expected_stamp = "%s  %s\n" % (digest, asset)
    if os.path.isfile(exe) and os.path.isfile(stamp):
        with open(stamp) as f:
            if f.read() == expected_stamp:
                return exe

    downloads = os.path.join(cache, "downloads")
    os.makedirs(downloads, exist_ok=True)
    archive = os.path.join(downloads, asset)
    source = url.format(version=ARDUINO_CLI_VERSION, asset=asset)
    log("downloading %s" % source)
    partial = archive + ".partial"
    try:
        with (opener or urllib.request.urlopen)(source) as response, open(partial, "wb") as out:
            shutil.copyfileobj(response, out, length=1 << 20)
    except (urllib.error.URLError, OSError) as e:
        if os.path.exists(partial):
            os.remove(partial)
        raise Refused("cannot download arduino-cli from %s: %s" % (source, getattr(e, "reason", e)))
    actual = sha256_file(partial)
    if actual != digest:
        os.remove(partial)
        raise Refused("%s has SHA-256 %s, not the pinned %s; refusing to run it"
                      % (asset, actual, digest))
    os.replace(partial, archive)

    os.makedirs(folder, exist_ok=True)
    with tarfile.open(archive, "r:gz") as tar:
        member = next((m for m in tar.getmembers() if m.name == "arduino-cli" and m.isfile()), None)
        if member is None:
            raise Refused("%s holds no arduino-cli executable" % asset)
        with tar.extractfile(member) as src, open(exe + ".partial", "wb") as out:
            shutil.copyfileobj(src, out)
    os.chmod(exe + ".partial", 0o755)
    os.replace(exe + ".partial", exe)
    with open(stamp, "w") as f:
        f.write(expected_stamp)
    return exe


def arduino_environment(base, tmpdir):
    """The environment arduino-cli runs in. Inherited ARDUINO_* variables would
    override its config (a maintainer's own data folder, for instance), so they
    are dropped. arduino-cli ignores HTTPS_PROXY; a proxy reaches it as
    ARDUINO_NETWORK_PROXY, which keeps any credentials in it off the disk."""
    env = {k: v for k, v in base.items() if not k.upper().startswith("ARDUINO_")}
    proxy = base.get("HTTPS_PROXY") or base.get("https_proxy")
    if proxy:
        env["ARDUINO_NETWORK_PROXY"] = proxy
    env["TMPDIR"] = tmpdir
    return env


def arduino_config(folders):
    """arduino-cli.yaml text for the private folders (JSON strings are valid YAML)."""
    q = json.dumps
    return "\n".join([
        "# Written by tools/parity.py: every folder is private to the comparison.",
        "directories:",
        "  data: %s" % q(folders["data"]),
        "  downloads: %s" % q(folders["downloads"]),
        "  user: %s" % q(folders["user"]),
        "build_cache:",
        "  path: %s" % q(folders["build_cache"]),
        "board_manager:",
        "  additional_urls: []",
        "updater:",
        "  enable_notification: false",
        "",
    ])


def within(path, root):
    path, root = os.path.realpath(path), os.path.realpath(root)
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def check_folders(folders, roots, protected=None):
    """Refuse unless every arduino-cli folder lies inside one of roots, and
    none lies in or above a folder arduino-cli would use by default."""
    protected = [os.path.expanduser(p) for p in (protected or DEFAULT_ARDUINO_FOLDERS)]
    for name, path in sorted(folders.items()):
        if not any(within(path, root) for root in roots):
            raise Refused("arduino-cli's %s folder %s is outside %s"
                          % (name, path, " and ".join(roots)))
        for p in protected:
            if within(path, p) or within(p, path):
                raise Refused("arduino-cli's %s folder %s overlaps %s" % (name, path, p))


# ---------------------------------------------------------------------------
# The read-only tripwire
# ---------------------------------------------------------------------------

def manifest(root):
    """Relative path -> (kind, size, mtime_ns, mode) for everything under root.
    A tripwire, not proof: it cannot see a same-size write whose modification
    time was put back."""
    entries = {}
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            path = os.path.join(dirpath, name)
            st = os.lstat(path)
            kind = "link" if stat.S_ISLNK(st.st_mode) else "dir" if stat.S_ISDIR(st.st_mode) else "file"
            entries[os.path.relpath(path, root)] = (
                kind, 0 if kind == "dir" else st.st_size, st.st_mtime_ns, stat.S_IMODE(st.st_mode))
    return entries


def manifest_changes(before, after):
    return sorted(p for p in set(before) | set(after) if before.get(p) != after.get(p))


# ---------------------------------------------------------------------------
# The sketch
# ---------------------------------------------------------------------------

SKETCH_NAME_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z_.-]{0,62}$")


def stage_sketch(source, dest_root):
    """Copy a sketch into dest_root/<name>/, the one folder both sides build.

    source is a PlatformIO project (its src/ is copied) or an Arduino sketch
    folder. arduino-cli needs <name>.ino; an empty one is added when the
    sketch has no .ino at all. Returns (folder, name, notes)."""
    source = os.path.abspath(source)
    name = os.path.basename(source.rstrip(os.sep))
    notes = []
    if os.path.isfile(os.path.join(source, "platformio.ini")):
        src = os.path.join(source, "src")
        if not os.path.isdir(src):
            raise Refused("%s has no src folder" % source)
        lib = os.path.join(source, "lib")
        if os.path.isdir(lib) and any(n.lower() not in ("readme", "readme.md") for n in os.listdir(lib)):
            raise Refused("%s has project libraries in lib/, which arduino-cli would not see" % source)
        notes.append("the PlatformIO project's src/ folder is the sketch")
    elif any(n.endswith(".ino") for n in os.listdir(source)):
        src = source
    else:
        raise Refused("%s is neither a PlatformIO project nor an Arduino sketch" % source)
    if not SKETCH_NAME_RE.match(name):
        raise Refused("%r is not a valid Arduino sketch name" % name)
    for entry in os.listdir(src):
        if os.path.isdir(os.path.join(src, entry)) and entry != "src":
            raise Refused("%s has a subfolder %s; arduino-cli compiles only a sketch's own "
                          "folder and its src subfolder" % (src, entry))

    folder = os.path.join(dest_root, name)
    shutil.copytree(src, folder)
    inos = [n for n in os.listdir(folder) if n.endswith(".ino")]
    if name + ".ino" not in inos:
        if inos:
            raise Refused("the sketch's main file must be %s.ino" % name)
        open(os.path.join(folder, name + ".ino"), "w").close()
        notes.append("an empty %s.ino was added, which arduino-cli requires" % name)
    return folder, name, notes


def stage_libraries(sources, dest_root):
    """Copy Arduino libraries into the private sketchbook's libraries folder,
    where arduino-cli finds them; PlatformIO gets the same folders."""
    staged = []
    for source in sources:
        source = os.path.abspath(source)
        if not os.path.isdir(source) or not (
                os.path.isfile(os.path.join(source, "library.properties"))
                or any(n.endswith((".h", ".hpp")) for n in os.listdir(source))):
            raise Refused("%s is not an Arduino library folder" % source)
        dest = os.path.join(dest_root, os.path.basename(source.rstrip(os.sep)))
        if os.path.exists(dest):
            raise Refused("two libraries named %s" % os.path.basename(dest))
        shutil.copytree(source, dest, ignore=shutil.ignore_patterns(".git", "examples", "extras"))
        staged.append(dest)
    return staged


_BUILD_DATE_RE = re.compile(r'^\s*#\s*define\s+BUILD_DATE\s+"(\d{8})"', re.MULTILINE)
_BUILD_TIME_RE = re.compile(r'^\s*#\s*define\s+BUILD_TIME\s+"(\d{6})"', re.MULTILINE)


def version_epoch(text):
    """The SOURCE_DATE_EPOCH that makes builder/buildtime.py stamp the date and
    time already in a variant's version.c, or None if it has neither."""
    date, clock = _BUILD_DATE_RE.search(text), _BUILD_TIME_RE.search(text)
    if not date or not clock:
        return None
    return calendar.timegm(time.strptime(date.group(1) + clock.group(1), "%Y%m%d%H%M%S"))


# ---------------------------------------------------------------------------
# Command lines
# ---------------------------------------------------------------------------

_ARG_OPTIONS = set(rui3_recipe._ARG_OPTIONS) | {"-include", "-imacros"}
_INCLUDE_DIR_OPTIONS = ("-I", "-iquote", "-isystem", "-idirafter")
_DROPPED = {"-c", "-MMD", "-MD", "-MP"}
_DROPPED_WITH_ARG = {"-o", "-MF", "-MT", "-MQ"}
_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def groups(tokens):
    """Split arguments into option groups: an option that takes its value as the
    next argument (-I dir, -u sym, --param x=y) is one group with it."""
    out, i = [], 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in _ARG_OPTIONS and i + 1 < len(tokens):
            out.append((tok, tokens[i + 1]))
            i += 2
        else:
            out.append((tok,))
            i += 1
    return out


def split_option(group, options):
    """(option, value) when group is one of options, joined (-Idir) or separate."""
    if len(group) == 2 and group[0] in options:
        return group
    for opt in sorted(options, key=len, reverse=True):
        if len(group) == 1 and group[0].startswith(opt) and len(group[0]) > len(opt):
            return opt, group[0][len(opt):]
    return None


def family(group):
    """The option a flag sets. GCC applies options of different families in any
    order; within a family the order matters (the last -O wins, -fno-x undoes
    -fx), so flags are compared per family, in order."""
    tok = group[0]
    if len(group) == 2:
        if tok == "--param":
            return "--param " + group[1].split("=", 1)[0]
        if tok == "-u":
            return "-u " + group[1]
        return tok
    if tok.startswith("-O"):
        return "-O"
    if tok.startswith("-std="):
        return "-std"
    if tok.startswith("-g"):
        return "-g"
    m = re.match(r"^-([fmW])(no-)?([^=]+)", tok)
    if m and not tok.startswith("-Wl,") and not tok.startswith("-Wa,") and not tok.startswith("-Wp,"):
        return "-%s%s" % (m.group(1), m.group(3))
    return tok


def define_from_option(value):
    """(name, body) of the macro -D<value> defines, as GCC reads it: the first
    "=" becomes a space, no "=" means "1", and the name is the leading
    identifier (with its parameter list), so -DRAK3372+RAK5005-O_V1.0 defines
    RAK3372 as "+RAK5005-O_V1.0 1"."""
    text = value.replace("=", " ", 1) if "=" in value else value + " 1"
    return parse_define(text)


def parse_define(text):
    m = _IDENT_RE.match(text)
    if not m:
        return text.strip(), ""
    name, rest = m.group(0), text[m.end():]
    if rest.startswith("("):
        close = rest.find(")")
        if close >= 0:
            name, rest = name + rest[:close + 1], rest[close + 1:]
    return name, " ".join(rest.split())


def header_defines(path):
    """The #define / #undef lines of a forced header as [(op, name, body)], or
    None when it holds anything else (then it is compared as a file)."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return None
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.DOTALL)
    text = re.sub(r"//[^\n]*", "", text)
    ops = []
    for line in text.splitlines():
        line = line.strip()
        if not line or re.match(r"^#\s*pragma\s+once$", line):
            continue
        m = re.match(r"^#\s*define\s+(.*)$", line)
        if m:
            ops.append(("define",) + parse_define(m.group(1)))
            continue
        m = re.match(r"^#\s*undef\s+(\w+)$", line)
        if m:
            ops.append(("undef", m.group(1), ""))
            continue
        return None
    return ops


class Paths(object):
    """One side's folders, and the placeholders they become in a comparison."""

    def __init__(self, bsp_dir, build_dir, sketch_dir, toolchain_dir, directory=None,
                 libraries_dir=None):
        self.bsp = bsp_dir
        self.build = build_dir
        self.sketch = sketch_dir
        self.toolchain = toolchain_dir
        self.libraries = libraries_dir
        self.directory = directory  # what relative paths in the commands are relative to
        pairs = []
        for path, placeholder in ((bsp_dir, "{bsp}"), (build_dir, "{build}"),
                                  (sketch_dir, "{sketch}"), (toolchain_dir, "{toolchain}"),
                                  (libraries_dir, "{libraries}")):
            if not path:
                continue
            for variant in {os.path.abspath(path), os.path.realpath(path)}:
                pairs.append((variant, placeholder))
        self.pairs = sorted(pairs, key=lambda p: len(p[0]), reverse=True)

    def at(self, directory):
        """The same paths, with relative paths taken from directory (a compile
        database entry's)."""
        other = Paths.__new__(Paths)
        other.__dict__.update(self.__dict__)
        other.directory = directory
        return other

    def absolute(self, path):
        if os.path.isabs(path) or not self.directory:
            return os.path.normpath(path)
        return os.path.normpath(os.path.join(self.directory, path))

    def placeholder(self, text):
        for path, placeholder in self.pairs:
            text = text.replace(path, placeholder)
        return text

    def resolve(self, text):
        """The path a placeholder text stands for on this side."""
        for placeholder, path in (("{bsp}", self.bsp), ("{build}", self.build),
                                  ("{sketch}", self.sketch), ("{toolchain}", self.toolchain),
                                  ("{libraries}", self.libraries)):
            if placeholder in text and path:
                text = text.replace(placeholder, path)
        return self.absolute(text)

    def key(self, path, variant=None):
        """Where a source file comes from, the same on both sides: bsp:<path in
        the package>, sketch:<path in the sketch>, lib:<library>/<path>, or
        other:<path>."""
        path = self.absolute(path)
        for root, prefix in ((self.bsp, "bsp:"), (self.sketch, "sketch:"),
                             (os.path.join(self.build, "sketch"), "sketch:"),
                             (self.libraries, "lib:")):
            if root and within(path, root):
                return prefix + os.path.relpath(os.path.realpath(path), os.path.realpath(root)).replace(os.sep, "/")
        if variant and os.path.basename(path) == "version.c" and within(path, self.build):
            # PlatformIO compiles a stamped copy of the variant's version.c
            # from its build folder.
            return "bsp:variants/%s/version.c" % variant
        if within(path, self.build):
            return "build:" + os.path.relpath(path, self.build).replace(os.sep, "/")
        return "other:" + path


class Unit(object):
    """One compiled source file on one side, its command split into the parts
    the comparison looks at."""

    def __init__(self, key, source, tool, raw, output):
        self.key = key
        self.source = source
        self.tool = tool
        self.raw = raw
        self.output = output
        self.kind = {"c": "C", "cpp": "C++", "cc": "C++", "cxx": "C++", "S": "assembler",
                     "s": "assembler"}.get(source.rsplit(".", 1)[-1], "other")
        self.defines = collections.OrderedDict()
        self.includes = []
        self.forced = []          # forced headers compared as files
        self.flags = collections.OrderedDict()  # family -> [flag text, ...]
        self.notes = collections.Counter()


def parse_compile(raw, source, output, paths, removed=(), variant=None):
    """A Unit from a compile command's arguments."""
    unit = Unit(paths.key(source, variant), source, os.path.basename(raw[0]), raw, output)
    tokens = [t for t in raw[1:] if t not in removed]
    source_abs = paths.absolute(source)
    state = collections.OrderedDict()
    forced_ops = []
    seen_includes = set()
    for group in groups(tokens):
        if len(group) == 1 and paths.absolute(group[0]) == source_abs:
            continue
        if group[0] in _DROPPED and len(group) == 1:
            continue
        if group[0] in _DROPPED_WITH_ARG and len(group) == 2:
            continue
        opt = split_option(group, {"-D"})
        if opt:
            name, body = define_from_option(opt[1])
            state[name] = body
            continue
        opt = split_option(group, {"-U"})
        if opt:
            state.pop(opt[1], None)
            continue
        opt = split_option(group, set(_INCLUDE_DIR_OPTIONS))
        if opt:
            path = paths.absolute(opt[1])
            if not os.path.isdir(path):
                unit.notes["include folders that do not exist, dropped"] += 1
                continue
            entry = "%s %s" % (opt[0], paths.placeholder(path))
            if entry in seen_includes:
                unit.notes["repeated include folders, dropped"] += 1
                continue
            seen_includes.add(entry)
            unit.includes.append(entry)
            continue
        opt = split_option(group, {"-include", "-imacros"})
        if opt:
            path = paths.absolute(opt[1])
            ops = header_defines(path) if opt[0] == "-include" else None
            if ops is None:
                digest = sha256_file(path) if os.path.isfile(path) else "missing"
                unit.forced.append((opt[0], os.path.basename(path), digest))
            else:
                forced_ops.extend(ops)
                unit.notes["forced header %s read as the macros it defines"
                           % paths.placeholder(path)] += 1
            continue
        text = " ".join(paths.placeholder(t) for t in group)
        unit.flags.setdefault(family(group), []).append(text)
    # GCC reads -D and -U in order, then the forced headers.
    for op, name, body in forced_ops:
        if op == "define":
            state[name] = body
        else:
            state.pop(name, None)
    unit.defines = collections.OrderedDict(
        (name, paths.placeholder(body)) for name, body in state.items())
    return unit


def compare_units(a, b):
    """Differences between two Units of one source, as a list of
    (aspect, detail, arduino value, platformio value)."""
    diffs = []
    if a.tool != b.tool:
        diffs.append(("compiler", "", a.tool, b.tool))
    for name in list(a.defines) + [n for n in b.defines if n not in a.defines]:
        va, vb = a.defines.get(name), b.defines.get(name)
        if va != vb:
            diffs.append(("define", name, va, vb))
    if a.includes != b.includes:
        diffs.append(("include folders", "", a.includes, b.includes))
    if a.forced != b.forced:
        diffs.append(("forced headers", "", a.forced, b.forced))
    for fam in list(a.flags) + [f for f in b.flags if f not in a.flags]:
        fa, fb = a.flags.get(fam, []), b.flags.get(fam, [])
        if fa != fb:
            diffs.append(("flag", fam, fa, fb))
    return diffs


def accepted_unit_difference(diff, key, no_clash=None):
    """The ACCEPTED entries that together explain one unit difference, or [].

    no_clash(library_folders, other_folders) says whether no header in the
    library folders has a namesake in the others (header_checker); without
    it, a library's place in the include order is never accepted."""
    aspect, detail, va, vb = diff
    if aspect == "flag" and detail == "-w" and va == ["-w"] and vb == [] \
            and key.startswith(("sketch:", "lib:")):
        return ["warnings"]
    if aspect == "define" and detail == "PLATFORMIO" and va is None and vb is not None \
            and re.match(r"^\d+$", vb or ""):
        return ["platformio-define"]
    if aspect == "include folders":
        rules, rest = [], list(vb)
        if key.startswith("sketch:") and rest[:1] == ["-I {sketch}"]:
            rules.append("sketch-include")
            rest = rest[1:]
        if rest == va:
            return rules
        libraries = [e for e in rest if e.split(" ", 1)[-1].startswith("{libraries}")]
        others = [e for e in rest if e not in libraries]
        if libraries and others + libraries == va and no_clash and no_clash(libraries, others):
            return rules + ["library-include"]
    return []


def accepted_link_difference(diff):
    aspect, detail, va, vb = diff
    if aspect == "link flag" and detail == "-save-temps" and va == ["-save-temps"] and vb == []:
        return "link-save-temps"
    return None


def shadowed_sources(keys, core):
    """Core sources whose object a same-named core source archived later
    replaces in arduino-cli's core.a (walk order, by path)."""
    prefix = "bsp:cores/%s/" % core
    by_name = collections.defaultdict(list)
    for key in keys:
        if key.startswith(prefix) and key.rsplit(".", 1)[-1] in ("c", "cpp", "S"):
            by_name[key.rsplit("/", 1)[-1]].append(key)
    shadowed = set()
    for found in by_name.values():
        found.sort(key=lambda k: k[len(prefix):].split("/"))
        shadowed.update(found[:-1])
    return shadowed


# ---------------------------------------------------------------------------
# The link
# ---------------------------------------------------------------------------

class Link(object):
    def __init__(self):
        self.driver = None
        self.flags = collections.OrderedDict()
        self.libpath = []
        self.ldscript = None
        self.objects = []
        self.libs = []
        self.raw = []
        self.core_archive = None


def parse_link(raw, paths, object_keys, core_archives):
    """A Link from a link command. object_keys maps object files (absolute) to
    the source keys they were compiled from; core_archives are the archive
    names holding the BSP core (core.a, libFrameworkRUI3.a)."""
    link = Link()
    link.raw = raw
    link.driver = os.path.basename(raw[0])
    libdirs = []
    pending_script = None
    for group in groups(raw[1:]):
        tok = group[0]
        if tok == "-o" and len(group) == 2:
            continue
        if tok.startswith("-Wl,-Map,") or tok.startswith("-Wl,-Map="):
            continue
        opt = split_option(group, {"-L"})
        if opt:
            path = paths.absolute(opt[1])
            libdirs.append(path)
            if os.path.isdir(path):
                entry = paths.placeholder(path)
                if entry not in link.libpath:
                    link.libpath.append(entry)
            continue
        opt = split_option(group, {"-T"})
        if opt:
            pending_script = opt[1]
            continue
        opt = split_option(group, {"-l"})
        if opt:
            # -l:file.a names an archive file, which the builder passes by
            # its path instead; compare the file either way.
            if opt[1].startswith(":"):
                found = next((os.path.join(d, opt[1][1:]) for d in libdirs
                              if os.path.isfile(os.path.join(d, opt[1][1:]))), None)
                if found:
                    link.libs.append(paths.placeholder(found))
                    continue
            link.libs.append("-l" + opt[1])
            continue
        if tok in ("-Wl,--start-group", "-Wl,--end-group"):
            link.libs.append(tok)
            continue
        if len(group) == 1 and tok.endswith((".o", ".a")):
            path = paths.absolute(tok)
            if tok.endswith(".o"):
                link.objects.append(object_keys.get(path, paths.placeholder(path)))
            elif os.path.basename(path) in core_archives:
                link.libs.append("{core archive}")
                link.core_archive = path
            else:
                link.libs.append(paths.placeholder(path))
            continue
        link.flags.setdefault(family(group), []).append(
            " ".join(paths.placeholder(t) for t in group))
    if pending_script:
        script = paths.absolute(pending_script) if os.path.sep in pending_script else None
        if not script or not os.path.isfile(script):
            script = next((os.path.join(d, pending_script) for d in libdirs
                           if os.path.isfile(os.path.join(d, pending_script))), pending_script)
        link.ldscript = paths.placeholder(script)
    return link


def archive_members(path):
    """The member names of a GNU ar archive, in order (pure Python)."""
    return [name for name, _ in archive_entries(path)]


def archive_entries(path):
    """The members of a GNU ar archive, in order, as (name, bytes)."""
    with open(path, "rb") as f:
        data = f.read()
    if not data.startswith(b"!<arch>\n"):
        raise ValueError("%s is not an ar archive" % path)
    names, long_names, pos = [], b"", 8
    while pos + 60 <= len(data):
        header = data[pos:pos + 60]
        name = header[:16].decode("utf-8", "replace").rstrip()
        size = int(header[48:58].decode("ascii").strip() or 0)
        body = data[pos + 60:pos + 60 + size]
        if name == "//":
            long_names = body
        elif name in ("/", "/SYM64/"):
            pass  # the symbol index
        elif name.startswith("#1/"):
            length = int(name[3:])
            names.append((body[:length].decode("utf-8", "replace").rstrip("\0"), body[length:]))
        elif name.startswith("/") and name[1:].isdigit():
            start = int(name[1:])
            end = long_names.find(b"/\n", start)
            names.append((long_names[start:end if end >= 0 else None].decode("utf-8", "replace"),
                          body))
        else:
            names.append((name[:-1] if name.endswith("/") else name, body))
        pos += 60 + size + (size & 1)
    return names


def compare_links(a, b):
    diffs = []
    if a.driver != b.driver:
        diffs.append(("link driver", "", a.driver, b.driver))
    for fam in list(a.flags) + [f for f in b.flags if f not in a.flags]:
        fa, fb = a.flags.get(fam, []), b.flags.get(fam, [])
        if fa != fb:
            diffs.append(("link flag", fam, fa, fb))
    if a.ldscript != b.ldscript:
        diffs.append(("linker script", "", a.ldscript, b.ldscript))
    if a.libpath != b.libpath:
        diffs.append(("library folders", "", a.libpath, b.libpath))
    if a.objects != b.objects:
        what = "object order" if sorted(a.objects) == sorted(b.objects) else "objects"
        diffs.append((what, "", a.objects, b.objects))
    if a.libs != b.libs:
        diffs.append(("libraries", "", a.libs, b.libs))
    # The order of an archive's members decides the order in which the linker
    # pulls them in, so it changes the image's layout.
    if a.core_archive and b.core_archive and os.path.isfile(a.core_archive) \
            and os.path.isfile(b.core_archive):
        ma, mb = archive_members(a.core_archive), archive_members(b.core_archive)
        if ma != mb:
            what = "core archive member order" if sorted(ma) == sorted(mb) else "core archive members"
            diffs.append((what, "", ma, mb))
    return diffs


# ---------------------------------------------------------------------------
# The images
# ---------------------------------------------------------------------------

def compare_images(path_a, path_b, max_listed=25):
    """Compare two ELF images. The allocated sections decide; symbols are
    diagnostics."""
    a, b = elf.read_elf(path_a), elf.read_elf(path_b)
    sa = collections.OrderedDict((s.name, s) for s in a.alloc_sections())
    sb = collections.OrderedDict((s.name, s) for s in b.alloc_sections())
    sections, differing = [], 0
    for name in list(sa) + [n for n in sb if n not in sa]:
        x, y = sa.get(name), sb.get(name)
        row = {"name": name,
               "arduino": None if x is None else {"addr": x.addr, "size": x.size},
               "platformio": None if y is None else {"addr": y.addr, "size": y.size}}
        if x is None or y is None:
            row["differing_bytes"] = (x or y).size
            row["same"] = False
        else:
            if x.nobits and y.nobits:
                diff = abs(x.size - y.size)
            else:
                common = min(len(x.data), len(y.data))
                diff = sum(1 for i in range(common) if x.data[i] != y.data[i]) + \
                    abs(len(x.data) - len(y.data))
            row["differing_bytes"] = diff
            row["same"] = diff == 0 and x.addr == y.addr and x.size == y.size
        differing += row["differing_bytes"]
        sections.append(row)

    symbols = {"available": a.symbols is not None and b.symbols is not None}
    if symbols["available"]:
        # Local symbols of different objects can share a name (CSWTCH.6,
        # static helpers), so each name maps to all its symbols, compared as
        # sorted lists.
        def table(image):
            out = collections.OrderedDict()
            for s in image.symbols:
                if s.name and s.size and s.type in (elf.STT_FUNC, elf.STT_OBJECT) \
                        and 0 < s.shndx < elf.SHN_LORESERVE:
                    out.setdefault(s.name, []).append(s)
            return out
        ta, tb = table(a), table(b)
        only_a = [n for n in ta if n not in tb]
        only_b = [n for n in tb if n not in ta]
        resized, changed, moved = [], [], 0
        for name in ta:
            if name not in tb:
                continue
            xs, ys = ta[name], tb[name]
            sizes_a, sizes_b = sorted(x.size for x in xs), sorted(y.size for y in ys)
            if sizes_a != sizes_b:
                resized.append((name, "/".join(map(str, sizes_a)), "/".join(map(str, sizes_b))))
                continue
            bytes_a = sorted(a.symbol_bytes(x) or b"" for x in xs)
            bytes_b = sorted(b.symbol_bytes(y) or b"" for y in ys)
            if bytes_a != bytes_b:
                changed.append((name, sum(sizes_a)))
            if sorted(x.address for x in xs) != sorted(y.address for y in ys):
                moved += 1
        symbols.update({
            "compared": len(set(ta) & set(tb)),
            "only_arduino": only_a[:max_listed], "only_arduino_count": len(only_a),
            "only_platformio": only_b[:max_listed], "only_platformio_count": len(only_b),
            "resized": resized[:max_listed], "resized_count": len(resized),
            "changed": changed[:max_listed], "changed_count": len(changed),
            "moved_count": moved,
        })
    return {"same": all(r["same"] for r in sections), "differing_bytes": differing,
            "sections": sections, "symbols": symbols}


def constructors(image):
    """The functions the image's constructor table (__init_array_start to
    __init_array_end) calls, in order, by name; None when the image lacks the
    symbols or the table."""
    if image.symbols is None:
        return None
    values = {s.name: s.value for s in image.symbols if s.name}
    start, end = values.get("__init_array_start"), values.get("__init_array_end")
    if start is None or end is None:
        return None
    if start == end:
        return []
    section = next((s for s in image.alloc_sections()
                    if not s.nobits and s.addr <= start and end <= s.addr + s.size), None)
    if section is None:
        return None
    names = {}
    for s in image.symbols:
        if s.type == elf.STT_FUNC and s.name:
            names.setdefault(s.address, s.name)
    out = []
    for address in range(start, end, 4):
        (pointer,) = struct.unpack_from("<I", section.data, address - section.addr)
        out.append(names.get(pointer & ~1, "0x%x" % pointer))
    return out


def map_archive_members(path, base, skip=()):
    """The archive members a linker map says the link pulled in:
    {(archive file name, member): archive path}, leaving out the archives
    named in skip. Relative archive paths are taken from base."""
    with open(path, encoding="utf-8", errors="replace") as f:
        text = f.read()
    head = "Archive member included to satisfy reference by file (symbol)"
    if head not in text:
        return {}
    block = re.split(r"\n(?:Allocating common symbols|Discarded input sections|Memory Configuration)",
                     text.split(head, 1)[1])[0]
    members = {}
    for m in re.finditer(r"^(\S+\.a)\(([^)]+)\)", block, re.MULTILINE):
        archive = m.group(1)
        if os.path.basename(archive) in skip:
            continue
        if not os.path.isabs(archive):
            archive = os.path.join(base, archive)
        members.setdefault((os.path.basename(archive), m.group(2)), os.path.normpath(archive))
    return members


def same_member(data_a, data_b):
    """Whether two object files define the same code and data: the same
    allocated sections with the same bytes, the same relocations of them (by
    what they point at), and the same global symbols (by name, size, type and
    section), defined or undefined. Debug sections are left out."""
    try:
        a, b = elf.parse_elf(data_a), elf.parse_elf(data_b)
    except elf.ElfError:
        return False

    def sections(image):
        return [(s.name, s.size if s.nobits else s.data) for s in image.alloc_sections()]

    def globals_(image):
        out = []
        for s in image.symbols or []:
            if s.bind and s.name:
                where = image.sections[s.shndx].name if 0 < s.shndx < len(image.sections) else s.shndx
                out.append((s.name, s.size, s.type, where))
        return sorted(out)
    return sections(a) == sections(b) and globals_(a) == globals_(b) \
        and sorted(a.relocations(), key=repr) == sorted(b.relocations(), key=repr)


def unused_assembler_defines(kind, remaining, object_a, object_b):
    """Whether the differences left in a unit are defines that only PlatformIO
    passes to an assembler source, and change nothing in its object."""
    return bool(remaining) and kind == "assembler" \
        and all(d[0] == "define" and d[2] is None for d in remaining) \
        and same_object(object_a, object_b)


def same_object(path_a, path_b):
    """same_member for two object files on disk; False when one is missing."""
    if not path_a or not path_b:
        return False
    try:
        with open(path_a, "rb") as fa, open(path_b, "rb") as fb:
            return same_member(fa.read(), fb.read())
    except OSError:
        return False


def pair_members(only_a, only_b, path_a, path_b):
    """Pair the library members only one side pulled in with a member of the
    other side that has the same code (same_member): when the libraries are
    searched in another order, a function can come from another library's
    copy of it. only_a and only_b are (archive name, member) keys; path_a and
    path_b give their archive paths. Returns the pairs and the members left
    without one."""
    cache = {}

    def data(key, paths):
        archive = paths[key]
        if archive not in cache:
            entries = {}
            try:
                for name, body in archive_entries(archive):
                    entries.setdefault(name, body)
            except (OSError, ValueError):
                pass
            cache[archive] = entries
        return cache[archive].get(key[1])

    left = list(only_b)
    pairs, unpaired = [], []
    for key in only_a:
        body = data(key, path_a)
        match = None
        for other in left:
            other_body = data(other, path_b)
            if body is not None and other_body is not None and same_member(body, other_body):
                match = other
                break
        if match:
            pairs.append((key, match))
            left.remove(match)
        else:
            unpaired.append(key)
    return pairs, unpaired + left


def archive_lines(log_path):
    """{archive: [members, in order]} from the ar commands in a build log, as
    written there (relative to the build's folder)."""
    found = {}
    with open(log_path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if line.startswith("$ ") or not line.strip():
                continue
            try:
                tokens = shlex.split(line.strip())
            except ValueError:
                continue
            if len(tokens) > 3 and os.path.basename(tokens[0]).endswith("-ar") \
                    and tokens[1] == "rcs" and tokens[2].endswith(".a"):
                found[tokens[2]] = tokens[3:]
    return found


# Link differences that move code without changing which code is linked, when
# layout_check shows the code is the same.
def layout_form(diff, archived, archive_libs):
    """Whether a link difference has the form of a layout difference:
    - the driver is gcc on one side and g++ on the other; the recipes link
      -lstdc++ and -lm themselves, so the driver only changes the order in
      which libraries are searched;
    - the same objects in another order, or the same objects once those
      PlatformIO links from its library archives (archived, their source
      keys) are counted;
    - the same libraries in another order, once PlatformIO's library archives
      (archive_libs, as placeholders) are left out;
    - the core archive's members in another order."""
    aspect, _, va, vb = diff
    if aspect == "link driver":
        drivers = {"arm-none-eabi-gcc", "arm-none-eabi-g++"}
        return va in drivers and vb in drivers
    if aspect in ("object order", "core archive member order"):
        return True
    if aspect == "objects":
        return sorted(va) == sorted(list(vb) + list(archived))
    if aspect == "libraries":
        return sorted(va) == sorted(lib for lib in vb if lib not in archive_libs)
    return False


def layout_check(p_link_raw, project, compilers, toolchain_dir, a_objects, p_objects, p_archives,
                 folder, a_elf, p_elf, image, a_map, p_map):
    """Whether two links that differ link the same code, only in other places.

    - arduino-cli's objects, linked with PlatformIO's command (PlatformIO's
      archives rebuilt from arduino-cli's objects, in PlatformIO's member
      order), give PlatformIO's image byte for byte: the objects are the same.
    - Both images define the same functions and data, with the same sizes.
    - Both call the same constructors, in the same order.
    - Both pulled the same members out of the toolchain's and the BSP's
      libraries, or members with the same code.

    p_archives maps PlatformIO's archives to their members, all absolute."""
    result = {"equivalent": False}
    os.makedirs(folder, exist_ok=True)
    arduino_of = {key: path for path, key in a_objects.items()}

    def absolute(token):
        return os.path.normpath(token if os.path.isabs(token) else os.path.join(project, token))

    def arduino_object(path):
        key = p_objects.get(path)
        return arduino_of.get(key) if key else None

    ar = os.path.join(toolchain_dir, "bin", "arm-none-eabi-ar")
    elf_out, map_out = os.path.join(folder, "firmware.elf"), os.path.join(folder, "firmware.map")
    command = [compilers.get(os.path.basename(p_link_raw[0]), p_link_raw[0])]
    tokens, i = p_link_raw[1:], 0
    while i < len(tokens):
        token = tokens[i]
        if token == "-o" and i + 1 < len(tokens):
            command += ["-o", elf_out]
            i += 2
            continue
        if token.startswith(("-Wl,-Map,", "-Wl,-Map=")):
            command.append("-Wl,-Map," + map_out)
        elif token.endswith(".o"):
            replacement = arduino_object(absolute(token))
            if not replacement:
                result["reason"] = "arduino-cli built no object for %s" % token
                return result
            command.append(replacement)
        elif token.endswith(".a") and absolute(token) in p_archives:
            members = [arduino_object(m) for m in p_archives[absolute(token)]]
            if not all(members):
                result["reason"] = "arduino-cli built no object for a member of %s" % token
                return result
            rebuilt = os.path.join(folder, os.path.basename(token))
            if os.path.exists(rebuilt):
                os.remove(rebuilt)
            if run([ar, "rcs", rebuilt] + members, os.path.join(folder, "ar.log"), cwd=project):
                result["reason"] = "rebuilding %s failed" % token
                return result
            command.append(rebuilt)
        else:
            command.append(token)
        i += 1
    log_path = os.path.join(folder, "link.log")
    if run(command, log_path, cwd=project):
        result["reason"] = "relinking failed:\n%s" % log_tail(log_path)
        return result
    relinked = compare_images(elf_out, p_elf)
    result["relinked_same"] = relinked["same"]
    result["relinked_differing_bytes"] = relinked["differing_bytes"]

    symbols = image["symbols"]
    result["symbols_same"] = bool(symbols["available"]) and not (
        symbols["only_arduino_count"] or symbols["only_platformio_count"] or symbols["resized_count"])

    ca, cp = constructors(elf.read_elf(a_elf)), constructors(elf.read_elf(p_elf))
    result["constructors"] = {"arduino": ca, "platformio": cp}
    result["constructors_same"] = ca is not None and ca == cp

    skip = {os.path.basename(a) for a in p_archives} | {"core.a"}
    if os.path.isfile(a_map) and os.path.isfile(p_map):
        ma = map_archive_members(a_map, os.path.dirname(a_elf), skip)
        mp = map_archive_members(p_map, project, skip)
        pairs, unpaired = pair_members(sorted(set(ma) - set(mp)), sorted(set(mp) - set(ma)), ma, mp)
        result["members_pulled"] = {"arduino": len(ma), "platformio": len(mp)}
        result["members_swapped"] = [["%s(%s)" % a, "%s(%s)" % b] for a, b in pairs]
        result["members_unpaired"] = ["%s(%s)" % k for k in unpaired]
        result["members_same"] = not unpaired
    else:
        result["members_same"] = False

    result["equivalent"] = bool(result["relinked_same"] and result["symbols_same"]
                                and result["constructors_same"] and result["members_same"])
    if not result["equivalent"]:
        result["reason"] = "; ".join(text for text, ok in (
            ("arduino-cli's objects linked with PlatformIO's command give another image",
             result["relinked_same"]),
            ("the images define other functions or data, or other sizes", result["symbols_same"]),
            ("the constructors differ", result["constructors_same"]),
            ("the links pull other library members", result["members_same"])) if not ok)
    return result


def header_checker(paths):
    """no_clash(library_folders, other_folders) for accepted_unit_difference:
    true when no file under a library's include folder has the same relative
    path under another include folder, so the order of the two cannot change
    which header a source gets."""
    cache = {}

    def files_under(folder):
        if folder not in cache:
            found = set()
            for dirpath, _, filenames in os.walk(folder):
                for name in filenames:
                    found.add(os.path.relpath(os.path.join(dirpath, name), folder))
            cache[folder] = found
        return cache[folder]

    def folder_of(entry):
        return paths.resolve(entry.split(" ", 1)[-1])

    def no_clash(libraries, others):
        other_folders = [folder_of(e) for e in others]
        for entry in libraries:
            for rel in files_under(folder_of(entry)):
                if any(os.path.exists(os.path.join(d, rel)) for d in other_folders):
                    return False
        return True
    return no_clash


def output_hashes(files):
    return {label: sha256_file(path) if path and os.path.isfile(path) else None
            for label, path in files.items()}


# ---------------------------------------------------------------------------
# Running the two builds
# ---------------------------------------------------------------------------

def run(cmd, log_path, env=None, cwd=None):
    """Run cmd with its output in log_path; the exit code."""
    with open(log_path, "w", encoding="utf-8") as out:
        out.write("$ %s\n" % " ".join(shlex.quote(c) for c in cmd))
        out.flush()
        return subprocess.run(cmd, stdout=out, stderr=subprocess.STDOUT, env=env, cwd=cwd).returncode


def log_tail(path, lines=25):
    with open(path, encoding="utf-8", errors="replace") as f:
        return "".join(f.readlines()[-lines:])


def find_pio():
    for name in ("pio", "platformio"):
        found = shutil.which(name)
        if found:
            return found
    penv = os.path.join(os.path.expanduser("~"), ".platformio", "penv",
                        "Scripts" if os.name == "nt" else "bin", "pio")
    if os.path.isfile(penv):
        return penv
    raise Refused("PlatformIO's pio command is not on PATH")


def capture(cmd, env=None):
    result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            universal_newlines=True, env=env)
    return result.returncode, result.stdout


def read_json_output(text):
    """The JSON document in a command's output (pio may print progress first)."""
    start = text.find("{")
    if start < 0:
        raise ValueError("no JSON in output")
    return json.loads(text[start:])


def package_version(folder):
    try:
        with open(os.path.join(folder, "package.json")) as f:
            return json.load(f).get("version")
    except (OSError, ValueError):
        return None


def git_state():
    code, commit = capture(["git", "-C", PLATFORM_DIR, "rev-parse", "HEAD"])
    if code:
        return None
    _, status = capture(["git", "-C", PLATFORM_DIR, "status", "--porcelain", "--untracked-files=no"])
    return commit.strip() + (" (with uncommitted changes)" if status.strip() else "")


def compile_lines(log_path, compilers):
    """The compile commands (argument lists) in a verbose build log."""
    found = []
    with open(log_path, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("$ "):
                continue
            try:
                tokens = shlex.split(line)
            except ValueError:
                continue
            if tokens and os.path.basename(tokens[0]) in compilers and "-c" in tokens \
                    and "-E" not in tokens:
                found.append(tokens)
    return found


def link_line(log_path, compilers, output_suffix):
    with open(log_path, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                tokens = shlex.split(line.strip())
            except ValueError:
                continue
            if tokens and os.path.basename(tokens[0]) in compilers and "-o" in tokens:
                target = tokens[tokens.index("-o") + 1] if tokens.index("-o") + 1 < len(tokens) else ""
                if target.endswith(output_suffix) and "-c" not in tokens:
                    return tokens
    return None


COMPILERS = ("arm-none-eabi-gcc", "arm-none-eabi-g++")


class Setup(object):
    """What every board's comparison shares: the tools, the folders and the pin."""

    def __init__(self, out, cache):
        self.out = out
        self.cache = cache
        self.cli = fetch_arduino_cli(cache)
        self.pio = find_pio()
        arduino = os.path.join(out, "arduino")
        self.arduino_folders = {
            "data": os.path.join(cache, "arduino-data"),
            "downloads": os.path.join(cache, "arduino-downloads"),
            "user": os.path.join(arduino, "user"),
            "build_cache": os.path.join(arduino, "build-cache"),
            "tmp": os.path.join(arduino, "tmp"),
        }
        check_folders(self.arduino_folders, [out, cache])
        for path in self.arduino_folders.values():
            os.makedirs(path, exist_ok=True)
        self.config = os.path.join(arduino, "arduino-cli.yaml")
        with open(self.config, "w") as f:
            f.write(arduino_config(self.arduino_folders))
        self.env = arduino_environment(os.environ, self.arduino_folders["tmp"])

        self.pin = bsp.pinned_release(os.path.join(PLATFORM_DIR, "platform.json"))
        self.bsp_version = bsp.package_version(self.pin["tag"], self.pin["revision"])

        ctags = os.path.join(self.arduino_folders["data"], "packages", "builtin", "tools", "ctags")
        if not os.path.isdir(ctags) or not os.path.isfile(
                os.path.join(self.arduino_folders["data"], "package_index.json")):
            log("arduino-cli: first run, downloading its indexes and builtin tools")
            code = run([self.cli, "--config-file", self.config, "--no-color", "core", "update-index"],
                       os.path.join(arduino, "bootstrap.log"), env=self.env)
            if code or not os.path.isdir(ctags):
                raise Refused("arduino-cli could not install its builtin tools (ctags); its first "
                              "run needs downloads.arduino.cc (log: %s)"
                              % os.path.join(arduino, "bootstrap.log"))
        self.ctags_version = ", ".join(sorted(os.listdir(ctags)))
        _, version = capture([self.cli, "version"], env=self.env)
        self.cli_version = version.strip()
        _, version = capture([self.pio, "--version"])
        self.pio_version = version.strip()
        with open(os.path.join(PLATFORM_DIR, "platform.json")) as f:
            self.platform_version = json.load(f).get("version")
        self.commit = git_state()
        self.bsp_copies = {}

    def bsp_copy(self, arch, source):
        """The sketchbook copy of a BSP package, made once per run."""
        if arch not in self.bsp_copies:
            dest = os.path.join(self.arduino_folders["user"], "hardware", VENDOR, arch)
            log("copying %s to the private sketchbook" % source)
            shutil.copytree(source, dest, symlinks=True)
            self.bsp_copies[arch] = dest
        return self.bsp_copies[arch]


def check_versions(package, bsp_version, pinned_version, release, toolchain_version):
    """Refuse a comparison of anything but the pinned BSP and the toolchain."""
    if bsp_version != pinned_version:
        raise Refused("the %s package PlatformIO uses is %s, but platform.json pins %s (%s)"
                      % (package, bsp_version, pinned_version, release))
    if toolchain_version != TOOLCHAIN_VERSION:
        raise Refused("PlatformIO compiles with %s %s, not %s"
                      % (TOOLCHAIN_PACKAGE, toolchain_version, TOOLCHAIN_VERSION))


def extra_flag_overrides(props, flags):
    """Build properties that append flags to the C and C++ extra flags, after
    the board's, its menu options' and the host's values, which arduino-cli
    would otherwise replace (STM32's compiler.cpp.extra_flags is -DDEBUG).
    Not to assembler sources: PlatformIO passes its own map (rui3.py, CCFLAGS)
    and build_flags to C and C++ sources only."""
    out = []
    for key in ("compiler.c.extra_flags", "compiler.cpp.extra_flags"):
        current = props.get(key, "")
        out.append((key, (current + " " + " ".join(flags)).strip(), current))
    return out


def decide(report):
    """Set the verdict and exit code from the differences left."""
    if report["differences"]:
        report["verdict"], report["exit"] = "different", EXIT_DIFFERENT
    elif report["accepted"]:
        report["verdict"], report["exit"] = "same, apart from accepted differences", EXIT_SAME
    else:
        report["verdict"], report["exit"] = "same", EXIT_SAME
    return report


def render_ini(board, sketch_dir, build_dir, selections, build_flags, libraries=()):
    lines = [
        "; Written by tools/parity.py",
        "[platformio]",
        "src_dir = %s" % sketch_dir,
        "build_dir = %s" % build_dir,
        "",
        "[env:%s]" % ENV_NAME,
        "platform = symlink://%s" % PLATFORM_DIR,
        "board = %s" % board,
        "framework = arduino",
    ]
    for menu, option in selections.items():
        lines.append("board_build.rui3.%s = %s" % (menu, option))
    if build_flags:
        lines.append("build_flags =")
        lines.extend("    %s" % flag for flag in build_flags)
    if libraries:
        lines.append("lib_deps =")
        lines.extend("    symlink://%s" % path for path in libraries)
    return "\n".join(lines) + "\n"


def fqbn(arch, board_id, selections):
    text = "%s:%s:%s" % (VENDOR, arch, board_id)
    if selections:
        text += ":" + ",".join("%s=%s" % item for item in selections.items())
    return text


def disabled_recipes(props):
    """Recipe keys the Arduino side replaces with a no-op: every hook (RAK's
    pre-build hook rewrites version.c inside the BSP; nRF52's post-objcopy hooks
    need nrfutil and mergehex) and every upload-package recipe. Neither makes
    the application image."""
    return [k for k in props
            if (k.startswith("recipe.hooks.") or k.startswith("recipe.objcopy.zip"))
            and (k.endswith(".pattern") or ".pattern." in k)]


def path_maps(prefixes):
    """-fmacro-prefix-map flags for (path, replacement) pairs. GCC tries the
    maps given last first, so a folder inside another comes after it."""
    return ["-fmacro-prefix-map=%s=%s" % (path, new) for path, new in prefixes]


def run_board(setup, board, sketch, options, pio_flags, libraries=()):
    """Build sketch for board on both sides and compare; returns the report dict."""
    out = os.path.join(setup.out, board)
    os.makedirs(out)
    manifest_path = os.path.join(PLATFORM_DIR, "boards", board + ".json")
    if not os.path.isfile(manifest_path):
        raise Refused("unknown board %r (no boards/%s.json)" % (board, board))
    with open(manifest_path) as f:
        build = json.load(f)["build"]
    core, upstream_board = build["core"], build["rui3"]["board"]
    fam = rui3_recipe.FAMILIES[core]
    arch = fam["arch"]
    sketch_dir, sketch_name = sketch

    # The PlatformIO project, and what PlatformIO resolves for it.
    project = os.path.join(out, "pio")
    os.makedirs(project)
    pio_build = os.path.join(project, "build")
    pio_build_env = os.path.join(pio_build, ENV_NAME)
    pio_maps = path_maps([(pio_build_env, "build"), (sketch_dir, "sketch")])
    ini = os.path.join(project, "platformio.ini")
    with open(ini, "w") as f:
        f.write(render_ini(board, sketch_dir, pio_build, options, pio_maps + pio_flags, libraries))
    log("%s: resolving the PlatformIO build" % board)
    code = run([setup.pio, "pkg", "install", "-d", project, "-e", ENV_NAME],
               os.path.join(out, "pio-install.log"))
    if code:
        raise Refused("pio pkg install failed:\n%s" % log_tail(os.path.join(out, "pio-install.log")))
    code, text = capture([setup.pio, "project", "metadata", "-d", project, "-e", ENV_NAME, "--json-output"])
    try:
        meta = read_json_output(text)[ENV_NAME]
    except (ValueError, KeyError):
        raise Refused("pio project metadata failed:\n%s" % text[-3000:])
    core_suffix = os.sep + os.path.join("cores", core)
    bsp_dir = next((os.path.dirname(os.path.dirname(p)) for p in meta["includes"]["build"]
                    if os.path.normpath(p).endswith(core_suffix)), None)
    if not bsp_dir or not os.path.isfile(os.path.join(bsp_dir, "platform.txt")):
        raise Refused("cannot find the %s package in PlatformIO's include folders" % fam["package"])
    toolchain_dir = os.path.dirname(os.path.dirname(os.path.realpath(meta["cc_path"])))
    versions = {"bsp": package_version(bsp_dir), "toolchain": package_version(toolchain_dir)}
    check_versions(fam["package"], versions["bsp"], setup.bsp_version, setup.pin["release"],
                   versions["toolchain"])
    compilers = {os.path.basename(meta["cc_path"]): os.path.realpath(meta["cc_path"]),
                 os.path.basename(meta["cxx_path"]): os.path.realpath(meta["cxx_path"])}

    # Options, resolved to the option ids both sides get.
    resolver = rui3_recipe.Bsp(bsp_dir)
    try:
        chosen = resolver.select(upstream_board, options)
    except rui3_recipe.RecipeError as e:
        raise Refused(str(e))
    given = {m.lower() for m in options}
    selections = collections.OrderedDict((m, o) for m, o in chosen.items() if m.lower() in given)
    with open(ini, "w") as f:
        f.write(render_ini(board, sketch_dir, pio_build, selections, pio_maps + pio_flags, libraries))

    variant = None
    props, _ = resolver.properties(upstream_board, selections, arch=arch)
    variant = props.get("build.variant")
    epoch = None
    version_c = os.path.join(bsp_dir, "variants", variant or "", "version.c")
    if variant and os.path.isfile(version_c):
        with open(version_c, encoding="utf-8", errors="replace") as f:
            epoch = version_epoch(f.read())

    # Protected folders, before either build.
    guarded = {"bsp": bsp_dir, "toolchain": toolchain_dir}
    before = {name: manifest(path) for name, path in guarded.items()}
    sketch_before = manifest(sketch_dir)

    # The Arduino side.
    copy = setup.bsp_copy(arch, bsp_dir)
    a_build = os.path.join(out, "arduino", "build")
    os.makedirs(a_build)
    a_props, _ = rui3_recipe.Bsp(copy).properties(upstream_board, selections, arch=arch)
    noop = "%s -c pass" % shlex.quote(sys.executable)
    overrides = [("compiler.path", "%s/" % os.path.join(toolchain_dir, "bin"), None)]
    for key in disabled_recipes(a_props):
        overrides.append((key, noop, a_props[key]))
    a_maps_bsp = path_maps([(copy, ".")])
    a_maps_tool = path_maps([(a_build, "build"), (sketch_dir, "sketch"),
                             (os.path.join(a_build, "sketch"), "sketch")])
    overrides += extra_flag_overrides(a_props, a_maps_bsp + a_maps_tool)
    cmd = [setup.cli, "--config-file", setup.config, "--no-color", "compile", "-v",
           "--fqbn", fqbn(arch, upstream_board, selections), "--warnings", "none",
           "--build-path", a_build]
    for key, value, _ in overrides:
        cmd += ["--build-property", "%s=%s" % (key, value)]
    cmd.append(sketch_dir)
    a_log = os.path.join(out, "arduino-build.log")
    log("%s: building with arduino-cli" % board)
    a_code = run(cmd, a_log, env=setup.env)

    # The PlatformIO side, after the Arduino one: PlatformIO writes the
    # converted sketch (<name>.ino.cpp) into the sketch folder while it builds.
    p_env = dict(os.environ)
    if epoch is not None:
        p_env["SOURCE_DATE_EPOCH"] = str(epoch)
    p_log = os.path.join(out, "pio-build.log")
    log("%s: building with PlatformIO" % board)
    p_code = run([setup.pio, "run", "-d", project, "-e", ENV_NAME, "-v"], p_log, env=p_env)
    p_db_code = run([setup.pio, "run", "-d", project, "-e", ENV_NAME, "-t", "compiledb"],
                    os.path.join(out, "pio-compiledb.log"), env=p_env)

    after = {name: manifest(path) for name, path in guarded.items()}
    changed = {name: manifest_changes(before[name], after[name]) for name in guarded}
    if any(changed.values()):
        raise Refused("a protected folder changed during the builds: %s" % "; ".join(
            "%s (%s): %s" % (n, guarded[n], ", ".join(c[:5])) for n, c in changed.items() if c))
    sketch_changes = manifest_changes(sketch_before, manifest(sketch_dir))
    if sketch_changes:
        raise Refused("the staged sketch changed during the builds: %s" % ", ".join(sketch_changes))

    report = {
        "board": board, "upstream_board": upstream_board, "core": core,
        "sketch": sketch_name, "options": dict(selections), "pio_build_flags": pio_flags,
        "libraries": [os.path.basename(p) for p in libraries],
        "versions": {
            "arduino-cli": setup.cli_version, "ctags": setup.ctags_version,
            "PlatformIO": setup.pio_version, "platform": setup.platform_version,
            "platform commit": setup.commit, fam["package"]: versions["bsp"],
            TOOLCHAIN_PACKAGE: versions["toolchain"], "pinned BSP release": setup.pin["release"],
        },
        "folders": {"bsp (PlatformIO)": bsp_dir, "bsp (arduino-cli copy)": copy,
                    "toolchain": toolchain_dir, "sketch": sketch_dir,
                    "arduino build": a_build, "platformio build": pio_build_env},
        "source_date_epoch": epoch,
        "adjustments": [],
        "accepted": [],
        "differences": [],
        "logs": {"arduino": a_log, "platformio": p_log},
    }
    adjust = report["adjustments"].append
    for key, value, replaced in overrides:
        if key == "compiler.path":
            adjust("arduino-cli: compiler.path set to PlatformIO's toolchain, %s" % value)
        elif key.startswith("compiler."):
            adjust("arduino-cli: %s appended to (was %r): path maps" % (key, replaced))
        else:
            adjust("arduino-cli: %s replaced by a no-op (was: %s)" % (key, replaced))
    adjust("arduino-cli: -fmacro-prefix-map=<BSP copy>=., as PlatformIO maps its own package "
           "(builder/frameworks/rui3.py), so __FILE__ strings in BSP code match")
    adjust("both sides: -fmacro-prefix-map for the staged sketch and the build folders (C and C++), "
           "so the sketch's __FILE__ strings match; these flags are left out of the comparison")
    for path in libraries:
        adjust("library %s: copied into arduino-cli's private sketchbook, and given to PlatformIO "
               "as lib_deps = symlink://, so both compile the same files" % os.path.basename(path))
    if epoch is not None:
        adjust("PlatformIO: SOURCE_DATE_EPOCH=%d, the date and time already in %s, which the "
               "Arduino side compiles with its pre-build hook off" % (epoch, os.path.relpath(version_c, bsp_dir)))
    else:
        adjust("no BUILD_DATE/BUILD_TIME in the variant's version.c; nothing to stamp")

    if a_code or p_code or p_db_code:
        failed = [side for side, code in (("arduino-cli", a_code), ("PlatformIO", p_code or p_db_code)) if code]
        report["build_failed"] = {side: log_tail(a_log if side == "arduino-cli" else p_log) for side in failed}
        if len(failed) == 2:
            raise Refused("neither side built %s:\n%s" % (board, log_tail(a_log)))
        report["differences"].append({"aspect": "build", "detail": "%s failed" % failed[0]})
        report["verdict"] = "different"
        report["exit"] = EXIT_DIFFERENT
        return report

    # Compile commands.
    a_db_path = os.path.join(a_build, "compile_commands.json")
    p_db_path = os.path.join(project, "compile_commands.json")
    with open(a_db_path) as f:
        a_db = json.load(f)
    with open(p_db_path) as f:
        p_db = json.load(f)
    for raw in [e["arguments"] for e in a_db] + [shlex.split(e["command"]) for e in p_db]:
        name = os.path.basename(raw[0])
        real = compilers.get(name)
        resolved = os.path.realpath(raw[0]) if os.path.isabs(raw[0]) else real
        if name not in compilers or resolved != real:
            raise Refused("a compile command uses %s, not PlatformIO's %s" % (raw[0], real))
    # PlatformIO's database names the compiler by its full path for some
    # sources, and its log by name, so the cross-check compares names.
    def command(tokens):
        return (os.path.basename(tokens[0]),) + tuple(tokens[1:])
    a_listed = {command(e["arguments"]) for e in a_db}
    a_logged = {command(t) for t in compile_lines(a_log, COMPILERS)}
    p_listed = {command(shlex.split(e["command"])) for e in p_db}
    p_logged = {command(t) for t in compile_lines(p_log, COMPILERS)}
    for side, listed, logged in (("arduino-cli", a_listed, a_logged), ("PlatformIO", p_listed, p_logged)):
        if listed != logged:
            raise Refused("%s's compile database does not match its build log (%d commands only in "
                          "the database, %d only in the log)" % (side, len(listed - logged), len(logged - listed)))
    adjust("compile commands read from each side's compile_commands.json, which match the "
           "compile commands in its verbose build log")

    libraries_dir = os.path.join(setup.arduino_folders["user"], "libraries")
    a_paths = Paths(copy, a_build, sketch_dir, toolchain_dir, libraries_dir=libraries_dir)
    p_paths = Paths(bsp_dir, pio_build_env, sketch_dir, toolchain_dir, directory=project,
                    libraries_dir=libraries_dir)
    a_units, p_units = collections.OrderedDict(), collections.OrderedDict()
    a_objects, p_objects = {}, {}
    for entry in a_db:
        raw = entry["arguments"]
        here = a_paths.at(entry["directory"])
        output = raw[raw.index("-o") + 1] if "-o" in raw else None
        unit = parse_compile(raw, here.absolute(entry["file"]), output, here, removed=a_maps_tool)
        a_units[unit.key] = unit
        if output:
            a_objects[here.absolute(output)] = unit.key
    for entry in p_db:
        raw = shlex.split(entry["command"])
        here = p_paths.at(entry["directory"])
        unit = parse_compile(raw, here.absolute(entry["file"]), entry.get("output"), here,
                             removed=pio_maps, variant=variant)
        p_units[unit.key] = unit
        if entry.get("output"):
            p_objects[here.absolute(entry["output"])] = unit.key
    notes = collections.Counter()
    for unit in list(a_units.values()) + list(p_units.values()):
        notes.update(unit.notes)
    for note, count in sorted(notes.items()):
        adjust("compile commands: %s (%d)" % (note, count))
    adjust("compile commands: paths of the BSP, the build and sketch folders and the toolchain "
           "become {bsp}, {build}, {sketch}, {toolchain}; the source, -o, -c, -MMD and -MF are "
           "left out; -D and -U are compared as the macros they leave defined; flags are compared "
           "per option, in order, since GCC applies different options in any order")

    no_clash = header_checker(p_paths)
    arduino_object_of = {key: path for path, key in a_objects.items()}
    platformio_object_of = {key: path for path, key in p_objects.items()}
    shadowed = shadowed_sources(a_units, core)
    compile_summary = collections.OrderedDict()
    differing_units = collections.defaultdict(list)
    for key in list(a_units) + [k for k in p_units if k not in a_units]:
        a, p = a_units.get(key), p_units.get(key)
        kind = (a or p).kind
        summary = compile_summary.setdefault(kind, collections.Counter())
        summary["units"] += 1
        if p is None:
            if key in shadowed:
                summary["accepted"] += 1
                report["accepted"].append({"rule": "shadowed-core", "unit": key})
            else:
                summary["only arduino-cli"] += 1
                report["differences"].append({"aspect": "compiled by arduino-cli only", "detail": key})
            continue
        if a is None:
            summary["only PlatformIO"] += 1
            report["differences"].append({"aspect": "compiled by PlatformIO only", "detail": key})
            continue
        # PlatformIO's PLATFORMIO define is on every unit; a unit that differs
        # in nothing else counts as the same.
        remaining, accepted = [], False
        for diff in compare_units(a, p):
            rules = accepted_unit_difference(diff, key, no_clash)
            for rule in rules:
                report["accepted"].append({"rule": rule, "unit": key, "aspect": diff[0], "detail": diff[1]})
            accepted = accepted or any(rule != "platformio-define" for rule in rules)
            if not rules:
                remaining.append(diff)
        if unused_assembler_defines(kind, remaining, arduino_object_of.get(key),
                                    platformio_object_of.get(key)):
            for diff in remaining:
                report["accepted"].append({"rule": "assembler-define", "unit": key, "aspect": diff[0],
                                           "detail": diff[1]})
            remaining, accepted = [], True
        if remaining:
            summary["different"] += 1
            signature = json.dumps(remaining, default=list)
            differing_units[(kind, signature)].append(key)
        elif accepted:
            summary["accepted"] += 1
        else:
            summary["same"] += 1
    for (kind, signature), keys in differing_units.items():
        for aspect, detail, va, vb in json.loads(signature):
            report["differences"].append({"aspect": "compile: " + aspect, "detail": detail,
                                          "kind": kind, "units": keys,
                                          "arduino": va, "platformio": vb})
    report["compile"] = {kind: dict(c) for kind, c in compile_summary.items()}
    report["raw_compile"] = {
        "arduino": {u.key: u.raw for u in a_units.values()},
        "platformio": {u.key: u.raw for u in p_units.values()}}

    # The link.
    a_link_raw = link_line(a_log, COMPILERS, ".elf")
    p_link_raw = link_line(p_log, COMPILERS, ".elf")
    if not a_link_raw or not p_link_raw:
        raise Refused("cannot find the link command in %s" % (a_log if not a_link_raw else p_log))
    a_link = parse_link(a_link_raw, a_paths, a_objects, {"core.a"})
    p_link = parse_link(p_link_raw, p_paths, p_objects, {"libFrameworkRUI3.a"})
    link_diffs = []
    for diff in compare_links(a_link, p_link):
        rule = accepted_link_difference(diff)
        if rule:
            report["accepted"].append({"rule": rule, "unit": "link"})
        else:
            link_diffs.append(diff)
    report["link"] = {"arduino": a_link_raw, "platformio": p_link_raw}

    # The images.
    a_elf = os.path.join(a_build, sketch_name + ".ino.elf")
    p_elf = os.path.join(pio_build_env, "firmware.elf")
    image = compare_images(a_elf, p_elf)
    report["image"] = image
    report["outputs"] = {
        "arduino": output_hashes({"elf": a_elf, "bin": os.path.join(a_build, sketch_name + ".ino.bin"),
                                  "hex": os.path.join(a_build, sketch_name + ".ino.hex")}),
        "platformio": output_hashes({"elf": p_elf, "bin": os.path.join(pio_build_env, "firmware.bin"),
                                     "hex": os.path.join(pio_build_env, "firmware.hex")}),
    }
    # A link that differs only in order and driver moves code; whether it
    # links the same code is for layout_check to show.
    p_archives = collections.OrderedDict()
    for archive, members in archive_lines(p_log).items():
        p_archives[p_paths.absolute(archive)] = [p_paths.absolute(m) for m in members]
    library_archives = [a for a in p_archives if a != p_link.core_archive]
    archived = [p_objects.get(m, m) for a in library_archives for m in p_archives[a]]
    archive_libs = {p_paths.placeholder(a) for a in library_archives}
    layout_diffs = [d for d in link_diffs if layout_form(d, archived, archive_libs)]
    other_diffs = [d for d in link_diffs if d not in layout_diffs]
    layout = None
    if layout_diffs or not image["same"]:
        log("%s: checking that the links link the same code" % board)
        layout = layout_check(p_link_raw, project, compilers, toolchain_dir, a_objects, p_objects,
                              p_archives, os.path.join(out, "relink"), a_elf, p_elf, image,
                              os.path.join(a_build, sketch_name + ".ino.map"),
                              os.path.join(pio_build_env, "firmware.map"))
        report["layout"] = layout
    if layout and layout["equivalent"] and not other_diffs:
        for aspect, _, _, _ in layout_diffs:
            report["accepted"].append({"rule": "link-layout", "unit": "link: " + aspect})
        if not image["same"]:
            report["accepted"].append({"rule": "link-layout", "unit": "image"})
    else:
        for aspect, detail, va, vb in link_diffs:
            report["differences"].append({"aspect": aspect, "detail": detail, "arduino": va,
                                          "platformio": vb})
        if not image["same"]:
            report["differences"].append({"aspect": "image", "detail": "%d bytes differ in the "
                                          "allocated sections" % image["differing_bytes"]})

    return decide(report)


# ---------------------------------------------------------------------------
# Reports
# ---------------------------------------------------------------------------

def _short(value, limit=12):
    if isinstance(value, list):
        if len(value) > limit:
            return ", ".join(map(str, value[:limit])) + ", ... (%d in all)" % len(value)
        return ", ".join(map(str, value)) or "(none)"
    return "(none)" if value is None else str(value)


def list_delta(a, b, limit=8):
    """A short description of how list b differs from list a."""
    if not isinstance(a, list) or not isinstance(b, list):
        return None
    if sorted(a) == sorted(b):
        i = next(i for i, (x, y) in enumerate(zip(a, b)) if x != y)
        return ["same %d items in another order; from position %d, arduino-cli: %s; PlatformIO: %s"
                % (len(a), i + 1, _short(a[i:i + 3], 3), _short(b[i:i + 3], 3))]
    out = []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if op == "delete":
            out.append("arduino-cli only, at %d: %s" % (i1 + 1, _short(a[i1:i2], 4)))
        elif op == "insert":
            out.append("PlatformIO only, at %d: %s" % (j1 + 1, _short(b[j1:j2], 4)))
        elif op == "replace":
            out.append("at %d, arduino-cli: %s; PlatformIO: %s"
                       % (i1 + 1, _short(a[i1:i2], 4), _short(b[j1:j2], 4)))
    return out[:limit] + (["... %d more changes" % (len(out) - limit)] if len(out) > limit else [])


def render_report(report):
    lines = ["# Parity: %s (%s), %s" % (report["board"], report["upstream_board"], report["sketch"]), ""]
    lines.append("**Verdict: %s** (exit %d)." % (report["verdict"], report["exit"]))
    if report["options"]:
        lines.append("Options: %s." % ", ".join("%s=%s" % i for i in report["options"].items()))
    if report["pio_build_flags"]:
        lines.append("Extra PlatformIO build flags: %s." % " ".join(report["pio_build_flags"]))
    lines += ["", "## Versions", "", "| | |", "|---|---|"]
    lines += ["| %s | %s |" % (k, v) for k, v in report["versions"].items()]
    lines += ["", "## Folders", "", "| | |", "|---|---|"]
    lines += ["| %s | `%s` |" % (k, v) for k, v in report["folders"].items()]
    lines += ["", "## Adjustments", ""]
    lines += ["- %s" % a for a in report["adjustments"]]

    if "build_failed" in report:
        lines += ["", "## Build failed", ""]
        for side, tail in report["build_failed"].items():
            lines += ["%s:" % side, "```", tail.rstrip(), "```"]
    if "compile" in report:
        lines += ["", "## Compile", "", "| Sources | Units | Same | Different | Accepted | arduino-cli only | PlatformIO only |",
                  "|---|---|---|---|---|---|---|"]
        for kind, c in report["compile"].items():
            lines.append("| %s | %d | %d | %d | %d | %d | %d |" % (
                kind, c.get("units", 0), c.get("same", 0), c.get("different", 0), c.get("accepted", 0),
                c.get("only arduino-cli", 0), c.get("only PlatformIO", 0)))
        lines += ["", "Same: no difference apart from PlatformIO's PLATFORMIO define, which every unit "
                  "gets. Accepted: units whose other differences are all accepted ones (listed below), "
                  "and core sources only arduino-cli compiles because another source replaces them."]
    if "image" in report:
        image = report["image"]
        lines += ["", "## Image", "", "Allocated sections (they decide):", "",
                  "| Section | arduino-cli addr, size | PlatformIO addr, size | Differing bytes |",
                  "|---|---|---|---|"]
        for row in image["sections"]:
            def cell(v):
                return "-" if v is None else "0x%08x, %d" % (v["addr"], v["size"])
            lines.append("| `%s` | %s | %s | %d |" % (row["name"], cell(row["arduino"]),
                                                      cell(row["platformio"]), row["differing_bytes"]))
        sym = image["symbols"]
        lines.append("")
        if sym["available"]:
            lines.append("Symbols (diagnostics): %d compared; %d only arduino-cli, %d only PlatformIO, "
                         "%d resized, %d with other bytes, %d at another address." % (
                             sym["compared"], sym["only_arduino_count"], sym["only_platformio_count"],
                             sym["resized_count"], sym["changed_count"], sym["moved_count"]))
            for label, key in (("Only arduino-cli", "only_arduino"), ("Only PlatformIO", "only_platformio")):
                if sym[key]:
                    lines.append("- %s: %s" % (label, ", ".join("`%s`" % n for n in sym[key])))
            if sym["resized"]:
                lines.append("- Resized: %s" % ", ".join("`%s` %s → %s" % tuple(r) for r in sym["resized"]))
            if sym["changed"]:
                lines.append("- Other bytes: %s" % ", ".join("`%s` (%d)" % c for c in sym["changed"]))
        else:
            lines.append("Symbols: unavailable (an image without .symtab).")
        lines += ["", "Outputs (SHA-256):", ""]
        for side, hashes in report["outputs"].items():
            lines.append("- %s: %s" % (side, ", ".join("%s `%s`" % (k, (v or "-")[:16]) for k, v in hashes.items())))

    if report.get("layout"):
        layout = report["layout"]

        def answer(value):
            return "not checked" if value is None else ("yes" if value else "**no**")
        lines += ["", "## Layout", "", "The links differ in order or driver. Do they link the same code?", ""]
        lines.append("- arduino-cli's objects, linked with PlatformIO's command, give PlatformIO's image "
                     "byte for byte: %s" % answer(layout.get("relinked_same")))
        lines.append("- Both images define the same functions and data, with the same sizes: %s"
                     % answer(layout.get("symbols_same")))
        ctors = layout.get("constructors") or {}
        lines.append("- Both call the same constructors, in the same order: %s%s" % (
            answer(layout.get("constructors_same")),
            " (%s)" % ", ".join("`%s`" % c for c in ctors["arduino"]) if ctors.get("arduino") else ""))
        lines.append("- Both pull the same library members, or members with the same code: %s"
                     % answer(layout.get("members_same") if "members_same" in layout else None))
        for a, b in layout.get("members_swapped", []):
            lines.append("  - `%s` (arduino-cli) and `%s` (PlatformIO) have the same code" % (a, b))
        if layout.get("members_unpaired"):
            lines.append("  - pulled by one side only: %s" % _short(layout["members_unpaired"], 8))
        if layout.get("reason"):
            lines += ["", "Not shown to be the same code: %s." % layout["reason"]]

    lines += ["", "## Accepted differences", ""]
    if report["accepted"]:
        by_rule = collections.OrderedDict()
        for item in report["accepted"]:
            by_rule.setdefault(item["rule"], []).append(item["unit"])
        for rule, units in by_rule.items():
            lines.append("- **%s** (%d units): %s Units: %s" % (rule, len(units), ACCEPTED[rule], _short(units, 6)))
    else:
        lines.append("None.")
    lines += ["", "## Differences", ""]
    if report["differences"]:
        for d in report["differences"]:
            head = "- **%s**%s" % (d["aspect"], (" `%s`" % d["detail"]) if d.get("detail") else "")
            if "units" in d:
                head += " (%s, %d units: %s)" % (d["kind"], len(d["units"]), _short(d["units"], 4))
            lines.append(head)
            if "arduino" in d:
                delta = list_delta(d["arduino"], d["platformio"]) \
                    if d["arduino"] and d["platformio"] and isinstance(d["arduino"], list) \
                    and len(d["arduino"]) + len(d["platformio"]) > 6 else None
                if delta:
                    lines.extend("  - %s" % line for line in delta)
                else:
                    lines.append("  - arduino-cli: %s" % _short(d["arduino"]))
                    lines.append("  - PlatformIO: %s" % _short(d["platformio"]))
    else:
        lines.append("None.")

    if "raw_compile" in report:
        lines += ["", "## Raw commands", "",
                  "Every compile and link command of both sides is in commands.json.gz, next to the "
                  "build logs: %s, %s. One of each kind, and the links:" % (
                      report["logs"]["arduino"], report["logs"]["platformio"]), ""]
        shown = set()
        for side in ("arduino", "platformio"):
            for key, raw in report["raw_compile"][side].items():
                kind = key.rsplit(".", 1)[-1]
                if (side, kind) in shown:
                    continue
                shown.add((side, kind))
                lines += ["%s, `%s`:" % (side, key), "```", " ".join(shlex.quote(t) for t in raw), "```"]
        for side, raw in report["link"].items():
            lines += ["%s, link:" % side, "```", " ".join(shlex.quote(t) for t in raw), "```"]
    return "\n".join(lines) + "\n"


def write_report(report, folder):
    """report.md, report.json, and commands.json.gz with every raw compile and
    link command of both sides (tens of megabytes as plain JSON)."""
    text = render_report(report)
    with open(os.path.join(folder, "report.md"), "w") as f:
        f.write(text)
    raw = {"compile": report.get("raw_compile"), "link": report.get("link")}
    with gzip.open(os.path.join(folder, "commands.json.gz"), "wt") as f:
        json.dump(raw, f)
    summary = {k: v for k, v in report.items() if k not in ("raw_compile", "link")}
    summary["raw_commands"] = "commands.json.gz"
    with open(os.path.join(folder, "report.json"), "w") as f:
        json.dump(summary, f, indent=1, default=list)
    return text


# ---------------------------------------------------------------------------

def parse_options(values):
    options = collections.OrderedDict()
    for value in values:
        menu, sep, option = value.partition("=")
        if not sep or not menu or not option:
            raise Refused("--option takes MENU=VALUE, got %r" % value)
        options[menu] = option
    return options


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Build a sketch with arduino-cli and with PlatformIO, and compare.")
    parser.add_argument("--board", action="append", required=True, help="PlatformIO board id (repeatable)")
    parser.add_argument("--sketch", default=os.path.join(PLATFORM_DIR, "examples", "system-info"),
                        help="a PlatformIO project or an Arduino sketch folder (default: examples/system-info)")
    parser.add_argument("--option", action="append", default=[], metavar="MENU=VALUE",
                        help="a board option (an Arduino IDE menu), by option id or label")
    parser.add_argument("--library", action="append", default=[], metavar="DIR",
                        help="an Arduino library the sketch uses (repeatable); both sides get a copy")
    parser.add_argument("--out", help="output folder (default: a new temporary folder)")
    parser.add_argument("--cache", help="arduino-cli and its tools (default: <out>/cache); reuse it "
                        "between runs to download them once")
    parser.add_argument("--keep", action="store_true", help="keep the temporary output folder")
    parser.add_argument("--pio-build-flag", action="append", default=[], metavar="FLAG",
                        help="add a build flag on the PlatformIO side only, to check that a "
                        "difference is found; write it as --pio-build-flag=-DFLAG")
    args = parser.parse_args(argv)

    temporary = not args.out
    out = os.path.abspath(args.out) if args.out else tempfile.mkdtemp(prefix="parity-")
    if args.out:
        if os.path.exists(out) and os.listdir(out):
            parser.error("%s is not empty" % out)
        os.makedirs(out, exist_ok=True)
    # Real paths, so the paths arduino-cli and GCC print are the ones the
    # comparison maps (on macOS the temporary folder is behind a symlink).
    out = os.path.realpath(out)
    cache = os.path.realpath(args.cache) if args.cache else os.path.join(out, "cache")
    exit_code = EXIT_SAME
    try:
        options = parse_options(args.option)
        setup = Setup(out, cache)
        sketch_dir, sketch_name, notes = stage_sketch(args.sketch, os.path.join(out, "sketch"))
        for note in notes:
            log(note)
        libraries = stage_libraries(args.library, os.path.join(setup.arduino_folders["user"], "libraries"))
        for board in args.board:
            report = run_board(setup, board, (sketch_dir, sketch_name), options, args.pio_build_flag,
                               libraries)
            for note in notes:
                report["adjustments"].insert(0, "sketch: " + note)
            text = write_report(report, os.path.join(out, board))
            print(text)
            exit_code = max(exit_code, report["exit"])
    except Refused as e:
        log("refused: %s" % e)
        exit_code = EXIT_REFUSED
    if temporary and not args.keep:
        shutil.rmtree(out, ignore_errors=True)
    else:
        log("reports and builds in %s" % out)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
