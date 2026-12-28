"""Tests for repo_topics.py. The plan is pure, so these need no network."""

import re
import subprocess
import unittest
from typing import Any
from unittest.mock import patch

import repo_topics as rt

TOPIC = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


class TopicsFileTest(unittest.TestCase):
    def test_every_entry_is_sorted_unique_and_valid(self) -> None:
        self.assertTrue(rt.TOPICS["note"])
        for repo, topics in rt.TOPICS["repos"].items():
            self.assertEqual(topics, sorted(set(topics)), repo)
            for topic in topics:
                self.assertRegex(topic, TOPIC, f"{repo}: {topic}")

    def test_the_meta_repo_has_no_topics(self) -> None:
        self.assertEqual([], rt.TOPICS["repos"][".github"])


class PlanTest(unittest.TestCase):
    def test_a_matching_set_has_no_changes(self) -> None:
        self.assertEqual(
            ([], []),
            rt.plan(
                ["zig", "zig-lang", "zig-package"], ["zig", "zig-lang", "zig-package"]
            ),
        )

    def test_a_missing_topic_is_added(self) -> None:
        self.assertEqual((["wasm"], []), rt.plan(["wasm", "zig"], ["zig"]))

    def test_an_extra_topic_is_removed(self) -> None:
        self.assertEqual(([], ["stale"]), rt.plan(["zig"], ["zig", "stale"]))

    def test_a_rename_is_an_add_and_a_remove(self) -> None:
        add, remove = rt.plan(["new-name"], ["old-name"])
        self.assertEqual(["new-name"], add)
        self.assertEqual(["old-name"], remove)

    def test_compare_returns_none_for_a_repo_missing_from_topics_json(self) -> None:
        self.assertIsNone(rt.compare("not-a-real-repo", []))

    def test_findings_call_out_a_missing_repo_entry(self) -> None:
        messages = rt.findings("not-a-real-repo", ["zig"])
        self.assertEqual(1, len(messages))
        self.assertIn("audit/topics.json", messages[0])

    def test_findings_describe_both_missing_and_unexpected_topics(self) -> None:
        messages = rt.findings("wasm", ["zig", "stale"])
        joined = " ".join(messages)
        self.assertIn("missing topics", joined)
        self.assertIn("interpreter", joined)
        self.assertIn("unexpected topics", joined)
        self.assertIn("stale", joined)

    def test_a_matching_repo_has_no_findings(self) -> None:
        topics = rt.wanted("wasm")
        assert topics is not None
        self.assertEqual([], rt.findings("wasm", topics))


class ReadTest(unittest.TestCase):
    def test_read_topics_sorts_the_live_names(self) -> None:
        class Api:
            def get(self, path: str) -> Any:
                self.path = path
                return {"names": ["zig", "wasm"]}

            def send(
                self, method: str, path: str, body: dict[str, Any] | None = None
            ) -> None:
                raise AssertionError("read only")

        api = Api()
        self.assertEqual(["wasm", "zig"], rt.read_topics(api, "wasm"))
        self.assertEqual("repos/baskingspot/wasm/topics", api.path)

    def test_public_repos_excludes_private_and_archived(self) -> None:
        class Api:
            def get(self, path: str) -> Any:
                return [
                    {"name": "b", "private": False, "archived": False},
                    {"name": "a", "private": False, "archived": False},
                    {"name": "internal", "private": True, "archived": False},
                    {"name": "old", "private": False, "archived": True},
                ]

            def send(
                self, method: str, path: str, body: dict[str, Any] | None = None
            ) -> None:
                raise AssertionError("read only")

        self.assertEqual(["a", "b"], rt.public_repos(Api()))


class ApplyTest(unittest.TestCase):
    def test_one_edit_adds_and_removes_what_differs(self) -> None:
        calls: list[tuple[str, ...]] = []

        def fake_run(*args: str) -> subprocess.CompletedProcess[str]:
            calls.append(args)
            return subprocess.CompletedProcess(args, 0, "", "")

        with patch.object(rt, "run", side_effect=fake_run):
            refused = rt.apply_changes("wasm", ["interpreter"], ["stale"])

        self.assertEqual([], refused)
        self.assertEqual(
            [
                (
                    "gh",
                    "repo",
                    "edit",
                    "baskingspot/wasm",
                    "--add-topic",
                    "interpreter",
                    "--remove-topic",
                    "stale",
                )
            ],
            calls,
        )

    def test_a_noop_does_not_call_gh(self) -> None:
        with patch.object(rt, "run") as run:
            self.assertEqual([], rt.apply_changes("wasm", [], []))
        run.assert_not_called()

    def test_a_failure_is_reported(self) -> None:
        failure = subprocess.CompletedProcess([], 1, "", "HTTP 422: nope")
        with patch.object(rt, "run", return_value=failure):
            refused = rt.apply_changes("wasm", ["interpreter"], [])
        self.assertEqual(1, len(refused))
        self.assertIn("HTTP 422: nope", refused[0])


if __name__ == "__main__":
    unittest.main()
