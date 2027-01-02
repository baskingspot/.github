"""Offline tests for report_audit.py with a mock gh executable."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

REPORT = Path(__file__).with_name("report_audit.py")
FAKE_GH = """#!{python}
import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
body = sys.stdin.read() if "--input" in args else None
with Path(os.environ["MOCK_GH_LOG"]).open("a", encoding="utf-8") as log:
    log.write(json.dumps({{"args": args, "body": body}}) + "\\n")
state = json.loads(Path(os.environ["MOCK_GH_STATE"]).read_text(encoding="utf-8"))
if "GET" in args:
    print(json.dumps(state["issues"]))
elif "POST" in args:
    print(json.dumps({{"number": 9, "html_url": "https://example.test/issues/9"}}))
else:
    print("{{}}")
"""


class ReportAuditTest(unittest.TestCase):
    def invoke(
        self, result: str, issues: list[dict[str, Any]]
    ) -> tuple[subprocess.CompletedProcess[str], list[dict[str, Any]]]:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            fake_gh = bin_dir / "gh"
            fake_gh.write_text(FAKE_GH.format(python=sys.executable), encoding="utf-8")
            fake_gh.chmod(0o755)
            log = root / "gh.log"
            state = root / "state.json"
            state.write_text(json.dumps({"issues": issues}), encoding="utf-8")
            env = {
                **os.environ,
                "PATH": f"{bin_dir}:{os.environ['PATH']}",
                "GH_TOKEN": "test-token",
                "MOCK_GH_LOG": str(log),
                "MOCK_GH_STATE": str(state),
            }
            completed = subprocess.run(
                [
                    sys.executable,
                    str(REPORT),
                    "--repo",
                    "o/r",
                    "--result",
                    result,
                    "--run-url",
                    "https://github.com/o/r/actions/runs/9",
                ],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            calls = (
                [json.loads(line) for line in log.read_text().splitlines()]
                if log.exists()
                else []
            )
            return completed, calls

    def test_failure_creates_one_issue_with_only_the_run_link(self) -> None:
        completed, calls = self.invoke(
            "failure",
            [
                {
                    "title": "audit: weekly findings",
                    "number": 1,
                    "pull_request": {},
                    "user": {"login": "github-actions[bot]"},
                }
            ],
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("created", completed.stdout)
        self.assertEqual([call["args"][2] for call in calls], ["GET", "POST"])
        post = [call for call in calls if "POST" in call["args"]]
        self.assertEqual(len(post), 1)
        body = json.loads(post[0]["body"])
        self.assertEqual(body["title"], "audit: weekly findings")
        self.assertEqual(body["type"], "Task")
        self.assertEqual(body["labels"], ["priority:next"])
        self.assertEqual(
            body["body"],
            "The weekly org audit failed. "
            "See [the workflow run](https://github.com/o/r/actions/runs/9).\n",
        )

    def test_a_human_issue_with_the_same_title_is_not_touched(self) -> None:
        human = {
            "title": "audit: weekly findings",
            "number": 2,
            "state": "open",
            "user": {"login": "mattrobenolt"},
        }
        completed, calls = self.invoke("failure", [human])
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("created", completed.stdout)
        self.assertEqual([call["args"][2] for call in calls], ["GET", "POST"])
        completed, calls = self.invoke("success", [human])
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("no open issue", completed.stdout)
        self.assertEqual([call["args"][2] for call in calls], ["GET"])

    def test_failure_reopens_and_updates_an_existing_issue(self) -> None:
        completed, calls = self.invoke(
            "failure",
            [
                {
                    "title": "audit: weekly findings",
                    "number": 4,
                    "state": "closed",
                    "user": {"login": "github-actions[bot]"},
                }
            ],
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("updated", completed.stdout)
        patch = [call for call in calls if "PATCH" in call["args"]]
        self.assertEqual(len(patch), 1)
        self.assertIn("repos/o/r/issues/4", patch[0]["args"])
        body = json.loads(patch[0]["body"])
        self.assertEqual(body["state"], "open")

    def test_success_closes_an_open_issue_without_publishing_logs(self) -> None:
        completed, calls = self.invoke(
            "success",
            [
                {
                    "title": "audit: weekly findings",
                    "number": 4,
                    "state": "open",
                    "user": {"login": "github-actions[bot]"},
                }
            ],
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("closed", completed.stdout)
        patch = [call for call in calls if "PATCH" in call["args"]]
        self.assertEqual(len(patch), 1)
        body = json.loads(patch[0]["body"])
        self.assertEqual(body["state"], "closed")
        self.assertEqual(body["body"], "The weekly org audit passed.\n")

    def test_success_ignores_a_closed_or_missing_issue(self) -> None:
        for issues in (
            [],
            [
                {
                    "title": "audit: weekly findings",
                    "number": 4,
                    "state": "closed",
                    "user": {"login": "github-actions[bot]"},
                }
            ],
        ):
            completed, calls = self.invoke("success", issues)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertIn("no open issue", completed.stdout)
            self.assertEqual([call["args"][2] for call in calls], ["GET"])
