#!/usr/bin/env python3
"""
Checks and helpers for the release workflows.

  check         the checks a platform tag must pass before its draft release
  has-release   whether a release with a given tag exists, drafts included
  prerelease    whether the latest published platform release is a pre-release

  python .github/scripts/release_check.py check --tag v4.3.1 --notes notes.md
  gh release list --limit 1000 --json tagName,isDraft | \\
      python .github/scripts/release_check.py has-release bsp-v4.3.0_410
  gh release list --limit 1000 --json tagName,isDraft,isPrerelease,publishedAt | \\
      python .github/scripts/release_check.py prerelease

`check` runs every check and reports every failure, not just the first:
  - platform.json's version is the tag without its "v";
  - the tagged commit is on master (git merge-base --is-ancestor);
  - CHANGELOG.md has a "## [X.Y.Z]" section, written to --notes;
  - every framework package URL in platform.json downloads anonymously, as
    it will for users (a draft or private release gives 404).

Standard library only.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PLATFORM_TAG_RE = re.compile(r"^v(\d+\.\d+\.\d+)$")
HEADING_RE = re.compile(r"^## \[(?P<version>[^\]]+)\]")
LINK_REF_RE = re.compile(r"^\[[^\]]+\]:\s+\S+")
RELEASE_URL_RE = re.compile(r"/releases/download/([^/]+)/[^/]+$")


def tag_version(tag):
    """X.Y.Z for a platform tag vX.Y.Z, or None."""
    m = PLATFORM_TAG_RE.match(tag or "")
    return m.group(1) if m else None


def check_version(tag, platform):
    """An error message, or None when platform.json's version matches the tag."""
    version = tag_version(tag)
    if version is None:
        return "tag %r is not a platform version tag (vX.Y.Z)" % tag
    if platform.get("version") != version:
        return ("tag %s does not match platform.json version %r; set \"version\": \"%s\" "
                "in platform.json or tag v%s" % (tag, platform.get("version"), version,
                                                 platform.get("version")))
    return None


def check_on_master(tag, branch="origin/master", runner=subprocess.run):
    """An error message, or None when the tagged commit is on branch."""
    result = runner(["git", "merge-base", "--is-ancestor", "%s^{commit}" % tag, branch],
                    capture_output=True, text=True)
    if result.returncode == 0:
        return None
    if result.returncode == 1:
        return "the commit tagged %s is not on %s; releases are tagged on master" % (tag, branch)
    return "could not check whether %s is on %s: %s" % (tag, branch, (result.stderr or "").strip())


def changelog_section(text, version):
    """The body of CHANGELOG.md's "## [version]" section, or None."""
    lines = text.replace("\r\n", "\n").split("\n")
    start = None
    for i, line in enumerate(lines):
        m = HEADING_RE.match(line)
        if m and start is None and m.group("version") == version:
            start = i + 1
        elif m and start is not None:
            return _trim(lines[start:i])
    if start is None:
        return None
    # The last section runs into the link definitions at the end of the file.
    body = lines[start:]
    while body and (not body[-1].strip() or LINK_REF_RE.match(body[-1])):
        body.pop()
    return _trim(body)


def _trim(lines):
    while lines and not lines[0].strip():
        lines = lines[1:]
    while lines and not lines[-1].strip():
        lines = lines[:-1]
    return "\n".join(lines) + "\n" if lines else ""


def framework_urls(platform):
    return [(name, options.get("version", ""))
            for name, options in sorted(platform.get("packages", {}).items())
            if name.startswith("framework-rui3-")]


def check_assets_public(platform, opener=None):
    """Error messages for framework package URLs that do not download anonymously."""
    opener = opener or urllib.request.urlopen
    errors = []
    for name, url in framework_urls(platform):
        if not url.startswith("https://"):
            errors.append("%s: %r is not a download URL" % (name, url))
            continue
        # One byte is enough to prove the asset is public; no credentials are
        # sent, as for a user's PlatformIO.
        request = urllib.request.Request(url, headers={"Range": "bytes=0-0",
                                                       "User-Agent": "rui3-release-check"})
        try:
            with opener(request) as resp:
                status = getattr(resp, "status", None) or resp.getcode()
                if status not in (200, 206):
                    errors.append("%s: HTTP %s for %s" % (name, status, url))
        except urllib.error.HTTPError as e:
            e.close()
            hint = ""
            if e.code == 404:
                m = RELEASE_URL_RE.search(url)
                hint = "; publish %s first" % (m.group(1) if m else "the BSP release")
            errors.append("%s: HTTP %d for %s%s" % (name, e.code, url, hint))
        except (urllib.error.URLError, OSError) as e:
            errors.append("%s: %s for %s" % (name, getattr(e, "reason", e), url))
    return errors


def run_checks(tag, root=ROOT, branch="origin/master", runner=subprocess.run, opener=None):
    """(errors, notes): every failed check, and the CHANGELOG section (or None)."""
    errors = []
    with open(os.path.join(root, "platform.json")) as f:
        platform = json.load(f)
    error = check_version(tag, platform)
    if error:
        errors.append(error)
    if tag_version(tag):
        error = check_on_master(tag, branch, runner)
        if error:
            errors.append(error)
    notes = None
    version = tag_version(tag)
    if version:
        with open(os.path.join(root, "CHANGELOG.md"), encoding="utf-8") as f:
            notes = changelog_section(f.read(), version)
        if notes is None:
            errors.append("CHANGELOG.md has no \"## [%s]\" section; move the Unreleased entries "
                          "under it" % version)
        elif not notes.strip():
            errors.append("CHANGELOG.md's \"## [%s]\" section is empty" % version)
    errors.extend(check_assets_public(platform, opener))
    return errors, notes


def release_exists(releases, name, draft=None):
    """Whether releases (gh release list --json tagName,isDraft) hold one tagged name.

    draft=True or False also requires that state.
    """
    for release in releases:
        if release.get("tagName") == name and (draft is None or bool(release.get("isDraft")) == draft):
            return True
    return False


def latest_is_prerelease(releases):
    """Whether the most recently published vX.Y.Z release is a pre-release."""
    published = [r for r in releases
                 if not r.get("isDraft") and tag_version(r.get("tagName")) and r.get("publishedAt")]
    if not published:
        return False
    return bool(max(published, key=lambda r: r["publishedAt"]).get("isPrerelease"))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("check", help="check a platform tag before its draft release")
    p.add_argument("--tag", required=True, help="platform tag, e.g. v4.3.1")
    p.add_argument("--notes", help="write the CHANGELOG section for the tag here")
    p.add_argument("--branch", default="origin/master", help="branch the tag must be on")
    p.add_argument("--root", default=ROOT,
                   help="checkout of the tagged commit, whose platform.json and CHANGELOG.md are "
                        "checked (default: the repository holding this script)")
    p = sub.add_parser("has-release", help="exit 0 if the release list on stdin has this tag")
    p.add_argument("name", help="release tag, e.g. bsp-v4.3.0_410")
    p.add_argument("--draft", action="store_true", help="and the release is a draft")
    sub.add_parser("prerelease", help="print true if the latest published vX.Y.Z is a pre-release")
    args = parser.parse_args(argv)

    if args.command == "check":
        errors, notes = run_checks(args.tag, root=args.root, branch=args.branch)
        if notes is not None and args.notes:
            with open(args.notes, "w", encoding="utf-8", newline="\n") as f:
                f.write(notes)
        for error in errors:
            print("error: %s" % error, file=sys.stderr)
        if errors:
            print("%d check(s) failed for %s" % (len(errors), args.tag), file=sys.stderr)
            return 1
        print("%s: version, master, CHANGELOG and BSP downloads are all fine" % args.tag)
        return 0
    releases = json.load(sys.stdin)
    if args.command == "has-release":
        found = release_exists(releases, args.name, True if args.draft else None)
        print("%s: %s" % (args.name, "found" if found else "not found"))
        return 0 if found else 1
    print("true" if latest_is_prerelease(releases) else "false")
    return 0


if __name__ == "__main__":
    sys.exit(main())
