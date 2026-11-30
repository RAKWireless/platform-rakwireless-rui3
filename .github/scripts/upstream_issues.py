#!/usr/bin/env python3
"""
Open one issue for each upstream BSP tag newer than the pinned one.

Reads the JSON that `tools/bsp.py upstream --json` prints, and the titles of
every issue of the repository (`gh issue list --state all --json title`). A
tag gets an issue unless one with exactly the same title exists, open or
closed, so closing an issue never makes it come back.

  python .github/scripts/upstream_issues.py --newer newer.json --issues issues.json \\
      --repo OWNER/NAME [--dry-run]

Issues are created with `gh issue create` (GH_TOKEN in the environment). The
report goes to $GITHUB_STEP_SUMMARY when it is set, and to stdout.

Standard library only.
"""

import argparse
import json
import os
import subprocess
import sys


def issue_title(tag):
    return "RUI3 BSP `%s` is available upstream" % tag


def issue_body(tag, repositories, all_repositories, pinned, repo):
    lines = ["RAKwireless has tagged `%s` in:" % tag, ""]
    lines += ["- [%s](https://github.com/%s/tree/%s)" % (r.split("/", 1)[-1], r, tag) for r in repositories]
    missing = [r for r in all_repositories if r not in repositories]
    if missing:
        lines += ["", "Not yet in %s. A BSP release needs the tag in all three repositories."
                  % ", ".join("`%s`" % r.split("/", 1)[-1] for r in missing)]
    lines += [
        "",
        "The platform pins `%s`. To move to `%s`:" % (pinned, tag),
        "",
        "1. Start the **BSP release** workflow with tag `%s`, then review and publish the draft "
        "`bsp-%s`." % (tag, tag),
        "2. Open a pull request with `python tools/bsp.py pin --tag %s`, and the board files "
        "regenerated with `python tools/bsp.py fetch --pinned` and "
        "`python tools/boards.py --pinned`." % tag,
        "3. Release the platform as AGENTS.md describes (\"Releasing\").",
        "",
        "Opened by the weekly upstream check (`.github/workflows/upstream.yml`) in %s." % repo,
    ]
    return "\n".join(lines) + "\n"


def plan(newer, existing_titles):
    """[(tag, repositories, title, already open or closed)] for each newer tag."""
    titles = set(existing_titles)
    return [(entry["tag"], entry["repositories"], issue_title(entry["tag"]),
             issue_title(entry["tag"]) in titles)
            for entry in newer.get("newer", [])]


def run(newer, existing_titles, repo, dry_run, runner=subprocess.run):
    """Create the missing issues; returns the Markdown report."""
    pinned = newer.get("pinned", "?")
    lines = ["## Upstream BSP tags", "",
             "Pinned: `%s`. Repositories: %s." % (pinned, ", ".join(newer.get("repositories", []))), ""]
    entries = plan(newer, existing_titles)
    if not entries:
        lines.append("No upstream tag is newer than `%s`." % pinned)
        return "\n".join(lines) + "\n"
    lines += ["| Tag | Repositories | Issue |", "|---|---|---|"]
    for tag, repositories, title, exists in entries:
        if exists:
            outcome = "already exists"
        elif dry_run:
            outcome = "would open (dry run)"
        else:
            body = issue_body(tag, repositories, newer.get("repositories", []), pinned, repo)
            result = runner(["gh", "issue", "create", "--repo", repo, "--title", title, "--body", body],
                            capture_output=True, text=True)
            if result.returncode != 0:
                raise SystemExit("error: gh issue create failed for %s: %s" % (tag, result.stderr.strip()))
            outcome = "opened %s" % result.stdout.strip()
        lines.append("| `%s` | %s | %s |" % (
            tag, ", ".join(r.split("/", 1)[-1] for r in repositories), outcome))
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--newer", required=True, help="output of tools/bsp.py upstream --json")
    parser.add_argument("--issues", required=True, help="output of gh issue list --state all --json title")
    parser.add_argument("--repo", required=True, help="repository to open issues in, OWNER/NAME")
    parser.add_argument("--dry-run", action="store_true", help="report only; open nothing")
    args = parser.parse_args(argv)

    with open(args.newer) as f:
        newer = json.load(f)
    with open(args.issues) as f:
        titles = [issue["title"] for issue in json.load(f)]
    report = run(newer, titles, args.repo, args.dry_run)
    sys.stdout.write(report)
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
