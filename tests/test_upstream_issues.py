"""
Tests for .github/scripts/upstream_issues.py, which opens one issue per new
upstream BSP tag for the weekly upstream check.

    python -m unittest discover -s tests
"""

import importlib.util
import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location(
    "upstream_issues", os.path.join(ROOT, ".github", "scripts", "upstream_issues.py"))
upstream_issues = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(upstream_issues)

STM, NRF, APOLLO = "RAKWireless/RAK-STM32-RUI", "RAKWireless/RAK-nRF52-RUI", "RAKWireless/RAK-APOLLO3-RUI"
NEWER = {
    "pinned": "v4.3.0_394",
    "repositories": [APOLLO, STM, NRF],
    "newer": [
        {"tag": "v4.3.0_400", "repositories": [APOLLO, STM, NRF]},
        {"tag": "v4.3.1_410", "repositories": [STM]},
    ],
}


class Result(object):
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr


class Recorder(object):
    def __init__(self):
        self.calls = []

    def __call__(self, cmd, **kwargs):
        self.calls.append(cmd)
        return Result(stdout="https://github.com/o/r/issues/%d\n" % len(self.calls))


class UpstreamIssuesTest(unittest.TestCase):
    def test_title_is_exact_per_tag(self):
        self.assertEqual(upstream_issues.issue_title("v4.3.0_400"), "RUI3 BSP `v4.3.0_400` is available upstream")
        # A tag that is a prefix of another gets a different title.
        self.assertNotEqual(upstream_issues.issue_title("v4.3.0_40"), upstream_issues.issue_title("v4.3.0_400"))

    def test_opens_one_issue_per_new_tag(self):
        runner = Recorder()
        report = upstream_issues.run(NEWER, [], "o/r", dry_run=False, runner=runner)
        self.assertEqual(len(runner.calls), 2)
        cmd = runner.calls[0]
        self.assertEqual(cmd[:4], ["gh", "issue", "create", "--repo"])
        self.assertEqual(cmd[cmd.index("--title") + 1], "RUI3 BSP `v4.3.0_400` is available upstream")
        self.assertIn("| `v4.3.0_400` | RAK-APOLLO3-RUI, RAK-STM32-RUI, RAK-nRF52-RUI | opened "
                      "https://github.com/o/r/issues/1 |", report)

    def test_existing_title_open_or_closed_is_not_reopened(self):
        runner = Recorder()
        existing = ["RUI3 BSP `v4.3.0_400` is available upstream", "RUI3 BSP `v4.3.0_40` is available upstream"]
        report = upstream_issues.run(NEWER, existing, "o/r", dry_run=False, runner=runner)
        self.assertEqual(len(runner.calls), 1)
        self.assertIn("RUI3 BSP `v4.3.1_410` is available upstream", runner.calls[0])
        self.assertIn("| `v4.3.0_400` | RAK-APOLLO3-RUI, RAK-STM32-RUI, RAK-nRF52-RUI | already exists |", report)

    def test_second_run_opens_none(self):
        first = Recorder()
        upstream_issues.run(NEWER, [], "o/r", dry_run=False, runner=first)
        titles = [cmd[cmd.index("--title") + 1] for cmd in first.calls]
        second = Recorder()
        upstream_issues.run(NEWER, titles, "o/r", dry_run=False, runner=second)
        self.assertEqual(second.calls, [])

    def test_dry_run_opens_nothing(self):
        runner = Recorder()
        report = upstream_issues.run(NEWER, [], "o/r", dry_run=True, runner=runner)
        self.assertEqual(runner.calls, [])
        self.assertEqual(report.count("would open (dry run)"), 2)

    def test_nothing_new(self):
        report = upstream_issues.run({"pinned": "v4.3.0_400", "repositories": [STM], "newer": []},
                                     [], "o/r", dry_run=False, runner=Recorder())
        self.assertIn("No upstream tag is newer than `v4.3.0_400`.", report)

    def test_body(self):
        body = upstream_issues.issue_body("v4.3.1_410", [STM], [APOLLO, STM, NRF], "v4.3.0_400", "o/r")
        self.assertIn("- [RAK-STM32-RUI](https://github.com/RAKWireless/RAK-STM32-RUI/tree/v4.3.1_410)", body)
        self.assertIn("Not yet in `RAK-APOLLO3-RUI`, `RAK-nRF52-RUI`.", body)
        self.assertIn("The platform pins `v4.3.0_400`.", body)
        self.assertIn("`bsp-v4.3.1_410`", body)
        full = upstream_issues.issue_body("v4.3.1_410", [APOLLO, STM, NRF], [APOLLO, STM, NRF], "v4.3.0_400", "o/r")
        self.assertNotIn("Not yet in", full)

    def test_gh_failure_stops(self):
        with self.assertRaises(SystemExit):
            upstream_issues.run(NEWER, [], "o/r", dry_run=False,
                                runner=lambda cmd, **kw: Result(1, stderr="HTTP 403"))


if __name__ == "__main__":
    unittest.main()
