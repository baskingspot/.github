#!/usr/bin/env python3
"""Open, update, or close the single weekly audit issue.

    report_audit.py --repo OWNER/REPO --result success|failure --run-url URL

Uses `gh api` and GH_TOKEN. The issue text is fixed and never includes audit
output or workflow logs. A failed result links the workflow run; a clean result
closes an open issue.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from typing import Any

TITLE = "audit: weekly findings"
BOT_LOGIN = "github-actions[bot]"
FAILED_BODY = "The weekly org audit failed. See [the workflow run]({url}).\n"
CLEAN_BODY = "The weekly org audit passed.\n"


def gh_api(method: str, path: str, body: dict[str, Any] | None = None) -> Any:
    args = ["gh", "api", "--method", method, path]
    if body is not None:
        args += ["--input", "-"]
    result = subprocess.run(
        args,
        input=json.dumps(body) if body is not None else None,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()[:200]
        raise SystemExit(f"gh api {method} {path} failed: {detail}")
    return json.loads(result.stdout) if result.stdout.strip() else {}


def find_issue(repo: str) -> dict[str, Any] | None:
    page = 1
    while True:
        batch = gh_api("GET", f"repos/{repo}/issues?state=all&per_page=100&page={page}")
        for issue in batch:
            if (
                issue.get("title") == TITLE
                and "pull_request" not in issue
                and (issue.get("user") or {}).get("login") == BOT_LOGIN
            ):
                return issue
        if len(batch) < 100:
            return None
        page += 1


def run(repo: str, result: str, run_url: str) -> str:
    issue = find_issue(repo)
    if result == "failure":
        body = FAILED_BODY.format(url=run_url)
        if issue is None:
            gh_api(
                "POST",
                f"repos/{repo}/issues",
                {
                    "title": TITLE,
                    "body": body,
                    "type": "Task",
                    "labels": ["priority:next"],
                },
            )
            return "created"
        gh_api(
            "PATCH",
            f"repos/{repo}/issues/{issue['number']}",
            {"state": "open", "body": body},
        )
        return "updated"
    if issue is None or issue.get("state") != "open":
        return "no open issue"
    gh_api(
        "PATCH",
        f"repos/{repo}/issues/{issue['number']}",
        {"state": "closed", "body": CLEAN_BODY},
    )
    return "closed"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", default=os.environ.get("REPO", ""))
    parser.add_argument("--result", choices=("success", "failure"), required=True)
    parser.add_argument("--run-url", required=True)
    args = parser.parse_args()
    if not args.repo:
        parser.error("--repo or REPO is required")
    if not args.run_url.startswith("https://"):
        parser.error("--run-url must be an https URL")
    print(run(args.repo, args.result, args.run_url))
    return 0


if __name__ == "__main__":
    sys.exit(main())
