#!/usr/bin/env python3
"""Plan and apply the org's Zig dependency updates across the checkouts.

The default run is a preview: it shows each active manifest's current pins,
newer releases, and proposals that would split a consumer graph. It writes
nothing. `--apply` prepares one repo (or the repos touched by named deps) in a
temporary copy, lets `zig fetch --save=<key>` write each hash, checks the
proposed graph, regenerates `build.zig.zon.nix` when the repo has one, and then
writes the changed files. It never commits or pushes.

Policy:
- Automatic updates move direct production pins (eager dependencies and public
  optional dependencies) to newer numeric `vX.Y.Z` tags. Lazy root-only tools
  such as `testingx` are listed as tool releases and update only when named
  with `--dep`.
- Commit pins are frozen until an explicit `--ref` promotion with a named
  `--dep`.
- A pin never downgrades, a hash is never rewritten under an unchanged URL,
  and a commit pin never moves to a tag that declares the same version.
- One set of eligible changes is tried per repo. If the proposed graph splits
  a fingerprint, the whole set is discarded and both paths are printed. There
  is no subset search.

    python3 update-deps.py
    python3 update-deps.py --repo grpc --apply
    python3 update-deps.py --dep testingx --apply
    python3 update-deps.py --dep tls --ref v0.12.0 --apply
    python3 update-deps.py --check
"""

from __future__ import annotations

import argparse
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from zig_graph import (
    Discovery,
    GraphResult,
    GraphWalker,
    Manifest,
    PackageStore,
    RootSpec,
    ZigFetcher,
    ZigGraphError,
    active_dependencies,
    discover_roots,
    format_discovery,
    format_result,
    parse_manifest,
)

ORG = "baskingspot"
SKIP = ("zig-pkg", "zig-out", ".zig-cache", ".git", "node_modules", "worktrees")
TAG = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")
SITE_PIN = re.compile(
    r"^https://baskingspot\.dev/([a-z0-9-]+)/(v?(\d+)\.(\d+)\.(\d+))\.tar\.gz$"
)
GIT_PIN = re.compile(
    r"^git\+https://github\.com/baskingspot/([a-z0-9-]+)#([0-9a-f]{40})$"
)
ORG_URL = re.compile(
    r"^(?:https?://github\.com/baskingspot/([a-z0-9-]+)|https://baskingspot\.dev/([a-z0-9-]+)/)"
)
ZIG_PACKAGES_CALL = re.compile(r"\bzigPackages\s*\{")
VERSION = tuple[int, int, int]


class UpdateError(Exception):
    """A dependency update that cannot be planned or applied."""


@dataclass(frozen=True)
class Release:
    ref: str
    sha: str
    version: VERSION


@dataclass(frozen=True)
class RefTarget:
    ref: str
    sha: str
    tagged: bool
    version: VERSION | None


@dataclass(frozen=True)
class Pin:
    repo: str
    repo_path: Path
    root_label: str
    manifest_path: Path
    rel_path: str
    key: str
    dep: str
    url: str
    hash: str
    lazy: bool
    kind: str  # tag, commit, other
    current_ref: str
    current_version: VERSION | None
    active: bool


@dataclass(frozen=True)
class Candidate:
    pin: Pin
    ref: str
    sha: str
    tagged: bool
    version: VERSION | None
    url: str


@dataclass(frozen=True)
class Planned:
    pin: Pin
    status: str  # current, available, tool, frozen, held
    candidate: Candidate | None = None
    latest_ref: str | None = None
    note: str | None = None


@dataclass
class Simulation:
    repo: str
    status: str  # available, blocked, error
    changes: dict[str, bytes] = field(default_factory=dict)
    lines: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def run(
    *args: str,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    allow_failure: bool = False,
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        args, cwd=cwd, env=env, capture_output=True, text=True, check=False
    )
    if result.returncode != 0 and not allow_failure:
        raise UpdateError(
            f"{' '.join(args)} failed:\n{(result.stderr or result.stdout).strip()}"
        )
    return result


def git_top(path: Path) -> Path:
    return Path(
        run("git", "-C", str(path), "rev-parse", "--show-toplevel").stdout.strip()
    )


def dirty(repo: Path) -> bool:
    result = run(
        "git",
        "-C",
        str(repo),
        "status",
        "--porcelain",
        allow_failure=True,
    )
    return result.returncode == 0 and bool(result.stdout.strip())


def remotes(dep: str) -> dict[str, str]:
    """ref name => commit for the dependency's tags and HEAD, without a clone."""
    url = f"https://github.com/{ORG}/{dep}.git"
    result = run("git", "ls-remote", url, allow_failure=True)
    if result.returncode != 0:
        raise UpdateError(
            f"cannot list refs for {ORG}/{dep}: {(result.stderr or result.stdout).strip()}"
        )
    refs: dict[str, str] = {}
    for line in result.stdout.splitlines():
        if not line.strip():
            continue
        sha, ref = line.split("\t", 1)
        refs[ref] = sha
    return refs


def parse_version(ref: str) -> VERSION | None:
    match = TAG.match(ref)
    if match is None:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def format_version(version: VERSION | None, fallback: str = "unknown") -> str:
    if version is None:
        return fallback
    return f"v{version[0]}.{version[1]}.{version[2]}"


def newest_tag(refs: dict[str, str]) -> tuple[str, str] | None:
    best: tuple[VERSION, str, str] | None = None
    for ref, sha in refs.items():
        if not ref.startswith("refs/tags/"):
            continue
        name = ref.removeprefix("refs/tags/")
        version = parse_version(name)
        if version is None:
            continue
        target = refs.get(f"{ref}^{{}}", sha)
        if best is None or version > best[0]:
            best = (version, name, target)
    return None if best is None else (best[1], best[2])


def resolve(dep: str, wanted: str | None) -> tuple[str, str, bool]:
    """The ref name, commit, and whether the ref is a release tag."""
    refs = remotes(dep)
    if wanted:
        if re.fullmatch(r"[0-9a-f]{40}", wanted):
            return wanted[:12], wanted, False
        for ref in (f"refs/tags/{wanted}", f"refs/heads/{wanted}"):
            if ref in refs:
                return (
                    wanted,
                    refs.get(f"{ref}^{{}}", refs[ref]),
                    ref.startswith("refs/tags/"),
                )
        raise UpdateError(f"{ORG}/{dep} has no ref named {wanted}")
    tag = newest_tag(refs)
    if tag is not None:
        return tag[0], tag[1], True
    head = refs.get("HEAD")
    if head is None:
        raise UpdateError(f"{ORG}/{dep} has no HEAD")
    return "main", head, False


def resolve_latest(
    dep: str, remotes_fn: Callable[[str], dict[str, str]]
) -> Release | None:
    tag = newest_tag(remotes_fn(dep))
    if tag is None:
        return None
    version = parse_version(tag[0])
    if version is None:
        return None
    return Release(tag[0], tag[1], version)


def resolve_ref(
    dep: str, wanted: str, remotes_fn: Callable[[str], dict[str, str]]
) -> RefTarget:
    refs = remotes_fn(dep)
    if re.fullmatch(r"[0-9a-f]{40}", wanted):
        return RefTarget(wanted[:12], wanted, False, None)
    for prefix in ("refs/tags/", "refs/heads/"):
        ref = f"{prefix}{wanted}"
        if ref in refs:
            tagged = prefix == "refs/tags/"
            sha = refs.get(f"{ref}^{{}}", refs[ref])
            return RefTarget(
                wanted, sha, tagged, parse_version(wanted) if tagged else None
            )
    raise UpdateError(f"{ORG}/{dep} has no ref named {wanted}")


def pin_url(dep: str, ref: str, sha: str, tagged: bool) -> str:
    """A tag pins through the site; anything else pins the commit on GitHub."""
    if tagged:
        return f"https://baskingspot.dev/{dep}/{ref}.tar.gz"
    return f"git+https://github.com/{ORG}/{dep}#{sha}"


def pinned_version(text: str, dep: str) -> str | None:
    """The version the zon's hash label declares for dep, if it names one.

    Zig writes the label as `<name>-<version>-<hash>`, so the version next to a
    dependency's hash is the version that package declares.
    """
    match = re.search(rf'\.hash = "{re.escape(dep)}-(\d+\.\d+\.\d+)-', text)
    return None if match is None else match.group(1)


def hash_version(dep: str, hash_value: str) -> VERSION | None:
    match = re.match(rf"^{re.escape(dep)}-(\d+)\.(\d+)\.(\d+)-", hash_value)
    if match is None:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def holds_commit_pin(text: str, dep: str, tag_ref: str) -> bool:
    """Whether a zon's commit pin for dep must survive a tag of the same version.

    A commit pin is a deliberate choice: it names code that is not the tag.
    Rewriting it to `vX.Y.Z` when the package already declares `X.Y.Z` changes
    the package without changing the version, and nothing in a repo's own CI
    can see the difference. It is not an update, so it does not happen.
    """
    if pinned_version(text, dep) != tag_ref.removeprefix("v"):
        return False
    return (
        re.search(rf"git\+https://github\.com/{ORG}/{re.escape(dep)}#", text)
        is not None
    )


def zon_files(root: Path) -> list[Path]:
    files = []
    for path in root.rglob("build.zig.zon"):
        if any(part in SKIP for part in path.parts):
            continue
        files.append(path)
    return sorted(files)


def parse_org_dep(url: str) -> tuple[str, str, str | None, VERSION | None] | None:
    """The org dependency, pin kind, tag/ref, and version a URL names."""
    site = SITE_PIN.match(url)
    if site is not None:
        version = (int(site.group(3)), int(site.group(4)), int(site.group(5)))
        return site.group(1), "tag", site.group(2), version
    git = GIT_PIN.match(url)
    if git is not None:
        return git.group(1), "commit", git.group(2), None
    other = ORG_URL.match(url)
    if other is not None:
        return (other.group(1) or other.group(2)), "other", None, None
    return None


def pins_for_manifest(
    repo: str,
    repo_path: Path,
    root_label: str,
    manifest_path: Path,
    manifest: Manifest,
) -> list[Pin]:
    deps = manifest.dependencies
    active_keys = {active.name for active in active_dependencies(manifest)}
    pins: list[Pin] = []
    for key in sorted(deps):
        dep = deps[key]
        if dep.url is None:
            continue
        parsed = parse_org_dep(dep.url)
        if parsed is None:
            continue
        dep_name, kind, ref, version = parsed
        hash_value = dep.hash or ""
        if version is None:
            version = hash_version(dep_name, hash_value)
        pins.append(
            Pin(
                repo=repo,
                repo_path=repo_path,
                root_label=root_label,
                manifest_path=manifest_path,
                rel_path=manifest_path.relative_to(repo_path).as_posix(),
                key=key,
                dep=dep_name,
                url=dep.url,
                hash=hash_value,
                lazy=bool(dep.lazy),
                kind=kind,
                current_ref=ref or "",
                current_version=version,
                active=key in active_keys,
            )
        )
    return pins


def plan_pin(
    pin: Pin,
    *,
    latest: Release | None,
    named: bool,
    explicit: RefTarget | None,
) -> Planned:
    if explicit is not None:
        target_url = pin_url(pin.dep, explicit.ref, explicit.sha, explicit.tagged)
        if target_url == pin.url:
            return Planned(pin, "current")
        if explicit.tagged:
            target_version = explicit.version
            if (
                target_version is not None
                and pin.current_version is not None
                and target_version < pin.current_version
            ):
                raise UpdateError(
                    f"refusing to downgrade {pin.dep} in {pin.repo}: "
                    f"{format_version(pin.current_version)} -> {explicit.ref}"
                )
            if (
                target_version is not None
                and pin.current_version is not None
                and target_version == pin.current_version
            ):
                if pin.kind == "commit":
                    return Planned(
                        pin,
                        "held",
                        note=(
                            f"commit pin {pin.current_ref[:7]} declares "
                            f"{format_version(pin.current_version)}; "
                            "re-sourcing the same version is not an update"
                        ),
                    )
                return Planned(
                    pin,
                    "held",
                    note=(
                        f"{pin.current_ref} and {explicit.ref} declare the same version"
                    ),
                )
        candidate = Candidate(
            pin,
            explicit.ref,
            explicit.sha,
            explicit.tagged,
            explicit.version,
            target_url,
        )
        return Planned(pin, "available", candidate)

    if pin.kind != "tag":
        return Planned(pin, "frozen")
    if latest is None:
        return Planned(pin, "frozen")
    if pin.current_version is None:
        return Planned(pin, "frozen")
    if latest.version < pin.current_version:
        return Planned(pin, "current")
    target_url = pin_url(pin.dep, latest.ref, latest.sha, True)
    if latest.version == pin.current_version:
        return Planned(pin, "current")
    if not (named or pin.active):
        return Planned(pin, "tool", latest_ref=latest.ref)
    candidate = Candidate(pin, latest.ref, latest.sha, True, latest.version, target_url)
    return Planned(pin, "available", candidate)


def repo_path_for(root: Path, repo: str) -> Path:
    if root.name == repo and (root / ".git").exists():
        return root
    return root / repo


def resolve_roots(
    root: Path, repo_filter: list[str] | None, dep_filter: list[str] | None
) -> tuple[list[RootSpec], list, list[RootSpec]]:
    try:
        discovery = discover_roots(root)
    except ZigGraphError as exc:
        raise UpdateError(str(exc)) from exc
    if not discovery.roots:
        raise UpdateError(f"no tracked build.zig.zon under {root}")
    names = {spec.repo for spec in discovery.roots}
    if repo_filter:
        aliases = {".": root.name} if (root / ".git").exists() else {}
        wanted = [aliases.get(name, name) for name in repo_filter]
        missing = sorted(set(wanted) - names)
        if missing:
            raise UpdateError(f"no active manifests in repo: {', '.join(missing)}")
        roots = [spec for spec in discovery.roots if spec.repo in wanted]
    else:
        roots = list(discovery.roots)
    if dep_filter:
        wanted_deps = set(dep_filter)
        kept = []
        for spec in roots:
            try:
                manifest = parse_manifest(spec.path)
            except ZigGraphError as exc:
                raise UpdateError(str(exc)) from exc
            deps = {
                parsed[0]
                for dep in manifest.dependencies.values()
                if dep.url is not None
                for parsed in [parse_org_dep(dep.url)]
                if parsed is not None
            }
            if deps & wanted_deps:
                kept.append(spec)
        if not kept:
            raise UpdateError(
                f"no active manifest in scope depends on: {', '.join(dep_filter)}"
            )
        roots = kept
    return roots, discovery.excluded, list(discovery.roots)


def build_pins(root: Path, roots: list[RootSpec]) -> list[Pin]:
    pins: list[Pin] = []
    for spec in roots:
        try:
            manifest = parse_manifest(spec.path)
        except ZigGraphError as exc:
            raise UpdateError(str(exc)) from exc
        repo_path = repo_path_for(root, spec.repo)
        pins.extend(
            pins_for_manifest(spec.repo, repo_path, spec.label, spec.path, manifest)
        )
    return pins


def _short_ref(pin: Pin) -> str:
    if pin.kind == "commit":
        return pin.current_ref[:7]
    return pin.current_ref or "unknown"


def _pin_version_label(pin: Pin) -> str:
    if pin.kind == "tag":
        return pin.current_ref or format_version(pin.current_version)
    if pin.current_version is not None:
        return f"{pin.current_ref[:7]} ({format_version(pin.current_version)})"
    return pin.current_ref[:7] if pin.current_ref else "unknown"


def _target_label(candidate: Candidate) -> str:
    if candidate.tagged:
        return candidate.ref
    return candidate.sha[:7]


def _aggregate_rows(planned: list[Planned], status: str) -> list[str]:
    grouped: dict[tuple[str, str, str], int] = {}
    for item in planned:
        if item.status != status:
            continue
        pin = item.pin
        if status == "current":
            target = _pin_version_label(pin)
        elif status == "tool":
            target = f"{_short_ref(pin)} -> {item.latest_ref}"
        elif status == "frozen" or status == "held":
            target = _short_ref(pin)
        else:
            target = _pin_version_label(pin)
        key = (pin.dep, target, item.note or "")
        grouped[key] = grouped.get(key, 0) + 1
    rows: list[str] = []
    for (dep, target, note), count in sorted(grouped.items()):
        suffix = f" ({count} manifests)" if count > 1 else ""
        if note and status in {"tool", "held"}:
            rows.append(f"{dep} {target}{suffix}; {note}")
        else:
            rows.append(f"{dep} {target}{suffix}")
    return rows


def _candidate_rows(candidates: list[Candidate]) -> list[str]:
    grouped: dict[tuple[str, str, str], int] = {}
    for candidate in candidates:
        pin = candidate.pin
        key = (pin.dep, _short_ref(pin), _target_label(candidate))
        grouped[key] = grouped.get(key, 0) + 1
    rows: list[str] = []
    for (dep, current, target), count in sorted(grouped.items()):
        suffix = f" ({count} manifests)" if count > 1 else ""
        rows.append(f"{dep} {current} -> {target}{suffix}")
    return rows


def _node_label(result: GraphResult, identifier: str, fallback: str) -> str:
    node = result.nodes.get(identifier)
    if node is None or node.manifest is None:
        return fallback
    manifest = node.manifest
    name = manifest.name or fallback
    if node.url and node.url.startswith("git+https://github.com/"):
        sha = node.url.rsplit("#", 1)[-1]
        return f"{name} {sha[:7]}"
    if manifest.version:
        return f"{name} {format_version(parse_version(manifest.version), manifest.version)}"
    return name


def _path_nodes(result: GraphResult, path: tuple[str, ...]) -> list[str]:
    labels = [path[0]]
    for step in path[1:]:
        match = re.search(r"\[([^\]]+)\]$", step)
        if match is None:
            labels.append(step)
            continue
        identifier = match.group(1)
        fallback = step[: step.rfind(" [")] if " [" in step else step
        labels.append(_node_label(result, identifier, fallback))
    return labels


def _path_identifier(path: str) -> str | None:
    match = re.search(r"\[([^\]]+)\]$", path)
    return None if match is None else match.group(1)


def _parent_name(result: GraphResult, path: tuple[str, ...]) -> str | None:
    if len(path) < 3:
        return None
    parent_identifier = _path_identifier(path[-2])
    if parent_identifier is None:
        return None
    node = result.nodes.get(parent_identifier)
    if node is not None and node.manifest is not None and node.manifest.name:
        return node.manifest.name
    return path[-2].split(" [", 1)[0]


def _article(name: str) -> str:
    if name[:1].lower() in "aeiou" or name.lower() in {"http", "html"}:
        return "an"
    return "a"


def _node_version_label(result: GraphResult, identifier: str, fallback: str) -> str:
    node = result.nodes.get(identifier)
    if node is not None and node.manifest is not None and node.manifest.version:
        return format_version(
            parse_version(node.manifest.version), node.manifest.version
        )
    return fallback


def _format_blocked(
    repo: str,
    roots: list[RootSpec],
    repo_path: Path,
    temp_repo: Path,
    candidates: list[Candidate],
    results: list[GraphResult],
) -> list[str]:
    lines: list[str] = []
    candidate_manifest_keys: dict[str, list[Candidate]] = {}
    for candidate in candidates:
        candidate_manifest_keys.setdefault(candidate.pin.rel_path, []).append(candidate)
    root_rel = {
        spec.path.relative_to(repo_path).as_posix(): spec.label for spec in roots
    }
    for result in results:
        if not result.duplicates:
            continue
        rel = result.root.relative_to(temp_repo).as_posix()
        manifest_candidates = candidate_manifest_keys.get(rel, [])
        for duplicate in result.duplicates:
            proposed_occ = None
            proposed_candidate = None
            for candidate in manifest_candidates:
                if duplicate.name and candidate.pin.dep != duplicate.name:
                    continue
                for occurrence in duplicate.occurrences:
                    if len(occurrence.path) >= 2 and occurrence.path[1].startswith(
                        f"{candidate.pin.key} ["
                    ):
                        proposed_occ = occurrence
                        proposed_candidate = candidate
                        break
                if proposed_occ is not None:
                    break
            if proposed_occ is None:
                continue
            others = [
                occurrence
                for occurrence in duplicate.occurrences
                if occurrence is not proposed_occ
            ]
            if not others:
                continue
            dep = duplicate.name or (
                proposed_candidate.pin.dep if proposed_candidate else "package"
            )
            old_occ = min(others, key=lambda item: len(item.path))
            old_version = _node_version_label(
                result, old_occ.node.identifier, old_occ.node.identifier
            )
            header = f"{repo}: keep {dep} {old_version}"
            if header not in lines:
                lines.append(header)
            proposed_path = " → ".join(_path_nodes(result, proposed_occ.path))
            lines.append(f"  proposed: {proposed_path}")
            for occurrence in others:
                pinned_path = " → ".join(_path_nodes(result, occurrence.path))
                lines.append(f"  pinned:   {pinned_path}")
                parent = _parent_name(result, occurrence.path)
                target = (
                    _target_label(proposed_candidate)
                    if proposed_candidate is not None
                    else proposed_occ.node.identifier
                )
                if parent is not None:
                    lines.append(
                        f"  needs:    {_article(parent)} {parent} release with {dep} {target}"
                    )
                else:
                    lines.append(
                        f"  needs:    one {dep} version in {root_rel.get(rel, repo)}"
                    )
    return lines


def _copy_tracked_files(source: Path, dest: Path, *, full: bool) -> None:
    result = run("git", "-C", str(source), "ls-files", "-z")
    for rel in result.stdout.split("\0"):
        if not rel:
            continue
        src = source / rel
        if not src.exists() and not src.is_symlink():
            continue
        if not full:
            name = Path(rel).name
            if not (
                name in {"build.zig", "justfile"}
                or name == "build.zig.zon"
                or name == "build.zig.zon.nix"
            ):
                continue
        dst = dest / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.is_symlink():
            os.symlink(os.readlink(src), dst)
        else:
            shutil.copy2(src, dst)


class ZigPool:
    """One private package directory and one fetcher per zig executable."""

    def __init__(self, pkg_dir: Path, zig: str | None, scratch_root: Path) -> None:
        self.pkg_dir = pkg_dir
        self.zig = zig
        self.scratch_root = scratch_root
        self.fetchers: dict[str, ZigFetcher] = {}
        self.counter = 0

    def executable_for(self, repo_path: Path) -> str:
        if self.zig:
            return self.zig
        configured = os.environ.get("ZIG")
        if configured:
            return configured
        found = shutil.which("zig")
        if found is not None:
            return found
        wrapper = self.scratch_root / f"zig-{repo_path.name}.sh"
        if not wrapper.exists():
            wrapper.write_text(
                "#!/bin/sh\n"
                f'exec nix develop {shlex.quote(str(repo_path))} --command zig "$@"\n'
            )
            wrapper.chmod(0o755)
        return str(wrapper)

    def fetcher_for(self, repo_path: Path) -> ZigFetcher:
        executable = self.executable_for(repo_path)
        fetcher = self.fetchers.get(executable)
        if fetcher is None:
            self.counter += 1
            fetcher = ZigFetcher(
                self.pkg_dir,
                executable,
                scratch_root=self.scratch_root / f"zig-{self.counter}",
            )
            self.fetchers[executable] = fetcher
        return fetcher

    def close(self) -> None:
        for fetcher in self.fetchers.values():
            fetcher.close()
        self.fetchers.clear()


def zig_fetch_save(
    manifest_path: Path,
    key: str,
    url: str,
    fetcher: ZigFetcher,
) -> None:
    executable = fetcher._zig()
    env = os.environ.copy()
    env["ZIG_LOCAL_CACHE_DIR"] = str(fetcher.local_cache)
    env["ZIG_GLOBAL_CACHE_DIR"] = str(fetcher.global_cache)
    env["ZIG_LOCAL_PKG_DIR"] = str(fetcher.pkg_dir)
    result = subprocess.run(
        [executable, "fetch", f"--save={key}", url],
        cwd=manifest_path.parent,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip().splitlines()
        tail = detail[-1] if detail else f"exit {result.returncode}"
        raise UpdateError(f"zig fetch --save={key} failed for {url}: {tail}")
    if url not in manifest_path.read_text():
        raise UpdateError(
            f"zig fetch --save={key} did not write {url} into {manifest_path}"
        )


def run_zon2nix(temp_repo: Path, source_repo: Path) -> None:
    result = subprocess.run(
        [
            "nix",
            "develop",
            str(source_repo),
            "--command",
            "just",
            "zon2nix",
        ],
        cwd=temp_repo,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise UpdateError(f"{source_repo.name}: just zon2nix failed:\n{detail}")


def run_nix_hash(temp_repo: Path, source_repo: Path) -> str:
    result = subprocess.run(
        [
            "nix",
            "develop",
            str(source_repo),
            "--command",
            "just",
            "nix-hash",
        ],
        cwd=temp_repo,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise UpdateError(f"{source_repo.name}: just nix-hash failed:\n{detail}")
    lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    value = lines[-1] if lines else ""
    if re.fullmatch(r"sha256-[A-Za-z0-9+/]+=*", value) is None:
        raise UpdateError(
            f"{source_repo.name}: just nix-hash printed {value!r}, not a sha256 hash"
        )
    return value


def replace_zig_packages_hash(text: str, new_hash: str) -> str:
    calls = list(ZIG_PACKAGES_CALL.finditer(text))
    if len(calls) != 1:
        raise UpdateError(
            f"nix/package.nix: expected one zigPackages call, found {len(calls)}"
        )
    open_index = calls[0].end() - 1
    depth = 0
    close_index = -1
    index = open_index
    in_string = False
    in_block_comment = False
    while index < len(text):
        char = text[index]
        following = text[index + 1] if index + 1 < len(text) else ""
        if in_block_comment:
            if char == "*" and following == "/":
                in_block_comment = False
                index += 2
                continue
            index += 1
            continue
        if in_string:
            if char == "\\":
                index += 2
                continue
            if char == '"':
                in_string = False
            index += 1
            continue
        if char == "#":
            newline = text.find("\n", index)
            index = len(text) if newline == -1 else newline + 1
            continue
        if char == "/" and following == "*":
            in_block_comment = True
            index += 2
            continue
        if char == '"':
            in_string = True
            index += 1
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                close_index = index
                break
        index += 1
    if close_index == -1:
        raise UpdateError("nix/package.nix: unterminated zigPackages call")
    block = text[open_index : close_index + 1]
    hashes = list(re.finditer(r'\bhash\s*=\s*"([^"]*)"', block))
    if len(hashes) != 1:
        raise UpdateError(
            "nix/package.nix: expected one hash in the zigPackages call, "
            f"found {len(hashes)}"
        )
    start = open_index + hashes[0].start(1)
    end = open_index + hashes[0].end(1)
    return text[:start] + new_hash + text[end:]


def _write_changes(temp_repo: Path, source_repo: Path) -> dict[str, bytes]:
    changes: dict[str, bytes] = {}
    manifests = sorted(temp_repo.rglob("build.zig.zon"))
    for temp_path in manifests:
        rel = temp_path.relative_to(temp_repo).as_posix()
        source_path = source_repo / rel
        if not source_path.exists():
            continue
        new = temp_path.read_bytes()
        if new != source_path.read_bytes():
            changes[rel] = new
    return changes


def simulate_repo(
    repo: str,
    repo_path: Path,
    roots: list[RootSpec],
    candidates: list[Candidate],
    *,
    apply: bool,
    pool: ZigPool,
    zon2nix_fn: Callable[[Path, Path], None],
    nix_hash_fn: Callable[[Path, Path], str],
) -> Simulation:
    temp_parent = tempfile.TemporaryDirectory(prefix=f"baskingspot-deps-{repo}-")
    try:
        temp_root = Path(temp_parent.name)
        temp_repo = temp_root / repo_path.name
        has_zon2nix = (repo_path / "build.zig.zon.nix").is_file()
        package_nix = repo_path / "nix" / "package.nix"
        has_nix_packages = (
            package_nix.is_file()
            and ZIG_PACKAGES_CALL.search(package_nix.read_text()) is not None
        )
        _copy_tracked_files(
            repo_path,
            temp_repo,
            full=apply and (has_zon2nix or has_nix_packages),
        )
        fetcher = pool.fetcher_for(repo_path)
        for candidate in sorted(
            candidates, key=lambda item: (item.pin.rel_path, item.pin.key)
        ):
            manifest = temp_repo / candidate.pin.rel_path
            zig_fetch_save(manifest, candidate.pin.key, candidate.url, fetcher)

        store = PackageStore([pool.pkg_dir], fetch=fetcher, offline=False)
        walker = GraphWalker(store)
        temp_roots = [
            (temp_repo / spec.path.relative_to(repo_path), spec.label) for spec in roots
        ]
        proposed = [walker.walk(path, label) for path, label in temp_roots]
        if all(result.ok for result in proposed):
            changes = _write_changes(temp_repo, repo_path)
            if apply and has_zon2nix:
                zon2nix_fn(temp_repo, repo_path)
                nix_path = temp_repo / "build.zig.zon.nix"
                first = nix_path.read_bytes()
                zon2nix_fn(temp_repo, repo_path)
                second = nix_path.read_bytes()
                if first != second:
                    raise UpdateError(f"{repo}: just zon2nix did not settle")
                source_nix = repo_path / "build.zig.zon.nix"
                if first != source_nix.read_bytes():
                    changes["build.zig.zon.nix"] = first
            if apply and has_nix_packages:
                first_hash = nix_hash_fn(temp_repo, repo_path)
                second_hash = nix_hash_fn(temp_repo, repo_path)
                if first_hash != second_hash:
                    raise UpdateError(f"{repo}: just nix-hash did not settle")
                temp_package = temp_repo / "nix" / "package.nix"
                source_package = repo_path / "nix" / "package.nix"
                updated = replace_zig_packages_hash(
                    temp_package.read_text(), first_hash
                )
                temp_package.write_text(updated)
                if updated.encode() != source_package.read_bytes():
                    changes["nix/package.nix"] = updated.encode()
            return Simulation(
                repo, "available", changes=changes, lines=_candidate_rows(candidates)
            )

        baseline = [walker.walk(spec.path, spec.label) for spec in roots]
        if any(not result.ok for result in baseline):
            errors = [f"{repo}: current graph is not clean"]
            for result in baseline:
                if not result.ok:
                    errors.extend(format_result(result))
            return Simulation(repo, "error", errors=errors)
        if any(result.errors for result in proposed):
            errors = []
            for result in proposed:
                if result.errors:
                    errors.extend(format_result(result))
            return Simulation(repo, "error", errors=errors)
        blocked = _format_blocked(
            repo, roots, repo_path, temp_repo, candidates, proposed
        )
        return Simulation(repo, "blocked", lines=blocked, errors=[])
    except ZigGraphError as exc:
        return Simulation(repo, "error", errors=[f"{repo}: {exc}"])
    finally:
        temp_parent.cleanup()


def _check_dirty(repos: list[tuple[str, Path]]) -> None:
    dirty_repos = sorted(name for name, path in repos if dirty(path))
    if dirty_repos:
        raise UpdateError(
            "uncommitted changes in: "
            + ", ".join(dirty_repos)
            + ". Commit or stash them first."
        )


def run_check(args: argparse.Namespace) -> int:
    """Walk every tracked root graph under --root and report splits, read-only."""
    try:
        discovery = discover_roots(args.root)
    except ZigGraphError as exc:
        sys.exit(str(exc))
    if not discovery.roots:
        sys.exit(f"no tracked build.zig.zon under {args.root}")

    temp_dir: tempfile.TemporaryDirectory[str] | None = None
    fetcher: ZigFetcher | None = None
    try:
        if args.pkg_dir is None:
            temp_dir = tempfile.TemporaryDirectory(prefix="baskingspot-deps-check-")
            pkg_dir = Path(temp_dir.name) / "pkg"
        else:
            pkg_dir = args.pkg_dir.resolve()
        if not args.offline:
            zig = args.zig or os.environ.get("ZIG") or "zig"
            fetcher = ZigFetcher(pkg_dir, zig)
        store = PackageStore([pkg_dir], fetch=fetcher, offline=args.offline)
        walker = GraphWalker(store)
        exit_code = 0
        for spec in discovery.roots:
            result = walker.walk(spec.path, spec.label)
            if not result.ok:
                exit_code = 1
            for line in format_result(result):
                print(line)
        excluded = format_discovery(discovery)
        if excluded:
            print()
            for line in excluded:
                print(line)
        return exit_code
    finally:
        if fetcher is not None:
            fetcher.close()
        if temp_dir is not None:
            temp_dir.cleanup()


def run_update(
    args: argparse.Namespace,
    *,
    remotes_fn: Callable[[str], dict[str, str]] | None = None,
    run_zon2nix_fn: Callable[[Path, Path], None] | None = None,
    run_nix_hash_fn: Callable[[Path, Path], str] | None = None,
    pkg_dir: Path | None = None,
) -> int:
    remotes_impl = remotes_fn or remotes
    zon2nix_impl = run_zon2nix_fn or run_zon2nix
    nix_hash_impl = run_nix_hash_fn or run_nix_hash
    try:
        return _run_update_impl(
            args, remotes_impl, zon2nix_impl, nix_hash_impl, pkg_dir
        )
    except UpdateError as exc:
        print(str(exc), file=sys.stderr)
        return 1


def _run_update_impl(
    args: argparse.Namespace,
    remotes_fn: Callable[[str], dict[str, str]],
    zon2nix_fn: Callable[[Path, Path], None],
    nix_hash_fn: Callable[[Path, Path], str],
    pkg_dir: Path | None,
) -> int:
    root = args.root
    roots, excluded, all_roots = resolve_roots(root, args.repo, args.dep)
    pins = build_pins(root, roots)
    wanted_deps = set(args.dep or [])
    if wanted_deps:
        pins = [pin for pin in pins if pin.dep in wanted_deps]
    selected_roots = roots

    repo_paths: dict[str, Path] = {}
    for spec in selected_roots:
        repo_paths.setdefault(spec.repo, repo_path_for(root, spec.repo))
    if args.apply:
        if args.repo:
            dirty_targets = [(name, repo_paths[name]) for name in sorted(repo_paths)]
        else:
            pin_repos = sorted({pin.repo for pin in pins})
            dirty_targets = [
                (name, repo_paths[name]) for name in pin_repos if name in repo_paths
            ]
        _check_dirty(dirty_targets)

    latest_cache: dict[str, Release | None] = {}
    ref_cache: dict[str, RefTarget] = {}

    def latest_for(dep: str) -> Release | None:
        if dep not in latest_cache:
            latest_cache[dep] = resolve_latest(dep, remotes_fn)
        return latest_cache[dep]

    def ref_for(dep: str) -> RefTarget:
        if dep not in ref_cache:
            assert args.ref is not None
            ref_cache[dep] = resolve_ref(dep, args.ref, remotes_fn)
        return ref_cache[dep]

    planned_by_repo: dict[str, list[Planned]] = {}
    for pin in sorted(
        pins, key=lambda item: (item.repo, item.dep, item.root_label, item.key)
    ):
        named = pin.dep in wanted_deps
        explicit = ref_for(pin.dep) if args.ref else None
        if explicit is None:
            latest = latest_for(pin.dep)
        else:
            latest = None
        planned = plan_pin(pin, latest=latest, named=named, explicit=explicit)
        planned_by_repo.setdefault(pin.repo, []).append(planned)

    candidate_repos: dict[str, list[Candidate]] = {}
    for repo, items in planned_by_repo.items():
        candidates = [item.candidate for item in items if item.candidate is not None]
        if candidates:
            candidate_repos[repo] = candidates

    temp_pkg: tempfile.TemporaryDirectory[str] | None = None
    scratch: tempfile.TemporaryDirectory[str] | None = None
    pool: ZigPool | None = None
    sims: dict[str, Simulation] = {}
    try:
        if candidate_repos:
            if pkg_dir is None:
                temp_pkg = tempfile.TemporaryDirectory(prefix="baskingspot-deps-pkg-")
                actual_pkg = Path(temp_pkg.name) / "pkg"
            else:
                actual_pkg = pkg_dir
            scratch = tempfile.TemporaryDirectory(prefix="baskingspot-deps-zig-")
            pool = ZigPool(actual_pkg, args.zig, Path(scratch.name))
        for repo in sorted(candidate_repos):
            repo_path = repo_paths[repo]
            repo_roots = [spec for spec in all_roots if spec.repo == repo]
            assert pool is not None
            sims[repo] = simulate_repo(
                repo,
                repo_path,
                repo_roots,
                candidate_repos[repo],
                apply=args.apply,
                pool=pool,
                zon2nix_fn=zon2nix_fn,
                nix_hash_fn=nix_hash_fn,
            )
    finally:
        if pool is not None:
            pool.close()
        if scratch is not None:
            scratch.cleanup()
        if temp_pkg is not None:
            temp_pkg.cleanup()

    errors: list[str] = []
    for sim in sims.values():
        if sim.status == "error":
            errors.extend(sim.errors)
    if errors:
        for line in errors:
            print(line, file=sys.stderr)
        return 1

    if args.apply:
        changed_repos = sorted(
            repo for repo, sim in sims.items() if sim.status == "available"
        )
        if changed_repos:
            _check_dirty([(repo, repo_paths[repo]) for repo in changed_repos])
            for repo in changed_repos:
                sim = sims[repo]
                for rel, content in sorted(sim.changes.items()):
                    (repo_paths[repo] / rel).write_bytes(content)
        for repo in sorted(set(planned_by_repo) | set(repo_paths)):
            sim = sims.get(repo)
            if sim is not None and sim.status == "blocked":
                for line in sim.lines:
                    print(line)
                continue
            items = planned_by_repo.get(repo, [])
            if sim is not None and sim.status == "available":
                for line in sim.lines:
                    print(f"{repo}: {line}")
            elif not any(item.status == "held" for item in items):
                print(f"{repo}: up to date")
            for line in _aggregate_rows(items, "held"):
                print(f"{repo}: held {line}")
        return 0

    counts = {
        "current": 0,
        "available": 0,
        "tool": 0,
        "blocked": 0,
        "frozen": 0,
        "held": 0,
    }
    for repo in sorted(planned_by_repo):
        items = planned_by_repo[repo]
        sim = sims.get(repo)
        if sim is not None and sim.status == "blocked":
            counts["blocked"] += len(candidate_repos[repo])
            for item in items:
                counts[item.status] += 1
            for line in sim.lines:
                print(line)
            continue
        rows_by_status: dict[str, list[str]] = {}
        for status in ("current", "available", "tool", "frozen", "held"):
            if status == "available" and sim is not None and sim.status == "available":
                count = len(candidate_repos[repo])
                if count:
                    rows_by_status[status] = _candidate_rows(candidate_repos[repo])
                continue
            if status == "available":
                continue
            rows = _aggregate_rows(items, status)
            if rows:
                rows_by_status[status] = rows
            counts[status] += sum(1 for item in items if item.status == status)
        if sim is not None and sim.status == "available":
            counts["available"] += len(candidate_repos[repo])
        if not rows_by_status:
            continue
        print(f"{repo}:")
        for status in ("current", "available", "tool", "frozen", "held"):
            if status in rows_by_status:
                label = "available (tool)" if status == "tool" else status
                print(f"  {label}: {'; '.join(rows_by_status[status])}")
    print(
        "summary: "
        f"{counts['current']} current, {counts['available']} available, "
        f"{counts['tool']} tool releases, {counts['blocked']} blocked, "
        f"{counts['frozen']} frozen, {counts['held']} held"
    )
    if counts["tool"]:
        print("tool releases are not updated automatically; pass --dep NAME --apply")
    excluded_lines = format_discovery(Discovery(roots=[], excluded=excluded))
    if excluded_lines:
        print()
        for line in excluded_lines:
            print(line)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--root", type=Path, default=Path.home() / "code" / "baskingspot"
    )
    parser.add_argument(
        "--repo",
        action="append",
        help="Limit to one repo checkout by name. Repeatable.",
    )
    parser.add_argument(
        "--dep", action="append", help="Limit to a dependency. Repeatable."
    )
    parser.add_argument(
        "--ref",
        help="Explicit promotion ref for the named --dep dependency. Requires --dep.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Prepare the selected repos and write changed files. No commit or push.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview only. The default is already a preview.",
    )
    parser.add_argument("--commit", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--push", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument(
        "--check",
        action="store_true",
        help="Walk every tracked root graph under --root and report splits. No writes.",
    )
    parser.add_argument(
        "--pkg-dir",
        type=Path,
        help="Use this package directory for --check instead of a temporary one.",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Do not fetch missing packages in --check mode.",
    )
    parser.add_argument(
        "--zig",
        help="The zig executable to use. Defaults to PATH or $ZIG.",
    )
    args = parser.parse_args(argv)

    if args.check and (
        args.dry_run
        or args.ref
        or args.dep
        or args.repo
        or args.apply
        or args.commit
        or args.push
    ):
        sys.exit(
            "--check is read-only and does not combine with "
            "--dry-run, --repo, --dep, --ref, --apply, --commit, or --push"
        )
    if args.commit or args.push:
        sys.exit(
            "--commit and --push were removed; --apply edits files only. "
            "Review the diff and commit yourself."
        )
    if args.ref and not args.dep:
        sys.exit("--ref requires a named dependency: pass --dep NAME")
    if args.apply and args.dry_run:
        sys.exit("--apply and --dry-run cannot be combined")
    args.root = args.root.resolve()
    if not args.root.is_dir():
        sys.exit(f"{args.root} is not a directory")
    if args.check:
        return run_check(args)
    if args.apply and not args.repo and not args.dep:
        is_single_repo = (args.root / ".git").exists() and (
            args.root / "build.zig.zon"
        ).is_file()
        if not is_single_repo:
            sys.exit("--apply needs --repo NAME or --dep NAME")
    return run_update(args)


if __name__ == "__main__":
    sys.exit(main())
