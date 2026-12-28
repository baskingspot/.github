#!/usr/bin/env python3
"""Read-only Zig 0.17.1 package graph inspection for update-deps.py --check.

A root build.zig.zon is walked through the packages Zig would fetch for a
consumer: every eager dependency, plus the lazy dependencies that a public
option exposes. Each URL dependency is read from the package directory under
the exact hash in the parent manifest, never from a sibling checkout. Local
paths are followed locally. An archive without a manifest is a leaf.

The check requires one package content hash per package fingerprint in one
root's reachable graph. Two different hashes under one fingerprint are a
split, whether the versions match or not. Two independent roots may use
different versions.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from collections import deque
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Self

SKIP_DIRS = {"zig-pkg", "zig-out", ".zig-cache", ".git", "node_modules", "worktrees"}

# Public options that make a lazy dependency part of a consumer's graph.
# Zig 0.17.1 cannot report option-dependent imports, so each known case is
# listed here with its reason. A package with no fingerprint matches by name;
# a package with a fingerprint must match the identity exactly.
GRPC_FINGERPRINT = 0x2B44E58CB7E473B7


@dataclass(frozen=True)
class PublicOptional:
    fingerprint: int
    name: str
    dependency: str
    reason: str

    def applies(self, manifest: Manifest) -> bool:
        if manifest.fingerprint is not None:
            return manifest.fingerprint == self.fingerprint
        return manifest.name == self.name


PUBLIC_OPTIONAL = (
    PublicOptional(
        fingerprint=GRPC_FINGERPRINT,
        name="grpc",
        dependency="tls",
        reason="-Dtls=true exposes the public grpc_tls module",
    ),
)


class ZigGraphError(Exception):
    """A graph input that cannot be read or trusted."""


class ManifestError(ZigGraphError):
    """A build.zig.zon cannot be parsed or is missing a required field."""


class FetchError(ZigGraphError):
    """A package could not be fetched or did not match its declared hash."""


@dataclass(frozen=True)
class _Token:
    kind: str
    value: str
    pos: int


def _decode_escape(text: str, i: int) -> tuple[str, int]:
    """Decode one Zig string escape after the backslash at *i*."""
    if i >= len(text):
        raise ManifestError("unterminated string escape")
    esc = text[i]
    simple = {
        "n": "\n",
        "r": "\r",
        "t": "\t",
        "\\": "\\",
        '"': '"',
        "'": "'",
    }
    if esc in simple:
        return simple[esc], i + 1
    if esc == "x":
        digits = text[i + 1 : i + 3]
        if len(digits) != 2 or not re.fullmatch(r"[0-9a-fA-F]{2}", digits):
            raise ManifestError(f"invalid \\x escape at {i}")
        return chr(int(digits, 16)), i + 3
    if esc == "u" and i + 1 < len(text) and text[i + 1] == "{":
        end = text.find("}", i + 2)
        if end == -1:
            raise ManifestError(f"unterminated \\u escape at {i}")
        digits = text[i + 2 : end]
        if not digits or not re.fullmatch(r"[0-9a-fA-F]+", digits):
            raise ManifestError(f"invalid \\u escape at {i}")
        return chr(int(digits, 16)), end + 1
    raise ManifestError(f"invalid string escape \\{esc} at {i}")


def _tokenize(text: str) -> list[_Token]:
    tokens: list[_Token] = []
    i = 0
    n = len(text)
    while i < n:
        c = text[i]
        if c.isspace():
            i += 1
            continue
        if text.startswith("//", i):
            end = text.find("\n", i + 2)
            i = n if end == -1 else end + 1
            continue
        if c == '"' or (c == "@" and i + 1 < n and text[i + 1] == '"'):
            start = i
            kind = "string"
            if c == "@":
                kind = "ident"
                i += 1
            i += 1
            out: list[str] = []
            while i < n:
                ch = text[i]
                if ch == '"':
                    i += 1
                    break
                if ch == "\\":
                    decoded, i = _decode_escape(text, i + 1)
                    out.append(decoded)
                    continue
                out.append(ch)
                i += 1
            else:
                raise ManifestError(f"unterminated string at {start}")
            tokens.append(_Token(kind, "".join(out), start))
            continue
        if text.startswith("\\\\", i):
            # Zig multiline string. Manifests do not use them for fields this
            # checker reads, but other fields can carry them.
            start = i
            lines: list[str] = []
            while i < n and text.startswith("\\\\", i):
                end = text.find("\n", i)
                if end == -1:
                    lines.append(text[i + 2 :])
                    i = n
                else:
                    lines.append(text[i + 2 : end])
                    i = end + 1
            tokens.append(_Token("string", "\n".join(lines), start))
            continue
        if c.isdigit() or (c == "-" and i + 1 < n and text[i + 1].isdigit()):
            start = i
            i += 1
            while i < n and (text[i].isalnum() or text[i] in "._+-"):
                i += 1
            tokens.append(_Token("number", text[start:i], start))
            continue
        if c.isalpha() or c == "_":
            start = i
            i += 1
            while i < n and (text[i].isalnum() or text[i] == "_"):
                i += 1
            tokens.append(_Token("ident", text[start:i], start))
            continue
        if c in "{}.,=()[]":
            tokens.append(_Token("punct", c, i))
            i += 1
            continue
        raise ManifestError(f"unexpected character {c!r} at {i}")
    tokens.append(_Token("eof", "", n))
    return tokens


def _parse_number(text: str) -> int | float:
    cleaned = text.replace("_", "")
    sign = 1
    body = cleaned
    if body.startswith("-"):
        sign = -1
        body = body[1:]
    if body.startswith(("0x", "0X")):
        return sign * int(body, 16)
    if body.startswith(("0o", "0O")):
        return sign * int(body, 8)
    if body.startswith(("0b", "0B")):
        return sign * int(body, 2)
    if any(ch in body for ch in ".eE"):
        return float(cleaned)
    return int(cleaned)


class _ZonParser:
    def __init__(self, tokens: list[_Token]) -> None:
        self.tokens = tokens
        self.i = 0

    def peek(self, offset: int = 0) -> _Token:
        index = min(self.i + offset, len(self.tokens) - 1)
        return self.tokens[index]

    def take(self) -> _Token:
        token = self.peek()
        if token.kind != "eof":
            self.i += 1
        return token

    def expect(self, kind: str, value: str | None = None) -> _Token:
        token = self.take()
        if token.kind != kind or (value is not None and token.value != value):
            want = repr(value) if value is not None else kind
            raise ManifestError(
                f"expected {want} at {token.pos}, found {token.value!r}"
            )
        return token

    def parse(self) -> object:
        value = self.parse_value()
        if self.peek().kind != "eof":
            token = self.peek()
            raise ManifestError(f"unexpected token {token.value!r} at {token.pos}")
        return value

    def parse_value(self) -> object:
        token = self.take()
        if token.kind == "punct" and token.value == ".":
            nxt = self.peek()
            if nxt.kind == "punct" and nxt.value == "{":
                self.take()
                return self.parse_container()
            if nxt.kind == "ident":
                self.take()
                return nxt.value
            raise ManifestError(f"expected '{{' or identifier after '.' at {token.pos}")
        if token.kind == "punct" and token.value == "{":
            return self.parse_container()
        if token.kind == "string":
            return token.value
        if token.kind == "number":
            return _parse_number(token.value)
        if token.kind == "ident":
            if token.value == "true":
                return True
            if token.value == "false":
                return False
            if token.value == "null":
                return None
            return token.value
        raise ManifestError(f"unexpected token {token.value!r} at {token.pos}")

    def parse_container(self) -> dict[str, object] | list[object]:
        if self.peek().kind == "punct" and self.peek().value == "}":
            self.take()
            return {}
        is_struct = (
            self.peek().kind == "punct"
            and self.peek().value == "."
            and self.peek(1).kind == "ident"
            and self.peek(2).kind == "punct"
            and self.peek(2).value == "="
        )
        if is_struct:
            result: dict[str, object] = {}
            while not (self.peek().kind == "punct" and self.peek().value == "}"):
                self.expect("punct", ".")
                key = self.expect("ident").value
                self.expect("punct", "=")
                result[key] = self.parse_value()
                if self.peek().kind == "punct" and self.peek().value == ",":
                    self.take()
            self.take()
            return result
        values: list[object] = []
        while not (self.peek().kind == "punct" and self.peek().value == "}"):
            values.append(self.parse_value())
            if self.peek().kind == "punct" and self.peek().value == ",":
                self.take()
        self.take()
        return values


def parse_zon(text: str) -> object:
    return _ZonParser(_tokenize(text)).parse()


@dataclass(frozen=True)
class Dependency:
    key: str
    url: str | None = None
    hash: str | None = None
    path: str | None = None
    lazy: bool = False


@dataclass(frozen=True)
class Manifest:
    source: Path
    name: str | None
    version: str | None
    fingerprint: int | None
    dependencies: dict[str, Dependency]


def parse_manifest_text(text: str, source: Path) -> Manifest:
    try:
        data = parse_zon(text)
    except ManifestError as exc:
        raise ManifestError(f"{source}: {exc}") from exc
    if not isinstance(data, dict):
        raise ManifestError(f"{source}: top-level value is not a struct")

    name_value = data.get("name")
    name = name_value if isinstance(name_value, str) else None
    version_value = data.get("version")
    version = version_value if isinstance(version_value, str) else None
    fingerprint_value = data.get("fingerprint")
    fingerprint: int | None = None
    if isinstance(fingerprint_value, int):
        fingerprint = fingerprint_value
    elif isinstance(fingerprint_value, str):
        try:
            fingerprint = int(fingerprint_value, 0)
        except ValueError as exc:
            raise ManifestError(
                f"{source}: invalid fingerprint {fingerprint_value!r}"
            ) from exc
    elif fingerprint_value is not None:
        raise ManifestError(f"{source}: invalid fingerprint {fingerprint_value!r}")

    deps_value = data.get("dependencies", {})
    if not isinstance(deps_value, dict):
        raise ManifestError(f"{source}: .dependencies is not a struct")

    dependencies: dict[str, Dependency] = {}
    for dep_name, raw in deps_value.items():
        if not isinstance(raw, dict):
            raise ManifestError(f"{source}: dependency {dep_name!r} is not a struct")
        url = raw.get("url")
        path = raw.get("path")
        hash_value = raw.get("hash")
        lazy_value = raw.get("lazy", False)
        for field_name, value in (("url", url), ("path", path), ("hash", hash_value)):
            if value is not None and not isinstance(value, str):
                raise ManifestError(
                    f"{source}: dependency {dep_name!r} field {field_name!r} is not a string"
                )
        if not isinstance(lazy_value, bool):
            raise ManifestError(
                f"{source}: dependency {dep_name!r} field 'lazy' is not a bool"
            )
        if url is not None and path is not None:
            raise ManifestError(
                f"{source}: dependency {dep_name!r} has both url and path"
            )
        if url is None and path is None:
            raise ManifestError(
                f"{source}: dependency {dep_name!r} has neither url nor path"
            )
        if path is not None and hash_value is not None:
            raise ManifestError(f"{source}: path dependency {dep_name!r} has a hash")
        if url is not None and not url:
            raise ManifestError(f"{source}: dependency {dep_name!r} has an empty url")
        if path is not None and not path:
            raise ManifestError(f"{source}: dependency {dep_name!r} has an empty path")
        if url is not None and (hash_value is None or not hash_value):
            raise ManifestError(
                f"{source}: dependency {dep_name!r} has a url but no hash"
            )
        dependencies[dep_name] = Dependency(
            key=dep_name,
            url=url,
            hash=hash_value,
            path=path,
            lazy=lazy_value,
        )
    return Manifest(
        source=source,
        name=name,
        version=version,
        fingerprint=fingerprint,
        dependencies=dependencies,
    )


def parse_manifest(path: Path) -> Manifest:
    try:
        text = path.read_text()
    except OSError as exc:
        raise ManifestError(f"cannot read {path}: {exc}") from exc
    return parse_manifest_text(text, path)


@dataclass(frozen=True)
class ActiveDependency:
    name: str
    dependency: Dependency
    reason: str | None = None


def active_dependencies(manifest: Manifest) -> Iterator[ActiveDependency]:
    optional = {
        spec.dependency: spec.reason
        for spec in PUBLIC_OPTIONAL
        if spec.applies(manifest)
    }
    for key in sorted(manifest.dependencies):
        dep = manifest.dependencies[key]
        if not dep.lazy:
            yield ActiveDependency(key, dep)
        elif key in optional:
            yield ActiveDependency(key, dep, optional[key])


FetchFunc = Callable[[str, str], Path]


@dataclass
class PackageStore:
    """Package directories searched by exact hash, with optional fetching."""

    package_dirs: Sequence[Path]
    fetch: FetchFunc | None = None
    offline: bool = False
    fetched: dict[str, Path] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.package_dirs = [Path(d) for d in self.package_dirs]

    def find(self, hash_value: str) -> Path | None:
        for package_dir in self.package_dirs:
            candidate = package_dir / hash_value
            if candidate.is_dir():
                return candidate
        return None

    def ensure(self, url: str, hash_value: str) -> Path:
        found = self.find(hash_value)
        if found is not None:
            return found
        if self.offline or self.fetch is None:
            dirs = ", ".join(str(d) for d in self.package_dirs) or "(none)"
            raise ZigGraphError(
                f"package {hash_value} is not in {dirs} and fetching is disabled"
            )
        try:
            package_path = Path(self.fetch(url, hash_value))
        except ZigGraphError:
            raise
        except Exception as exc:
            raise FetchError(f"fetching {url} for {hash_value} failed: {exc}") from exc
        if not package_path.is_dir():
            raise FetchError(
                f"fetching {url} did not produce package directory {hash_value}"
            )
        self.fetched[hash_value] = package_path
        return package_path


SCRATCH_BUILD_ZIG = """const std = @import("std");

pub fn build(b: *std.Build) void {
    _ = b;
}
"""

SCRATCH_ZON = """.{
    .name = .scratch,
    .version = "0.0.0",
    .fingerprint = 0x90455a7728c5adaa,
    .dependencies = .{},
    .paths = .{ "build.zig", "build.zig.zon" },
}
"""


@dataclass
class ZigFetcher:
    """Fetch one package into a package directory using private Zig caches."""

    pkg_dir: Path
    zig: str
    scratch_root: Path | None = None
    _temp: tempfile.TemporaryDirectory[str] | None = field(
        default=None, init=False, repr=False
    )
    local_cache: Path = field(init=False)
    global_cache: Path = field(init=False)
    projects: Path = field(init=False)
    counter: int = field(default=0, init=False)

    def __post_init__(self) -> None:
        self.pkg_dir = Path(self.pkg_dir)
        if self.scratch_root is None:
            self._temp = tempfile.TemporaryDirectory(prefix="baskingspot-zig-graph-")
            self.scratch_root = Path(self._temp.name)
        else:
            self.scratch_root = Path(self.scratch_root)
        self.local_cache = self.scratch_root / "local-cache"
        self.global_cache = self.scratch_root / "global-cache"
        self.projects = self.scratch_root / "projects"
        for directory in (
            self.local_cache,
            self.global_cache,
            self.projects,
            self.pkg_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)

    def close(self) -> None:
        if self._temp is not None:
            self._temp.cleanup()
            self._temp = None

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _zig(self) -> str:
        if os.path.sep in self.zig:
            if Path(self.zig).is_file():
                return self.zig
        else:
            found = shutil.which(self.zig)
            if found is not None:
                return found
        raise FetchError(
            f"zig executable {self.zig!r} not found; pass --zig or use the dev shell"
        )

    def __call__(self, url: str, expected_hash: str) -> Path:
        zig = self._zig()
        self.counter += 1
        project = self.projects / f"fetch-{self.counter}"
        project.mkdir(parents=True)
        (project / "build.zig").write_text(SCRATCH_BUILD_ZIG)
        (project / "build.zig.zon").write_text(SCRATCH_ZON)
        env = os.environ.copy()
        env["ZIG_LOCAL_CACHE_DIR"] = str(self.local_cache)
        env["ZIG_GLOBAL_CACHE_DIR"] = str(self.global_cache)
        env["ZIG_LOCAL_PKG_DIR"] = str(self.pkg_dir)
        try:
            result = subprocess.run(
                [
                    zig,
                    "fetch",
                    "--save=pkg",
                    "--pkg-dir",
                    str(self.pkg_dir),
                    url,
                ],
                cwd=project,
                env=env,
                capture_output=True,
                text=True,
                check=False,
                timeout=300,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise FetchError(f"running zig fetch for {url}: {exc}") from exc
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip().splitlines()
            tail = detail[-1] if detail else f"exit {result.returncode}"
            raise FetchError(f"zig fetch failed for {url}: {tail}")
        manifest = parse_manifest(project / "build.zig.zon")
        dep = manifest.dependencies.get("pkg")
        actual = None if dep is None else dep.hash
        if actual != expected_hash:
            raise FetchError(
                f"hash mismatch for {url}: manifest expects {expected_hash}, "
                f"URL yields {actual}"
            )
        package_path = self.pkg_dir / expected_hash
        if not package_path.is_dir():
            raise FetchError(
                f"zig fetch for {url} did not create package directory {expected_hash}"
            )
        return package_path


@dataclass(frozen=True)
class RootSpec:
    path: Path
    label: str
    repo: str
    nested: bool


@dataclass(frozen=True)
class ExcludedManifest:
    path: Path
    label: str
    reason: str


@dataclass
class Discovery:
    roots: list[RootSpec]
    excluded: list[ExcludedManifest]


def _tracked_zon_files(repo: Path) -> list[str]:
    result = subprocess.run(
        ["git", "-C", str(repo), "ls-files", "-z"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise ZigGraphError(f"git ls-files failed in {repo}: {result.stderr.strip()}")
    return [
        entry
        for entry in result.stdout.split("\0")
        if entry == "build.zig.zon" or entry.endswith("/build.zig.zon")
    ]


def _nested_exclusion(rel: str) -> str | None:
    parts = tuple(part.lower() for part in Path(rel).parts[:-1])
    joined = "/".join(parts)
    if "docs/slop/results" in joined or ("docs" in parts and "results" in parts):
        return "historical result"
    if "eval" in parts and "runs" in parts:
        return "historical result"
    if any(part in {"fixture", "fixtures", "scaffold"} for part in parts):
        return "fixture or template"
    if len(parts) >= 2 and parts[-2:] == ("src", "new"):
        return "fixture or template"
    if any(part in {"test", "tests", "conformance"} for part in parts):
        return "test or tool"
    if any(
        part in {"bench", "benches", "tools", "examples", "example"} for part in parts
    ):
        return "tool or bench"
    return None


def discover_roots(root: Path) -> Discovery:
    root = root.resolve()
    if not root.is_dir():
        raise ZigGraphError(f"{root} is not a directory")
    repos: list[Path] = []
    for child in sorted(root.iterdir()):
        if not child.is_dir() or child.name in SKIP_DIRS:
            continue
        if child.name == ".github":
            continue
        if (child / ".git").exists():
            repos.append(child)
    # A root checkout can carry another git checkout inside it, as a CI job
    # does when it checks out the checker beside the caller repo. The root is
    # still a repo when it has its own manifest.
    if (root / ".git").exists() and (root / "build.zig.zon").is_file():
        repos.append(root)
    roots: list[RootSpec] = []
    excluded: list[ExcludedManifest] = []
    for repo in repos:
        for rel in sorted(_tracked_zon_files(repo)):
            path = repo / rel
            if path.parent == root:
                label = repo.name
            else:
                label = path.parent.relative_to(root).as_posix()
            if rel == "build.zig.zon":
                roots.append(
                    RootSpec(path=path, label=label, repo=repo.name, nested=False)
                )
                continue
            reason = _nested_exclusion(rel)
            if reason is None:
                roots.append(
                    RootSpec(path=path, label=label, repo=repo.name, nested=True)
                )
            else:
                excluded.append(ExcludedManifest(path=path, label=label, reason=reason))
    roots.sort(key=lambda item: item.label)
    excluded.sort(key=lambda item: item.label)
    return Discovery(roots=roots, excluded=excluded)


@dataclass
class PackageNode:
    key: str
    kind: str  # root, hash, or path
    identifier: str
    manifest: Manifest | None
    package_dir: Path | None
    url: str | None


@dataclass(frozen=True)
class Occurrence:
    node: PackageNode
    path: tuple[str, ...]


@dataclass(frozen=True)
class DuplicateGroup:
    fingerprint: int | None
    name: str | None
    occurrences: tuple[Occurrence, ...]


@dataclass
class GraphResult:
    root: Path
    root_label: str
    nodes: dict[str, PackageNode] = field(default_factory=dict)
    paths: dict[str, tuple[str, ...]] = field(default_factory=dict)
    root_node: PackageNode | None = None
    errors: list[str] = field(default_factory=list)
    duplicates: list[DuplicateGroup] = field(default_factory=list)

    @property
    def hash_nodes(self) -> list[PackageNode]:
        return [node for node in self.nodes.values() if node.kind == "hash"]

    @property
    def local_nodes(self) -> list[PackageNode]:
        return [
            node
            for node in self.nodes.values()
            if node.kind in {"path", "root"} and node is not self.root_node
        ]

    @property
    def ok(self) -> bool:
        return not self.errors and not self.duplicates


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
    except ValueError:
        return False
    return True


class GraphWalker:
    def __init__(self, store: PackageStore) -> None:
        self.store = store

    def _resolve(
        self,
        node: PackageNode,
        active: ActiveDependency,
    ) -> PackageNode:
        dep = active.dependency
        assert node.package_dir is not None
        parent_dir = node.package_dir
        if dep.path is not None:
            if os.path.isabs(dep.path):
                raise ZigGraphError(
                    f"dependency {active.name!r} in {parent_dir}/build.zig.zon has "
                    f"absolute path {dep.path!r}"
                )
            target_dir = (parent_dir / dep.path).resolve()
            if node.kind == "hash" and not _is_within(target_dir, parent_dir.resolve()):
                raise ZigGraphError(
                    f"path dependency {active.name!r} in package {node.identifier} "
                    f"escapes the package directory: {dep.path!r}"
                )
            if not target_dir.is_dir():
                raise ZigGraphError(
                    f"path dependency {active.name!r} in {parent_dir}/build.zig.zon "
                    f"points to a missing directory {target_dir}"
                )
            manifest_path = target_dir / "build.zig.zon"
            if not manifest_path.is_file():
                raise ZigGraphError(
                    f"path dependency {active.name!r} in {parent_dir}/build.zig.zon "
                    f"has no build.zig.zon in {target_dir}"
                )
            manifest = parse_manifest(manifest_path)
            return PackageNode(
                key=f"path:{target_dir}",
                kind="path",
                identifier=f"path:{target_dir}",
                manifest=manifest,
                package_dir=target_dir,
                url=f"path:{dep.path}",
            )

        assert dep.url is not None and dep.hash is not None
        if (
            not dep.hash
            or dep.hash in {".", ".."}
            or any(sep in dep.hash for sep in ("/", "\\", "\0"))
        ):
            raise ZigGraphError(f"invalid package hash {dep.hash!r} for {dep.url}")
        package_dir = self.store.ensure(dep.url, dep.hash)
        manifest_path = package_dir / "build.zig.zon"
        manifest = parse_manifest(manifest_path) if manifest_path.is_file() else None
        return PackageNode(
            key=dep.hash,
            kind="hash",
            identifier=dep.hash,
            manifest=manifest,
            package_dir=package_dir,
            url=dep.url,
        )

    def walk(self, root_manifest: Path, root_label: str | None = None) -> GraphResult:
        root_manifest = root_manifest.resolve()
        label = root_label or root_manifest.parent.name or str(root_manifest)
        result = GraphResult(root=root_manifest, root_label=label)
        try:
            manifest = parse_manifest(root_manifest)
        except ZigGraphError as exc:
            result.errors.append(str(exc))
            return result

        root_dir = root_manifest.parent.resolve()
        root_node = PackageNode(
            key=f"path:{root_dir}",
            kind="root",
            identifier=f"path:{root_dir}",
            manifest=manifest,
            package_dir=root_dir,
            url=None,
        )
        result.root_node = root_node
        result.nodes[root_node.key] = root_node
        result.paths[root_node.key] = (label,)
        queue: deque[tuple[PackageNode, tuple[str, ...]]] = deque(
            [(root_node, (label,))]
        )

        while queue:
            node, node_path = queue.popleft()
            if node.manifest is None:
                continue
            for active in active_dependencies(node.manifest):
                try:
                    child = self._resolve(node, active)
                except ZigGraphError as exc:
                    result.errors.append(f"{' -> '.join(node_path)}: {exc}")
                    continue
                if child.key in result.nodes:
                    continue
                child_path = (*node_path, f"{active.name} [{child.identifier}]")
                result.nodes[child.key] = child
                result.paths[child.key] = child_path
                queue.append((child, child_path))

        groups: dict[tuple[str, object], list[PackageNode]] = {}
        for node in result.nodes.values():
            if node.manifest is None:
                continue
            if node.manifest.fingerprint is not None:
                identity: tuple[str, object] = (
                    "fingerprint",
                    node.manifest.fingerprint,
                )
            elif node.manifest.name:
                identity = ("name", node.manifest.name)
            else:
                continue
            groups.setdefault(identity, []).append(node)
        duplicates: list[DuplicateGroup] = []
        for (kind, value), nodes in groups.items():
            if len(nodes) < 2:
                continue
            occurrences = tuple(
                Occurrence(node=node, path=result.paths[node.key])
                for node in sorted(nodes, key=lambda item: item.identifier)
            )
            fingerprint = value if kind == "fingerprint" else None
            name = next(
                (
                    occurrence.node.manifest.name
                    for occurrence in occurrences
                    if occurrence.node.manifest and occurrence.node.manifest.name
                ),
                None,
            )
            duplicates.append(
                DuplicateGroup(
                    fingerprint=fingerprint if isinstance(fingerprint, int) else None,
                    name=name,
                    occurrences=occurrences,
                )
            )
        duplicates.sort(
            key=lambda item: (
                item.name or "",
                -1 if item.fingerprint is None else item.fingerprint,
            )
        )
        result.duplicates = duplicates
        return result


def _fingerprint_label(fingerprint: int | None) -> str:
    return "no fingerprint" if fingerprint is None else f"0x{fingerprint:016x}"


def _format_duplicates(result: GraphResult) -> list[str]:
    lines: list[str] = []
    for duplicate in result.duplicates:
        name = duplicate.name or "unknown"
        lines.append(
            f"  {name} ({_fingerprint_label(duplicate.fingerprint)}): "
            f"{len(duplicate.occurrences)} hashes"
        )
        versions: set[str] = set()
        urls: set[str] = set()
        for occurrence in duplicate.occurrences:
            node = occurrence.node
            manifest = node.manifest
            version = manifest.version if manifest and manifest.version else "unknown"
            source = node.url or "unknown"
            versions.add(version)
            urls.add(source)
            lines.append(f"    {node.identifier}: version {version}, {source}")
            lines.append(f"      path: {' -> '.join(occurrence.path)}")
        differences: list[str] = []
        if len(versions) > 1:
            differences.append(f"version ({' vs '.join(sorted(versions))})")
        if len(urls) > 1:
            differences.append(f"url ({' vs '.join(sorted(urls))})")
        if differences:
            lines.append(f"    differs: {'; '.join(differences)}")
        else:
            lines.append("    same version and URL; different hash")
    return lines


def format_result(result: GraphResult) -> list[str]:
    """Lines to print for one root: summary first, then errors or splits."""
    hashes = len(result.hash_nodes)
    local = len(result.local_nodes)
    local_note = ""
    if local:
        local_note = f", {local} local path" + ("" if local == 1 else "s")
    hash_note = f"{hashes} {'hash' if hashes == 1 else 'hashes'}"
    if result.errors:
        lines = [f"{result.root_label}: ERROR ({hash_note}{local_note})"]
        lines.extend(f"  error: {error}" for error in result.errors)
        lines.extend(_format_duplicates(result))
        return lines
    if result.duplicates:
        names = ", ".join(
            duplicate.name or _fingerprint_label(duplicate.fingerprint)
            for duplicate in result.duplicates
        )
        lines = [f"{result.root_label}: SPLIT ({hash_note}{local_note}; {names})"]
        lines.extend(_format_duplicates(result))
        return lines
    return [f"{result.root_label}: clean ({hash_note}{local_note})"]


def format_discovery(discovery: Discovery) -> list[str]:
    if not discovery.excluded:
        return []
    grouped: dict[str, list[str]] = {}
    for item in discovery.excluded:
        grouped.setdefault(item.reason, []).append(item.label)
    lines = [
        f"skipped {len(discovery.excluded)} tracked manifests outside active roots:"
    ]
    for reason in sorted(grouped):
        labels = ", ".join(sorted(grouped[reason]))
        lines.append(f"  {reason} ({len(grouped[reason])}): {labels}")
    return lines
