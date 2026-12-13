"""Tests for the worktree sweep against real throwaway repositories."""

import importlib.util
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_SPEC = importlib.util.spec_from_file_location(
    "worktree_sweep", Path(__file__).with_name("worktree-sweep.py")
)
assert _SPEC is not None and _SPEC.loader is not None
sweep = importlib.util.module_from_spec(_SPEC)
# dataclasses walks sys.modules to resolve the module's own annotations.
sys.modules["worktree_sweep"] = sweep
_SPEC.loader.exec_module(sweep)


class Bare(unittest.TestCase):
    """A checkout with one commit on main, and an origin/main to compare with."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.base = self.tmp / "baskingspot"
        self.root = self.tmp / ".worktrees"
        self.repo = self.base / "demo"
        self.repo.mkdir(parents=True)
        self.git("init", "-b", "main")
        self.git("remote", "add", "origin", "git@github.com:baskingspot/demo.git")
        self.git("config", "user.email", "test@example.com")
        self.git("config", "user.name", "Test")
        (self.repo / "README.md").write_text("demo\n")
        self.git("add", "README.md")
        self.git("commit", "-m", "demo: start")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        # The pull request lookup reaches the network, which a test must never do.
        self.pulls = lambda repo: {}

    def tearDown(self):
        self._tmp.cleanup()

    def git(self, *args, cwd=None):
        return subprocess.run(
            ["git", "-C", str(cwd or self.repo), *args],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    def commit_on(self, branch, message):
        self.git("switch", "-q", "-c", branch, "main")
        (self.repo / f"{branch}.txt").write_text(message + "\n")
        self.git("add", ".")
        self.git("commit", "-m", message)
        self.git("switch", "-q", "main")

    def add_commit_where_you_are(self, message):
        (self.repo / f"{message.replace(' ', '-')}.txt").write_text(message + "\n")
        self.git("add", ".")
        self.git("commit", "-m", message)

    def worktree(self, name, path, branch=None):
        path.parent.mkdir(parents=True, exist_ok=True)
        args = ["worktree", "add", str(path)] + ([branch] if branch else ["-b", name])
        return self.git(*args)

    def held(self):
        return {branch: verdict for _, branch, verdict in self.plan().keep}

    def plan(self):
        return sweep.build(self.base, self.root, None, self.pulls)


class Branches(Bare):
    def test_a_branch_already_on_main_is_dropped(self):
        self.git("branch", "old")
        dropped = [(r.name, b, v) for r, b, v in self.plan().drop]
        self.assertIn(("demo", "old", "ancestor"), dropped)

    def test_a_branch_with_a_commit_of_its_own_is_kept(self):
        self.commit_on("wip", "wip: a change main never saw")
        self.assertEqual(self.held()["wip"], "unique")

    def test_the_branch_checked_out_at_the_root_is_kept(self):
        self.commit_on("wip", "wip: a change main never saw")
        self.git("switch", "-q", "wip")
        self.assertEqual(self.held()["wip"], "checked out at the repo root")

    def test_a_merged_pull_request_whose_tip_moved_is_kept(self):
        self.commit_on("pr-branch", "pr: what the review saw")
        reviewed = self.git("rev-parse", "pr-branch")
        self.git("switch", "-q", "pr-branch")
        self.add_commit_where_you_are("pr: pushed after the merge landed")
        self.git("switch", "-q", "main")
        self.pulls = lambda repo: {
            "pr-branch": [
                {
                    "number": 1,
                    "state": "MERGED",
                    "mergedAt": "2026-01-01",
                    "headRefOid": reviewed,
                }
            ]
        }
        self.assertEqual(self.held()["pr-branch"], "merged-pr-stale")

    def test_a_merged_pull_request_whose_tip_is_the_branch_is_dropped(self):
        self.commit_on("pr-branch", "pr: what the review saw")
        reviewed = self.git("rev-parse", "pr-branch")
        self.pulls = lambda repo: {
            "pr-branch": [
                {
                    "number": 1,
                    "state": "MERGED",
                    "mergedAt": "2026-01-01",
                    "headRefOid": reviewed,
                }
            ]
        }
        dropped = [(r.name, b, v) for r, b, v in self.plan().drop]
        self.assertIn(("demo", "pr-branch", "merged-pr"), dropped)

    def test_an_open_pull_request_is_never_touched(self):
        self.commit_on("in-review", "review: not landed")
        self.pulls = lambda repo: {
            "in-review": [
                {"number": 2, "state": "OPEN", "mergedAt": None, "headRefOid": ""}
            ]
        }
        self.assertEqual(self.held()["in-review"], "open-pr")


class Worktrees(Bare):
    def moves(self):
        return [(tree.label, target) for tree, target in self.plan().move]

    def test_a_registration_whose_directory_is_gone_is_pruned(self):
        self.worktree("spent", self.tmp / "gone")
        subprocess.run(["rm", "-rf", str(self.tmp / "gone")], check=True)
        self.assertIn("demo", [repo.name for repo in self.plan().prune])

    def test_a_worktree_outside_the_root_is_moved_under_it(self):
        self.commit_on("feat", "feat: something to hold on to")
        self.worktree("feat", self.tmp / "elsewhere" / "feat", "feat")
        self.assertEqual(self.moves(), [("feat", self.root / "demo" / "feat")])

    def test_a_worktree_inside_the_checkout_is_moved_out(self):
        self.commit_on("feat", "feat: something to hold on to")
        nested = self.repo / ".github" / "worktrees" / "feat"
        self.worktree("feat", nested, "feat")
        self.assertEqual(self.moves(), [("feat", self.root / "demo" / "feat")])

    def test_a_worktree_already_under_the_root_is_left_alone(self):
        self.commit_on("feat", "feat: something to hold on to")
        self.worktree("feat", self.root / "demo" / "feat", "feat")
        self.assertEqual(self.moves(), [])

    def test_a_worktree_of_a_merged_branch_goes_with_its_branch(self):
        self.worktree("spent", self.root / "demo" / "spent")
        plan = self.plan()
        self.assertEqual([tree.label for tree in plan.remove], ["spent"])
        self.assertIn(
            ("demo", "spent", "ancestor"), [(r.name, b, v) for r, b, v in plan.drop]
        )

    def test_a_dirty_worktree_is_neither_removed_nor_moved(self):
        self.worktree("spent", self.tmp / "elsewhere" / "spent")
        (self.tmp / "elsewhere" / "spent" / "scratch.txt").write_text("in progress\n")
        plan = self.plan()
        self.assertEqual(plan.remove, [])
        self.assertEqual(plan.move, [])
        self.assertEqual(
            self.held()["spent"],
            "worktree " + str(self.tmp / "elsewhere" / "spent") + " is dirty (1 files)",
        )


if __name__ == "__main__":
    unittest.main()
