"""
Tests for .github/scripts/release_check.py, the checks a platform tag passes
before the release workflow creates its draft.

    python -m unittest discover -s tests
"""

import contextlib
import importlib.util
import io
import json
import os
import shutil
import tempfile
import unittest
import urllib.error
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location(
    "release_check", os.path.join(ROOT, ".github", "scripts", "release_check.py"))
release_check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(release_check)

ASSET = "https://github.com/o/r/releases/download/bsp-v4.3.0_400/framework-rui3-%s-v4.3.0_400.tar.gz"
PLATFORM = {
    "version": "4.3.1",
    "packages": {
        "framework-rui3-stm32wle": {"version": ASSET % "stm32wle"},
        "framework-rui3-nrf52": {"version": ASSET % "nrf52"},
        "framework-rui3-apollo3": {"version": ASSET % "apollo3"},
        "toolchain-gccarmnoneeabi": {"version": "~1.90201.0"},
    },
}

CHANGELOG = """# Changelog

Intro text.

## [Unreleased]

Nothing yet.

## [4.3.1] - 2026-12-01

### Fixed

- Something.

## [4.3.0] - 2026-11-25

First release.

### Added

- Boards.

[Unreleased]: https://github.com/o/r/compare/v4.3.1...HEAD
[4.3.1]: https://github.com/o/r/releases/tag/v4.3.1
[4.3.0]: https://github.com/o/r/releases/tag/v4.3.0
"""


class Result(object):
    def __init__(self, returncode, stderr=""):
        self.returncode = returncode
        self.stderr = stderr


class FakeResponse(object):
    def __init__(self, status):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def getcode(self):
        return self.status


def opener_for(statuses, requests=None):
    """An opener answering each URL with statuses[url] (default 206)."""
    def opener(request):
        if requests is not None:
            requests.append(request)
        status = statuses.get(request.full_url, 206)
        if status >= 400:
            raise urllib.error.HTTPError(request.full_url, status, "nope", {}, None)
        return FakeResponse(status)
    return opener


class VersionTest(unittest.TestCase):
    def test_match(self):
        self.assertIsNone(release_check.check_version("v4.3.1", PLATFORM))

    def test_mismatch(self):
        error = release_check.check_version("v9.9.9", PLATFORM)
        self.assertIn("does not match platform.json version '4.3.1'", error)

    def test_not_a_version_tag(self):
        for tag in ("4.3.1", "v4.3", "v4.3.1-rc1", "bsp-v4.3.0_400", ""):
            self.assertIn("not a platform version tag", release_check.check_version(tag, PLATFORM))


class AncestryTest(unittest.TestCase):
    def test_on_master(self):
        calls = []

        def runner(cmd, **kwargs):
            calls.append(cmd)
            return Result(0)

        self.assertIsNone(release_check.check_on_master("v4.3.1", runner=runner))
        self.assertEqual(calls, [["git", "merge-base", "--is-ancestor", "v4.3.1^{commit}", "origin/master"]])

    def test_not_on_master(self):
        error = release_check.check_on_master("v4.3.1", runner=lambda cmd, **kw: Result(1))
        self.assertIn("not on origin/master", error)

    def test_git_error(self):
        error = release_check.check_on_master(
            "v4.3.1", runner=lambda cmd, **kw: Result(128, "fatal: Not a valid object name\n"))
        self.assertIn("could not check", error)
        self.assertIn("Not a valid object name", error)


class ChangelogTest(unittest.TestCase):
    def test_first_section(self):
        self.assertEqual(release_check.changelog_section(CHANGELOG, "Unreleased"), "Nothing yet.\n")

    def test_middle_section(self):
        self.assertEqual(release_check.changelog_section(CHANGELOG, "4.3.1"), "### Fixed\n\n- Something.\n")

    def test_last_section_stops_before_link_definitions(self):
        self.assertEqual(release_check.changelog_section(CHANGELOG, "4.3.0"),
                         "First release.\n\n### Added\n\n- Boards.\n")

    def test_missing_section(self):
        self.assertIsNone(release_check.changelog_section(CHANGELOG, "4.3.2"))
        self.assertIsNone(release_check.changelog_section(CHANGELOG, "4.3"))

    def test_crlf(self):
        self.assertEqual(release_check.changelog_section(CHANGELOG.replace("\n", "\r\n"), "4.3.1"),
                         "### Fixed\n\n- Something.\n")

    def test_repository_changelog_has_the_current_version(self):
        with open(os.path.join(ROOT, "platform.json")) as f:
            version = json.load(f)["version"]
        with open(os.path.join(ROOT, "CHANGELOG.md"), encoding="utf-8") as f:
            self.assertTrue(release_check.changelog_section(f.read(), version))


class AssetsTest(unittest.TestCase):
    def test_all_public(self):
        requests = []
        self.assertEqual(release_check.check_assets_public(PLATFORM, opener_for({}, requests)), [])
        self.assertEqual(sorted(r.full_url for r in requests), sorted(ASSET % f for f in ("stm32wle", "nrf52", "apollo3")))
        for request in requests:
            self.assertEqual(request.get_header("Range"), "bytes=0-0")
            self.assertIsNone(request.get_header("Authorization"))

    def test_full_download_is_fine_too(self):
        self.assertEqual(release_check.check_assets_public(PLATFORM, opener_for({ASSET % "nrf52": 200})), [])

    def test_draft_gives_404(self):
        errors = release_check.check_assets_public(PLATFORM, opener_for({ASSET % "apollo3": 404}))
        self.assertEqual(len(errors), 1)
        self.assertIn("framework-rui3-apollo3: HTTP 404", errors[0])
        self.assertIn("publish bsp-v4.3.0_400 first", errors[0])

    def test_not_a_url(self):
        platform = json.loads(json.dumps(PLATFORM))
        platform["packages"]["framework-rui3-nrf52"]["version"] = "file:///tmp/x.tar.gz"
        errors = release_check.check_assets_public(platform, opener_for({}))
        self.assertEqual(errors, ["framework-rui3-nrf52: 'file:///tmp/x.tar.gz' is not a download URL"])


class RunChecksTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="release-check-")
        with open(os.path.join(self.dir, "platform.json"), "w") as f:
            json.dump(PLATFORM, f)
        with open(os.path.join(self.dir, "CHANGELOG.md"), "w") as f:
            f.write(CHANGELOG)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_pass(self):
        errors, notes = release_check.run_checks("v4.3.1", self.dir, runner=lambda c, **k: Result(0),
                                                 opener=opener_for({}))
        self.assertEqual(errors, [])
        self.assertEqual(notes, "### Fixed\n\n- Something.\n")

    def test_root_option_reads_the_tagged_checkout(self):
        # release.yml runs this script from its own commit and points --root at
        # the tag's checkout, so a tag made before the script can be checked.
        seen = {}

        def run_checks(tag, root=None, branch=None, **kwargs):
            seen.update(tag=tag, root=root, branch=branch)
            return [], "notes"

        with mock.patch.object(release_check, "run_checks", run_checks), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(release_check.main(["check", "--tag", "v4.3.0", "--root", self.dir]), 0)
        self.assertEqual(seen, {"tag": "v4.3.0", "root": self.dir, "branch": "origin/master"})

    def test_every_failure_is_reported(self):
        errors, notes = release_check.run_checks("v9.9.9", self.dir, runner=lambda c, **k: Result(1),
                                                 opener=opener_for({ASSET % "nrf52": 404}))
        self.assertIsNone(notes)
        self.assertEqual(len(errors), 4, errors)
        self.assertIn("does not match", errors[0])
        self.assertIn("not on origin/master", errors[1])
        self.assertIn("no \"## [9.9.9]\" section", errors[2])
        self.assertIn("HTTP 404", errors[3])


class ReleaseListTest(unittest.TestCase):
    RELEASES = [
        {"tagName": "bsp-v4.3.0_394", "isDraft": True, "isPrerelease": False, "publishedAt": None},
        {"tagName": "v4.3.1", "isDraft": False, "isPrerelease": False, "publishedAt": "2026-12-01T10:00:00Z"},
        {"tagName": "v4.3.0", "isDraft": False, "isPrerelease": True, "publishedAt": "2026-11-25T18:00:00Z"},
        {"tagName": "bsp-v4.3.0_400", "isDraft": False, "isPrerelease": False, "publishedAt": "2026-11-25T18:01:00Z"},
        {"tagName": "v4.3.2", "isDraft": True, "isPrerelease": True, "publishedAt": None},
    ]

    def test_release_exists(self):
        self.assertTrue(release_check.release_exists(self.RELEASES, "bsp-v4.3.0_394"))
        self.assertTrue(release_check.release_exists(self.RELEASES, "bsp-v4.3.0_394", draft=True))
        self.assertFalse(release_check.release_exists(self.RELEASES, "bsp-v4.3.0_400", draft=True))
        self.assertFalse(release_check.release_exists(self.RELEASES, "bsp-v4.3.0_39"))
        self.assertFalse(release_check.release_exists([], "v4.3.1"))

    def test_latest_published_decides_prerelease(self):
        self.assertFalse(release_check.latest_is_prerelease(self.RELEASES))
        self.assertTrue(release_check.latest_is_prerelease(self.RELEASES[2:]))
        self.assertFalse(release_check.latest_is_prerelease([]))

    def test_commands(self):
        for argv, stdin, code, out in (
                (["has-release", "bsp-v4.3.0_394"], self.RELEASES, 0, "found"),
                (["has-release", "bsp-v4.3.0_400", "--draft"], self.RELEASES, 1, "not found"),
                (["prerelease"], self.RELEASES[2:], 0, "true")):
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout), \
                    mock.patch("sys.stdin", io.StringIO(json.dumps(stdin))):
                self.assertEqual(release_check.main(argv), code)
            self.assertIn(out, stdout.getvalue())


if __name__ == "__main__":
    unittest.main()
