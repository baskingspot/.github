"""Check every public repo's topics against audit/topics.json, the one list.

Every Zig repo has the baseline topics `zig` and `zig-lang`, plus
`zig-package` when it is a package. Specific topics name what the repo
implements. A repo missing from topics.json is a finding, so a new repo
cannot stay unlisted.

Dry run by default. `--apply` adds and removes what differs with
`gh repo edit`, `--repo NAME` reads one repo, and the exit code is 1 when
anything differs.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

from repo_settings import ORG, Api, ApiError, GhApi

TOPICS = json.loads((Path(__file__).parent / "topics.json").read_text(encoding="utf-8"))


def wanted(repo: str) -> list[str] | None:
    """The full topic set for a repo, or None when topics.json has no entry."""
    entry = TOPICS["repos"].get(repo)
    return None if entry is None else list(entry)


def plan(want: list[str], have: list[str]) -> tuple[list[str], list[str]]:
    """The topics to add and the topics to remove, each sorted."""
    want_set = set(want)
    have_set = set(have)
    return sorted(want_set - have_set), sorted(have_set - want_set)


def compare(repo: str, have: list[str]) -> tuple[list[str], list[str]] | None:
    """The add/remove diff for a repo, or None when topics.json has no entry."""
    want = wanted(repo)
    if want is None:
        return None
    return plan(want, have)


def findings(repo: str, have: list[str]) -> list[str]:
    """What disagrees with topics.json, as messages. Empty when it matches."""
    diff = compare(repo, have)
    if diff is None:
        return ["not in audit/topics.json; add its full topic set there"]
    add, remove = diff
    out: list[str] = []
    if add:
        out.append(f"missing topics: {', '.join(add)}. `just topics --apply` fixes it")
    if remove:
        out.append(
            f"unexpected topics: {', '.join(remove)}. `just topics --apply` fixes it"
        )
    return out


def read_topics(api: Api, repo: str) -> list[str]:
    """The repo's live topics, sorted."""
    body = api.get(f"repos/{ORG}/{repo}/topics")
    return sorted(body.get("names") or [])


def public_repos(api: Api) -> list[str]:
    """The org's unarchived public repos, by name. Topics.json lists these."""
    repos = api.get(f"orgs/{ORG}/repos?type=all&per_page=100")
    return sorted(
        repo["name"]
        for repo in repos
        if not repo.get("archived") and not repo.get("private")
    )


def run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, capture_output=True, text=True, check=False)


def apply_changes(repo: str, add: list[str], remove: list[str]) -> list[str]:
    """Apply one add/remove diff with `gh repo edit`. Returns refusals."""
    if not add and not remove:
        return []
    args = ["gh", "repo", "edit", f"{ORG}/{repo}"]
    for topic in add:
        args += ["--add-topic", topic]
    for topic in remove:
        args += ["--remove-topic", topic]
    result = run(*args)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()[:200]
        return [f"gh repo edit failed: {detail}"]
    return []


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", action="append", default=[], help="one repo, by name")
    parser.add_argument("--apply", action="store_true", help="change what differs")
    args = parser.parse_args()
    api = GhApi()
    drift_found = False

    for repo in args.repo or public_repos(api):
        diff = compare(repo, read_topics(api, repo))
        if diff is None:
            drift_found = True
            print(f"{repo}: not in audit/topics.json; add its full topic set there")
            continue
        add, remove = diff
        if (add or remove) and args.apply:
            for refusal in apply_changes(repo, add, remove):
                drift_found = True
                print(f"{repo}: {refusal}")
            # A read right after a write can be stale, so look again before
            # calling a topic drift.
            for _ in range(4):
                diff = compare(repo, read_topics(api, repo))
                if diff is None or diff == ([], []):
                    break
                time.sleep(2)
            if diff is None:
                add, remove = [], []
            else:
                add, remove = diff
        if add:
            drift_found = True
            print(f"{repo}: missing topics: {', '.join(add)}")
        if remove:
            drift_found = True
            print(f"{repo}: unexpected topics: {', '.join(remove)}")
        if not add and not remove:
            print(f"{repo}: matches")
    return 1 if drift_found else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except ApiError as error:  # pragma: no cover - GitHub itself
        print(error, file=sys.stderr)
        sys.exit(1)
    except subprocess.CalledProcessError as error:  # pragma: no cover - gh itself
        print(error, file=sys.stderr)
        sys.exit(1)
