#!/usr/bin/env python3
"""
Run the unit tests like `python -m unittest discover -s tests -v`, then write
the passed, failed and skipped counts, with the skips grouped by reason, to
the GitHub job summary ($GITHUB_STEP_SUMMARY), or to stdout without one.

Some tests skip where a host lacks what they need (a POSIX pty for the
simulated serial boards, a host C compiler); the summary makes those visible
rather than letting them pass silently.

  python .github/scripts/run_tests.py [--title TEXT]

Exits 1 if any test failed or errored.
"""

import argparse
import collections
import os
import sys
import unittest


def summary(result, title):
    skipped = collections.Counter(reason for _, reason in result.skipped)
    failed = len(result.failures) + len(result.errors) + len(result.unexpectedSuccesses)
    passed = result.testsRun - failed - len(result.skipped) - len(result.expectedFailures)
    lines = [
        "### %s" % title,
        "",
        "**%s:** %d tests, %d passed, %d failed, %d skipped." % (
            "OK" if result.wasSuccessful() else "FAILED", result.testsRun, passed, failed,
            len(result.skipped)),
    ]
    if skipped:
        lines += ["", "| Skip reason | Tests |", "|---|---|"]
        lines += ["| %s | %d |" % (reason.replace("|", "\\|"), count)
                  for reason, count in sorted(skipped.items(), key=lambda kv: (-kv[1], kv[0]))]
    if failed:
        lines += ["", "Failed:", ""]
        lines += ["- `%s`" % test.id() for test, _ in result.failures + result.errors]
        lines += ["- `%s` (unexpected success)" % test.id() for test in result.unexpectedSuccesses]
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--start", default="tests", help="folder to discover tests in (default: tests)")
    parser.add_argument("--title", default="Unit tests", help="heading of the summary")
    args = parser.parse_args(argv)

    suite = unittest.TestLoader().discover(args.start)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    text = summary(result, args.title)
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(text)
    else:
        sys.stdout.write("\n" + text)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
