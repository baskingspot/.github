"""Pick a repo's newest release tag from GitHub's tag list.

GitHub's /releases/latest only sees GitHub Releases. A repo can tag a release
without creating a Release object, as gh-actions does after v0.14.1, so the
audit and the release status report read the tags instead.
"""

from __future__ import annotations

import re
from typing import Any

TAG = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")


def newest_tag(tags: list[dict[str, Any]]) -> tuple[str, str] | None:
    """The highest vX.Y.Z tag and its commit SHA, or None if none match."""
    best: tuple[tuple[int, int, int], str, str] | None = None
    for tag in tags:
        match = TAG.match(str(tag.get("name") or ""))
        sha = str((tag.get("commit") or {}).get("sha") or "")
        if match is None or not sha:
            continue
        version = (int(match.group(1)), int(match.group(2)), int(match.group(3)))
        if best is None or version > best[0]:
            best = (version, str(tag["name"]), sha)
    return None if best is None else (best[1], best[2])
