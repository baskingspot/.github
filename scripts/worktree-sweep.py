#!/usr/bin/env python3
"""Sweep the worktrees and stale branches out of the org's checkouts.

Every baskingspot checkout under ``~/code/baskingspot`` is inspected for three
kinds of drift:

* a worktree registration whose directory is gone, which git still lists and
  which makes every later ``worktree list`` lie;
* a live worktree that sits outside the canonical root, or that a tool dropped
  inside a checkout, where git and editors trip over it;
* a local branch whose content already sits on the default branch, so the
  branch is only costing space in ``git branch``.

The default run reports. ``--apply`` prunes the dead registrations, deletes the
branches that are provably already on main, and moves the misplacements under
the canonical root.

Remote refs are never touched. Neither is a dirty tree, a branch with an open
pull request, nor a branch holding a commit that main does not have.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_BASE = Path.home() / "code" / "baskingspot"
DEFAULT_ROOT = Path.home() / "code" / ".worktrees"
DEFAULT_BRANCH = "main"

# A branch is deleted only when its content is already on the default branch.
# These are the ways to know that.
SAFE = ("ancestor", "merged-pr", "patches-upstream")


def git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=False
    )


def git_out(repo: Path, *args: str) -> str:
    return git(repo, *args).stdout.strip()


def checkouts(base: Path) -> list[Path]:
    """Every directory under *base* whose origin is the baskingspot org."""
    repos = []
    for child in sorted(base.iterdir()):
        if not child.is_dir() or not (child / ".git").exists():
            continue
        if "baskingspot" in git_out(child, "remote", "get-url", "origin"):
            repos.append(child)
    return repos


def default_branch(repo: Path) -> str:
    name = git_out(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    return name.removeprefix("origin/") or DEFAULT_BRANCH


def is_under(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
    except ValueError:
        return False
    return True


def nested_in(path: Path, repos: list[Path]) -> Path | None:
    """The checkout that *path* sits inside, if any. A worktree inside a
    checkout confuses every tool that walks the tree."""
    for repo in repos:
        if path.resolve() != repo.resolve() and is_under(path, repo):
            return repo
    return None


@dataclass
class Worktree:
    repo: Path
    path: Path
    branch: str | None
    sha: str | None
    dead: bool
    dirty: int = 0

    @property
    def label(self) -> str:
        return self.branch or f"detached {(self.sha or '')[:8]}"


def read_worktrees(repo: Path) -> list[Worktree]:
    """Parse ``git worktree list --porcelain``, one blank-separated record per
    worktree. The primary worktree is first."""
    trees = []
    for block in git_out(repo, "worktree", "list", "--porcelain").split("\n\n"):
        record = dict(line.split(" ", 1) for line in block.splitlines() if " " in line)
        if "worktree" not in record:
            continue
        path = Path(record["worktree"])
        branch = record.get("branch", "").removeprefix("refs/heads/") or None
        trees.append(
            Worktree(
                repo=repo,
                path=path,
                branch=branch,
                sha=None if branch else record.get("HEAD"),
                dead="prunable" in record or not path.exists(),
            )
        )
    return trees


def count_dirty(tree: Worktree) -> None:
    if tree.dead:
        return
    changed = git(tree.path, "status", "--porcelain").stdout
    tree.dirty = len([line for line in changed.splitlines() if line.strip()])


def pull_requests(repo: Path) -> dict[str, list[dict[str, object]]]:
    """Every PR keyed by head branch, or nothing when gh is unavailable."""
    if not shutil.which("gh"):
        return {}
    result = subprocess.run(
        [
            "gh",
            "pr",
            "list",
            "--repo",
            f"baskingspot/{repo.name}",
            "--state",
            "all",
            "--json",
            "number,headRefName,state,mergedAt,headRefOid",
            "--limit",
            "500",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return {}
    keyed: dict[str, list[dict[str, object]]] = defaultdict(list)
    for pull in json.loads(result.stdout or "[]"):
        keyed[pull["headRefName"]].append(pull)
    return keyed


def classify(repo: Path, branch: str, base: str, pulls: list[dict[str, object]]) -> str:
    """How a branch relates to the default branch.

    The safe verdicts are ``ancestor``, ``merged-pr`` and ``patches-upstream``.
    ``open-pr`` and ``unique`` mean the branch is not ours to remove, and
    ``merged-pr-stale`` means a pull request merged but the local branch kept
    moving afterwards, so it holds commits no review ever saw.
    """
    head = f"refs/heads/{branch}"
    tip = git_out(repo, "rev-parse", head)
    if git(repo, "merge-base", "--is-ancestor", head, f"origin/{base}").returncode == 0:
        return "ancestor"
    if any(pull.get("state") == "OPEN" for pull in pulls):
        return "open-pr"
    # A pull request proves the branch landed only when its head is the branch
    # tip. A branch that moved after the merge has commits nobody reviewed.
    merged = [pull for pull in pulls if pull.get("mergedAt")]
    if any(pull.get("headRefOid") == tip for pull in merged):
        return "merged-pr"
    # A squash merge keeps the change but not the commit, so git cherry is the
    # only thing that recognizes it: no "+" lines means every patch is on main.
    cherry = git(repo, "cherry", f"origin/{base}", head).stdout
    if cherry and not any(line.startswith("+") for line in cherry.splitlines()):
        return "patches-upstream"
    return "merged-pr-stale" if merged else "unique"


@dataclass
class Plan:
    prune: set[Path] = field(default_factory=set)
    remove: list[Worktree] = field(default_factory=list)
    move: list[tuple[Worktree, Path]] = field(default_factory=list)
    drop: list[tuple[Path, str, str]] = field(default_factory=list)
    keep: list[tuple[Path, str, str]] = field(default_factory=list)
    remote: dict[Path, int] = field(default_factory=dict)

    @property
    def findings(self) -> int:
        return len(self.prune) + len(self.remove) + len(self.move) + len(self.drop)


def build(
    base: Path,
    root: Path,
    only: str | None,
    pulls_for: Callable[[Path], dict[str, list[dict[str, object]]]] | None = None,
) -> Plan:
    """Plan the sweep. ``pulls_for`` is a seam for the tests, which must not
    reach the network."""
    pulls_for = pulls_for or pull_requests
    repos = checkouts(base)
    if only:
        repos = [repo for repo in repos if repo.name == only]
        if not repos:
            raise SystemExit(f"no baskingspot checkout named {only} under {base}")

    plan = Plan()
    for repo in repos:
        trees = read_worktrees(repo)
        for tree in trees[1:]:
            if not tree.dead:
                count_dirty(tree)

        branch = default_branch(repo)
        pulls = pulls_for(repo)
        local = [
            name
            for name in git_out(
                repo, "for-each-ref", "--format=%(refname:short)", "refs/heads"
            ).splitlines()
            if name and name != branch
        ]
        by_branch = {tree.branch: tree for tree in trees[1:] if tree.branch}
        at_root = trees[0].branch if trees else None

        for name in local:
            verdict = classify(repo, name, branch, pulls.get(name, []))
            tree = by_branch.get(name)
            if name == at_root:
                plan.keep.append((repo, name, "checked out at the repo root"))
            elif verdict not in SAFE:
                plan.keep.append((repo, name, verdict))
            elif tree and tree.dead:
                plan.drop.append((repo, name, verdict))
            elif tree and tree.dirty:
                plan.keep.append(
                    (repo, name, f"worktree {tree.path} is dirty ({tree.dirty} files)")
                )
            elif tree:
                plan.remove.append(tree)
                plan.drop.append((repo, name, verdict))
            else:
                plan.drop.append((repo, name, verdict))

        for tree in trees[1:]:
            if tree.dead:
                plan.prune.add(repo)
            elif (
                tree not in plan.remove
                and not tree.dirty
                and (nested_in(tree.path, repos) or not is_under(tree.path, root))
            ):
                plan.move.append((tree, root / repo.name / tree.path.name))

        remotes = [
            ref
            for ref in git_out(
                repo,
                "for-each-ref",
                "--format=%(refname:lstrip=3)",
                "refs/remotes/origin",
            ).splitlines()
            if ref and ref not in ("HEAD", branch)
        ]
        if remotes:
            plan.remote[repo] = len(remotes)
    return plan


def report(plan: Plan, root: Path) -> None:
    if plan.prune:
        names = ", ".join(sorted(repo.name for repo in plan.prune))
        print(f"dead worktree registrations, directory already gone: {names}")
    if plan.remove:
        print("\nworktrees whose branch is already on main:")
        for tree in plan.remove:
            print(f"  {tree.repo.name:14} {tree.label:44} {tree.path}")
    if plan.drop:
        print("\nlocal branches already on main:")
        for repo, name, verdict in plan.drop:
            print(f"  {repo.name:14} {name:44} {verdict}")
    if plan.move:
        print(f"\nworktrees outside {root}:")
        for tree, target in plan.move:
            print(f"  {tree.repo.name:14} {tree.label:44} {tree.path} -> {target}")
    if plan.keep:
        print("\nleft alone:")
        for repo, name, reason in plan.keep:
            print(f"  {repo.name:14} {name:44} {reason}")
    if plan.remote:
        total = sum(plan.remote.values())
        detail = ", ".join(
            f"{repo.name} {count}" for repo, count in sorted(plan.remote.items())
        )
        print(f"\nremote branches off the default branch: {total} ({detail})")
        print("  not ours to delete; this tool never touches a remote ref")


def apply(plan: Plan, root: Path) -> None:
    for repo in sorted(plan.prune):
        git(repo, "worktree", "prune")
        print(f"pruned {repo.name}")

    for tree in plan.remove:
        # The tree is clean by construction, so --force only clears ignored
        # build artifacts (.direnv, .zig-cache) that otherwise block removal.
        result = git(tree.repo, "worktree", "remove", "--force", str(tree.path))
        if result.returncode != 0:
            print(f"{tree.repo.name}: {result.stderr.strip()}", file=sys.stderr)
        else:
            print(f"removed {tree.path}")

    dropped: dict[Path, list[str]] = defaultdict(list)
    for repo, name, _ in plan.drop:
        dropped[repo].append(name)
    for repo, names in dropped.items():
        result = git(repo, "branch", "-D", *names)
        if result.returncode != 0:
            print(f"{repo.name}: {result.stderr.strip()}", file=sys.stderr)
        else:
            print(f"deleted {len(names)} branches in {repo.name}")

    for tree, target in plan.move:
        if target.exists():
            print(f"skipped, {target} exists", file=sys.stderr)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        result = git(tree.repo, "worktree", "move", str(tree.path), str(target))
        if result.returncode != 0:
            print(f"move failed: {result.stderr.strip()}", file=sys.stderr)
        else:
            print(f"moved {tree.path} -> {target}")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description="Find and remove dead worktrees, misplaced worktrees, and local branches that are already on main.",
    )
    parser.add_argument(
        "--base", type=Path, default=DEFAULT_BASE, help="where the org's checkouts live"
    )
    parser.add_argument(
        "--worktree-root",
        type=Path,
        default=DEFAULT_ROOT,
        help="where worktrees belong",
    )
    parser.add_argument("--repo", help="sweep one checkout by name")
    parser.add_argument(
        "--apply",
        action="store_true",
        help="make the changes instead of reporting them",
    )
    args = parser.parse_args(argv)

    if not args.base.is_dir():
        raise SystemExit(f"{args.base} is not a directory")

    plan = build(args.base, args.worktree_root, args.repo)
    report(plan, args.worktree_root)
    if not args.apply:
        if plan.findings:
            print(
                f"\n{plan.findings} findings. --apply clears the ones above that are not left alone."
            )
        return 1 if plan.findings else 0

    apply(plan, args.worktree_root)
    left = build(args.base, args.worktree_root, args.repo).findings
    print(f"\n{'clean' if not left else f'{left} findings remain'}")
    return 1 if left else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
