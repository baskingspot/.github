"""Tests for the dependency planner, hold rule, and apply logic in update-deps.py."""

import argparse
import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

_SPEC = importlib.util.spec_from_file_location(
    "update_deps", Path(__file__).with_name("update-deps.py")
)
assert _SPEC is not None and _SPEC.loader is not None
update_deps = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = update_deps
_SPEC.loader.exec_module(update_deps)

COMMIT_PIN_046 = """
        .tls = .{
            .url = "git+https://github.com/baskingspot/tls#83f5630114cf624f12d26d3877720c7e4e02dda9",
            .hash = "tls-0.4.6-nf2MKCXDQgCZlpIX2Mi6h1kpohCSmRnFwO3FOScQ2C-T",
        },
"""

TAG_PIN_046 = """
        .tls = .{
            .url = "https://baskingspot.dev/tls/v0.4.6.tar.gz",
            .hash = "tls-0.4.6-nf2MKL2lQgC8YdPb9L-G2pzigRSo1YRrOXzJ8Rjw3vKR",
        },
"""

MIXED = """
        .stdx = .{
            .url = "https://baskingspot.dev/stdx/v0.7.0.tar.gz",
            .hash = "stdx-0.7.0-CcWegjd2EwBXWoLyHcyJ4DDyeDccHhV4B6IDieleNaUw",
        },
        .tls = .{
            .url = "git+https://github.com/baskingspot/tls#83f5630114cf624f12d26d3877720c7e4e02dda9",
            .hash = "tls-0.4.6-nf2MKCXDQgCZlpIX2Mi6h1kpohCSmRnFwO3FOScQ2C-T",
        },
"""

GRPC_FINGERPRINT = "0x2b44e58cb7e473b7"

FAKE_ZIG = """#!/usr/bin/env python3
import json
import os
import re
import sys
from pathlib import Path

args = sys.argv[1:]
if not args or args[0] != "fetch":
    sys.exit(f"unexpected arguments: {args}")
save = None
url = None
for arg in args[1:]:
    if arg.startswith("--save="):
        save = arg.split("=", 1)[1]
    elif arg.startswith("--"):
        continue
    else:
        url = arg
if save is None or url is None:
    sys.exit(f"bad fetch arguments: {args}")
cwd = Path.cwd()
manifest = None
for directory in [cwd, *cwd.parents]:
    candidate = directory / "build.zig.zon"
    if candidate.exists():
        manifest = candidate
        break
if manifest is None:
    sys.exit("no build.zig.zon")
mapping = json.loads(os.environ["FAKE_ZIG_MAP"])
info = mapping[url]
pattern = re.compile(rf"(\\.{re.escape(save)} = \\.\\{{\\n)(.*?)(\\n\\s*\\}},)", re.S)

def repl(match):
    body = match.group(2)
    body = re.sub(r'(\\.url = ")[^"]*(")', lambda m: m.group(1) + url + m.group(2), body, count=1)
    body = re.sub(r'(\\.hash = ")[^"]*(")', lambda m: m.group(1) + info["hash"] + m.group(2), body, count=1)
    return match.group(1) + body + match.group(3)

text = manifest.read_text()
new, count = pattern.subn(repl, text)
if count != 1:
    sys.exit(f"dependency key {save} not found")
manifest.write_text(new)
pkg_dir = Path(os.environ["ZIG_LOCAL_PKG_DIR"])
pkg = pkg_dir / info["hash"]
pkg.mkdir(parents=True, exist_ok=True)
(pkg / "build.zig.zon").write_text(info["manifest"])
"""


def manifest_text(
    *,
    name: str = "demo",
    version: str = "0.1.0",
    fingerprint: str = "0x1111111111111111",
    deps: str = "",
) -> str:
    return (
        ".{\n"
        f"    .name = .{name},\n"
        f'    .version = "{version}",\n'
        f"    .fingerprint = {fingerprint},\n"
        "    .dependencies = .{\n"
        f"{deps}"
        "    },\n"
        '    .paths = .{ "build.zig", "build.zig.zon" },\n'
        "}\n"
    )


def dep_block(
    key: str,
    url: str,
    hash_value: str,
    *,
    lazy: bool = False,
    comment: str | None = None,
) -> str:
    comment_line = f"        // {comment}\n" if comment else ""
    lazy_line = "            .lazy = true,\n" if lazy else ""
    return (
        f"{comment_line}"
        f"        .{key} = .{{\n"
        f'            .url = "{url}",\n'
        f'            .hash = "{hash_value}",\n'
        f"{lazy_line}"
        "        },\n"
    )


def package_manifest(
    name: str,
    version: str,
    fingerprint: str,
    deps: str = "",
) -> str:
    return manifest_text(name=name, version=version, fingerprint=fingerprint, deps=deps)


def write_package(pkg_dir: Path, hash_value: str, manifest: str) -> None:
    pkg = pkg_dir / hash_value
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "build.zig.zon").write_text(manifest)


def init_repo(
    root: Path, name: str, manifest: str, extra: dict[str, str] | None = None
) -> Path:
    repo = root / name
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "build.zig").write_text(
        'const std = @import("std");\npub fn build(b: *std.Build) void { _ = b; }\n'
    )
    (repo / "build.zig.zon").write_text(manifest)
    for rel, content in (extra or {}).items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-qm",
            "base",
        ],
        check=True,
    )
    return repo


def fake_remotes(tags: dict[str, dict[str, str]]) -> Any:
    def remotes(dep: str) -> dict[str, str]:
        return {f"refs/tags/{tag}": sha for tag, sha in tags.get(dep, {}).items()}

    return remotes


def make_args(
    root: Path,
    *,
    repo: list[str] | None = None,
    dep: list[str] | None = None,
    ref: str | None = None,
    apply: bool = False,
    zig: str | None = None,
) -> argparse.Namespace:
    return argparse.Namespace(
        root=root,
        repo=repo,
        dep=dep,
        ref=ref,
        apply=apply,
        dry_run=False,
        commit=False,
        push=False,
        check=False,
        pkg_dir=None,
        offline=False,
        zig=zig,
    )


def run_update(
    args: argparse.Namespace,
    *,
    tags: dict[str, dict[str, str]],
    mapping: dict[str, dict[str, str]],
    pkg_dir: Path,
    zon2nix: Any = None,
    nix_hash: Any = None,
) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    old = os.environ.get("FAKE_ZIG_MAP")
    os.environ["FAKE_ZIG_MAP"] = json.dumps(mapping)
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = update_deps.run_update(
                args,
                remotes_fn=fake_remotes(tags),
                run_zon2nix_fn=zon2nix,
                run_nix_hash_fn=nix_hash,
                pkg_dir=pkg_dir,
            )
    finally:
        if old is None:
            os.environ.pop("FAKE_ZIG_MAP", None)
        else:
            os.environ["FAKE_ZIG_MAP"] = old
    return code, out.getvalue(), err.getvalue()


class PinnedVersion(unittest.TestCase):
    def test_reads_each_dependency_s_own_label(self):
        self.assertEqual("0.7.0", update_deps.pinned_version(MIXED, "stdx"))
        self.assertEqual("0.4.6", update_deps.pinned_version(MIXED, "tls"))

    def test_missing_label_is_none(self):
        self.assertIsNone(update_deps.pinned_version(TAG_PIN_046, "stdx"))


class HoldsCommitPin(unittest.TestCase):
    def test_commit_pin_survives_a_tag_of_the_same_version(self):
        self.assertTrue(update_deps.holds_commit_pin(COMMIT_PIN_046, "tls", "v0.4.6"))

    def test_commit_pin_moves_to_a_newer_tag(self):
        self.assertFalse(update_deps.holds_commit_pin(COMMIT_PIN_046, "tls", "v0.6.1"))

    def test_a_tag_pin_is_not_a_commit_pin(self):
        self.assertFalse(update_deps.holds_commit_pin(TAG_PIN_046, "tls", "v0.4.6"))

    def test_an_unlabelled_hash_does_not_hold(self):
        unlabelled = TAG_PIN_046.replace('"tls-0.4.6-', '"tls-x-')
        self.assertFalse(update_deps.holds_commit_pin(unlabelled, "tls", "v0.4.6"))


class PlanTests(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.tmp = Path(self._temp.name)

    def pin(
        self,
        key: str,
        dep: str,
        url: str,
        hash_value: str,
        *,
        lazy: bool = False,
        active: bool = True,
    ):
        root = self.tmp / "repo"
        root.mkdir(exist_ok=True)
        manifest_path = root / "build.zig.zon"
        if url.startswith("https://baskingspot.dev/"):
            kind = "tag"
            current_ref = url.split("/")[4].removesuffix(".tar.gz")
            current_version = update_deps.parse_version(current_ref)
        else:
            kind = "commit"
            current_ref = "a" * 40
            current_version = (0, 1, 0)
        return update_deps.Pin(
            repo="repo",
            repo_path=root,
            root_label="repo",
            manifest_path=manifest_path,
            rel_path="build.zig.zon",
            key=key,
            dep=dep,
            url=url,
            hash=hash_value,
            lazy=lazy,
            kind=kind,
            current_ref=current_ref,
            current_version=current_version,
            active=active,
        )

    def test_lazy_tool_is_reported_but_not_auto_updated(self):
        pin = self.pin(
            "testingx",
            "testingx",
            "https://baskingspot.dev/testingx/v0.1.0.tar.gz",
            "testingx-0.1.0-OLD",
            lazy=True,
            active=False,
        )
        latest = update_deps.Release("v0.2.0", "b" * 40, (0, 2, 0))
        planned = update_deps.plan_pin(pin, latest=latest, named=False, explicit=None)
        self.assertEqual("tool", planned.status)
        self.assertIsNone(planned.candidate)

        named = update_deps.plan_pin(pin, latest=latest, named=True, explicit=None)
        self.assertEqual("available", named.status)
        self.assertEqual("v0.2.0", named.candidate.ref)

    def test_commit_pin_is_frozen_until_explicit_ref(self):
        pin = self.pin(
            "quic",
            "quic",
            f"git+https://github.com/baskingspot/quic#{'a' * 40}",
            "quic-0.1.0-OLD",
        )
        latest = update_deps.Release("v0.2.0", "b" * 40, (0, 2, 0))
        frozen = update_deps.plan_pin(pin, latest=latest, named=True, explicit=None)
        self.assertEqual("frozen", frozen.status)

        explicit = update_deps.RefTarget("v0.2.0", "b" * 40, True, (0, 2, 0))
        promoted = update_deps.plan_pin(pin, latest=None, named=True, explicit=explicit)
        self.assertEqual("available", promoted.status)
        self.assertEqual(
            "https://baskingspot.dev/quic/v0.2.0.tar.gz", promoted.candidate.url
        )

    def test_commit_pin_holds_against_same_version_tag(self):
        pin = self.pin(
            "tls",
            "tls",
            f"git+https://github.com/baskingspot/tls#{'a' * 40}",
            "tls-0.1.0-OLD",
        )
        explicit = update_deps.RefTarget("v0.1.0", "b" * 40, True, (0, 1, 0))
        planned = update_deps.plan_pin(pin, latest=None, named=True, explicit=explicit)
        self.assertEqual("held", planned.status)

    def test_never_downgrades(self):
        pin = self.pin(
            "stdx",
            "stdx",
            "https://baskingspot.dev/stdx/v0.3.0.tar.gz",
            "stdx-0.3.0-OLD",
        )
        latest = update_deps.Release("v0.2.0", "b" * 40, (0, 2, 0))
        planned = update_deps.plan_pin(pin, latest=latest, named=True, explicit=None)
        self.assertEqual("current", planned.status)

        explicit = update_deps.RefTarget("v0.2.0", "b" * 40, True, (0, 2, 0))
        with self.assertRaises(update_deps.UpdateError):
            update_deps.plan_pin(pin, latest=None, named=True, explicit=explicit)

    def test_unchanged_url_does_not_rewrite_hash(self):
        pin = self.pin(
            "stdx",
            "stdx",
            "https://baskingspot.dev/stdx/v0.2.0.tar.gz",
            "stdx-0.2.0-STALE",
        )
        latest = update_deps.Release("v0.2.0", "b" * 40, (0, 2, 0))
        planned = update_deps.plan_pin(pin, latest=latest, named=True, explicit=None)
        self.assertEqual("current", planned.status)
        explicit = update_deps.RefTarget("v0.2.0", "b" * 40, True, (0, 2, 0))
        planned = update_deps.plan_pin(pin, latest=None, named=True, explicit=explicit)
        self.assertEqual("current", planned.status)


class ApplyTests(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.tmp = Path(self._temp.name)
        self.root = self.tmp / "org"
        self.root.mkdir()
        self.pkg_dir = self.tmp / "pkg"
        self.pkg_dir.mkdir()
        self.zig = self.tmp / "fake-zig"
        self.zig.write_text(FAKE_ZIG)
        self.zig.chmod(0o755)

    def test_preview_and_apply_update_production_but_not_lazy_tool(self):
        manifest = manifest_text(
            deps=(
                dep_block(
                    "stdx",
                    "https://baskingspot.dev/stdx/v0.1.0.tar.gz",
                    "stdx-0.1.0-OLD",
                    comment="production",
                )
                + dep_block(
                    "tx",
                    "https://baskingspot.dev/testingx/v0.1.0.tar.gz",
                    "testingx-0.1.0-OLD",
                    lazy=True,
                    comment="test runner alias",
                )
            )
        )
        repo = init_repo(self.root, "demo", manifest)
        write_package(
            self.pkg_dir,
            "stdx-0.1.0-OLD",
            package_manifest("stdx", "0.1.0", "0x1"),
        )
        write_package(
            self.pkg_dir,
            "testingx-0.1.0-OLD",
            package_manifest("testingx", "0.1.0", "0x2"),
        )
        tags = {
            "stdx": {"v0.1.0": "1" * 40, "v0.2.0": "2" * 40},
            "testingx": {"v0.1.0": "3" * 40, "v0.2.0": "4" * 40},
        }
        mapping = {
            "https://baskingspot.dev/stdx/v0.2.0.tar.gz": {
                "hash": "stdx-0.2.0-NEW",
                "manifest": package_manifest("stdx", "0.2.0", "0x1"),
            },
            "https://baskingspot.dev/testingx/v0.2.0.tar.gz": {
                "hash": "testingx-0.2.0-NEW",
                "manifest": package_manifest("testingx", "0.2.0", "0x2"),
            },
        }
        args = make_args(self.root, repo=["demo"], zig=str(self.zig))
        code, out, err = run_update(
            args, tags=tags, mapping=mapping, pkg_dir=self.pkg_dir
        )
        self.assertEqual(0, code, err)
        self.assertIn("available: stdx v0.1.0 -> v0.2.0", out)
        self.assertIn("available (tool): testingx v0.1.0 -> v0.2.0", out)
        self.assertEqual(manifest, (repo / "build.zig.zon").read_text())

        args = make_args(self.root, repo=["demo"], apply=True, zig=str(self.zig))
        code, out, err = run_update(
            args, tags=tags, mapping=mapping, pkg_dir=self.pkg_dir
        )
        self.assertEqual(0, code, err)
        self.assertIn("demo: stdx v0.1.0 -> v0.2.0", out)
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.com",
                "commit",
                "-qm",
                "update",
            ],
            check=True,
        )
        text = (repo / "build.zig.zon").read_text()
        self.assertIn("https://baskingspot.dev/stdx/v0.2.0.tar.gz", text)
        self.assertIn("stdx-0.2.0-NEW", text)
        self.assertIn("https://baskingspot.dev/testingx/v0.1.0.tar.gz", text)
        self.assertIn("// production", text)
        self.assertIn("// test runner alias", text)
        self.assertIn(".lazy = true,", text)
        self.assertIn(".tx = .{", text)

        args = make_args(
            self.root,
            repo=["demo"],
            dep=["testingx"],
            apply=True,
            zig=str(self.zig),
        )
        code, out, err = run_update(
            args, tags=tags, mapping=mapping, pkg_dir=self.pkg_dir
        )
        self.assertEqual(0, code, err)
        self.assertIn("demo: testingx v0.1.0 -> v0.2.0", out)
        text = (repo / "build.zig.zon").read_text()
        self.assertIn("https://baskingspot.dev/testingx/v0.2.0.tar.gz", text)
        self.assertIn("testingx-0.2.0-NEW", text)
        self.assertIn(".tx = .{", text)
        self.assertIn(".lazy = true,", text)

    def test_dirty_target_is_refused_before_resolution_or_edit(self):
        manifest = manifest_text(
            deps=dep_block(
                "stdx",
                "https://baskingspot.dev/stdx/v0.1.0.tar.gz",
                "stdx-0.1.0-OLD",
            )
        )
        repo = init_repo(self.root, "demo", manifest)
        (repo / "build.zig.zon").write_text(manifest + "\n// dirty\n")

        def forbidden(dep: str):
            raise AssertionError(f"remotes called for {dep} after dirty target")

        args = make_args(self.root, repo=["demo"], apply=True, zig=str(self.zig))
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = update_deps.run_update(
                args,
                remotes_fn=forbidden,
                run_zon2nix_fn=None,
                pkg_dir=self.pkg_dir,
            )
        self.assertEqual(1, code)
        self.assertIn("uncommitted changes", err.getvalue())
        self.assertIn("// dirty", (repo / "build.zig.zon").read_text())

    def test_split_set_is_discarded_and_reports_paths(self):
        http_sha = "1234567890abcdef1234567890abcdef12345678"
        manifest = manifest_text(
            name="grpc",
            fingerprint=GRPC_FINGERPRINT,
            deps=(
                dep_block(
                    "http",
                    f"git+https://github.com/baskingspot/http#{http_sha}",
                    "http-0.1.0-HTTP",
                )
                + dep_block(
                    "tls",
                    "https://baskingspot.dev/tls/v0.1.0.tar.gz",
                    "tls-0.1.0-OLD",
                    lazy=True,
                )
            ),
        )
        repo = init_repo(self.root, "grpc", manifest)
        write_package(
            self.pkg_dir,
            "http-0.1.0-HTTP",
            package_manifest(
                "http",
                "0.1.0",
                "0x9",
                deps=dep_block(
                    "tls",
                    "https://baskingspot.dev/tls/v0.1.0.tar.gz",
                    "tls-0.1.0-OLD",
                ),
            ),
        )
        write_package(
            self.pkg_dir,
            "tls-0.1.0-OLD",
            package_manifest("tls", "0.1.0", "0x3"),
        )
        tags = {
            "tls": {"v0.1.0": "1" * 40, "v0.2.0": "2" * 40},
            "http": {},
        }
        mapping = {
            "https://baskingspot.dev/tls/v0.2.0.tar.gz": {
                "hash": "tls-0.2.0-NEW",
                "manifest": package_manifest("tls", "0.2.0", "0x3"),
            }
        }
        args = make_args(self.root, repo=["grpc"], apply=True, zig=str(self.zig))
        code, out, err = run_update(
            args, tags=tags, mapping=mapping, pkg_dir=self.pkg_dir
        )
        self.assertEqual(0, code, err)
        self.assertIn("grpc: keep tls v0.1.0", out)
        self.assertIn("  proposed: grpc → tls v0.2.0", out)
        self.assertIn("  pinned:   grpc → http 1234567 → tls v0.1.0", out)
        self.assertIn("  needs:    an http release with tls v0.2.0", out)
        self.assertEqual(manifest, (repo / "build.zig.zon").read_text())

    def test_commit_pin_freeze_and_explicit_promotion(self):
        sha = "a" * 40
        manifest = manifest_text(
            deps=dep_block(
                "quic",
                f"git+https://github.com/baskingspot/quic#{sha}",
                "quic-0.1.0-OLD",
            )
        )
        repo = init_repo(self.root, "demo", manifest)
        write_package(
            self.pkg_dir,
            "quic-0.1.0-OLD",
            package_manifest("quic", "0.1.0", "0x4"),
        )
        tags = {"quic": {"v0.1.0": "b" * 40, "v0.2.0": "c" * 40}}
        mapping = {
            "https://baskingspot.dev/quic/v0.2.0.tar.gz": {
                "hash": "quic-0.2.0-NEW",
                "manifest": package_manifest("quic", "0.2.0", "0x4"),
            }
        }
        code, out, err = run_update(
            make_args(self.root, repo=["demo"], zig=str(self.zig)),
            tags=tags,
            mapping=mapping,
            pkg_dir=self.pkg_dir,
        )
        self.assertEqual(0, code, err)
        self.assertIn("frozen: quic", out)

        code, out, err = run_update(
            make_args(
                self.root,
                repo=["demo"],
                dep=["quic"],
                ref="v0.1.0",
                apply=True,
                zig=str(self.zig),
            ),
            tags=tags,
            mapping=mapping,
            pkg_dir=self.pkg_dir,
        )
        self.assertEqual(0, code, err)
        self.assertIn("held", out)
        self.assertEqual(manifest, (repo / "build.zig.zon").read_text())

        code, out, err = run_update(
            make_args(
                self.root,
                repo=["demo"],
                dep=["quic"],
                ref="v0.2.0",
                apply=True,
                zig=str(self.zig),
            ),
            tags=tags,
            mapping=mapping,
            pkg_dir=self.pkg_dir,
        )
        self.assertEqual(0, code, err)
        text = (repo / "build.zig.zon").read_text()
        self.assertIn("https://baskingspot.dev/quic/v0.2.0.tar.gz", text)
        self.assertIn("quic-0.2.0-NEW", text)

    def test_zon2nix_is_regenerated_and_included(self):
        manifest = manifest_text(
            deps=dep_block(
                "stdx",
                "https://baskingspot.dev/stdx/v0.1.0.tar.gz",
                "stdx-0.1.0-OLD",
            )
        )
        repo = init_repo(
            self.root,
            "demo",
            manifest,
            extra={
                "build.zig.zon.nix": "# old\n",
                "justfile": "zon2nix:\n    true\n",
            },
        )
        write_package(
            self.pkg_dir,
            "stdx-0.1.0-OLD",
            package_manifest("stdx", "0.1.0", "0x1"),
        )
        mapping = {
            "https://baskingspot.dev/stdx/v0.2.0.tar.gz": {
                "hash": "stdx-0.2.0-NEW",
                "manifest": package_manifest("stdx", "0.2.0", "0x1"),
            }
        }
        calls = []

        def fake_zon2nix(temp_repo: Path, source_repo: Path) -> None:
            calls.append(temp_repo)
            text = (temp_repo / "build.zig.zon").read_text()
            content = "# generated\n" + ("new\n" if "stdx/v0.2.0" in text else "old\n")
            (temp_repo / "build.zig.zon.nix").write_text(content)

        code, _out, err = run_update(
            make_args(self.root, repo=["demo"], apply=True, zig=str(self.zig)),
            tags={"stdx": {"v0.2.0": "2" * 40}},
            mapping=mapping,
            pkg_dir=self.pkg_dir,
            zon2nix=fake_zon2nix,
        )
        self.assertEqual(0, code, err)
        self.assertEqual(2, len(calls))
        self.assertEqual("# generated\nnew\n", (repo / "build.zig.zon.nix").read_text())

    def test_zon2nix_drift_is_an_error_and_writes_nothing(self):
        manifest = manifest_text(
            deps=dep_block(
                "stdx",
                "https://baskingspot.dev/stdx/v0.1.0.tar.gz",
                "stdx-0.1.0-OLD",
            )
        )
        repo = init_repo(
            self.root,
            "demo",
            manifest,
            extra={"build.zig.zon.nix": "# old\n"},
        )
        write_package(
            self.pkg_dir,
            "stdx-0.1.0-OLD",
            package_manifest("stdx", "0.1.0", "0x1"),
        )
        mapping = {
            "https://baskingspot.dev/stdx/v0.2.0.tar.gz": {
                "hash": "stdx-0.2.0-NEW",
                "manifest": package_manifest("stdx", "0.2.0", "0x1"),
            }
        }
        counter = {"n": 0}

        def drifting(temp_repo: Path, source_repo: Path) -> None:
            counter["n"] += 1
            (temp_repo / "build.zig.zon.nix").write_text(f"# run {counter['n']}\n")

        code, _out, err = run_update(
            make_args(self.root, repo=["demo"], apply=True, zig=str(self.zig)),
            tags={"stdx": {"v0.2.0": "2" * 40}},
            mapping=mapping,
            pkg_dir=self.pkg_dir,
            zon2nix=drifting,
        )
        self.assertEqual(1, code)
        self.assertIn("did not settle", err)
        self.assertEqual(manifest, (repo / "build.zig.zon").read_text())
        self.assertEqual("# old\n", (repo / "build.zig.zon.nix").read_text())

    def package_nix(self, hash_value: str = "sha256-OLD=") -> str:
        return (
            "{\n"
            "  lib,\n"
            "  zigPackages,\n"
            "}:\n"
            "let\n"
            '  other = "sha256-OTHER=";\n'
            "  packageSet = zigPackages {\n"
            "    zig = zig_0_17;\n"
            "    src = lib.fileset.toSource {\n"
            "      root = ../.;\n"
            "      fileset = lib.fileset.unions [\n"
            "        ../build.zig\n"
            "        ../build.zig.zon\n"
            "      ];\n"
            "    };\n"
            f'    hash = "{hash_value}";\n'
            "  };\n"
            "in\n"
            "packageSet\n"
        )

    def test_nix_hash_is_regenerated_and_included(self):
        manifest = manifest_text(
            deps=dep_block(
                "stdx",
                "https://baskingspot.dev/stdx/v0.1.0.tar.gz",
                "stdx-0.1.0-OLD",
            )
        )
        old_package = self.package_nix()
        repo = init_repo(
            self.root,
            "demo",
            manifest,
            extra={
                "nix/package.nix": old_package,
                "justfile": "nix-hash:\n    true\n",
            },
        )
        write_package(
            self.pkg_dir,
            "stdx-0.1.0-OLD",
            package_manifest("stdx", "0.1.0", "0x1"),
        )
        mapping = {
            "https://baskingspot.dev/stdx/v0.2.0.tar.gz": {
                "hash": "stdx-0.2.0-NEW",
                "manifest": package_manifest("stdx", "0.2.0", "0x1"),
            }
        }
        calls = []

        def fake_nix_hash(temp_repo: Path, source_repo: Path) -> str:
            calls.append(temp_repo)
            self.assertIn("stdx/v0.2.0", (temp_repo / "build.zig.zon").read_text())
            return "sha256-NEWHASH="

        code, _out, err = run_update(
            make_args(self.root, repo=["demo"], apply=True, zig=str(self.zig)),
            tags={"stdx": {"v0.2.0": "2" * 40}},
            mapping=mapping,
            pkg_dir=self.pkg_dir,
            nix_hash=fake_nix_hash,
        )
        self.assertEqual(0, code, err)
        self.assertEqual(2, len(calls))
        package = (repo / "nix/package.nix").read_text()
        self.assertIn('hash = "sha256-NEWHASH=";', package)
        self.assertIn('other = "sha256-OTHER=";', package)

    def test_nix_hash_drift_is_an_error_and_writes_nothing(self):
        manifest = manifest_text(
            deps=dep_block(
                "stdx",
                "https://baskingspot.dev/stdx/v0.1.0.tar.gz",
                "stdx-0.1.0-OLD",
            )
        )
        old_package = self.package_nix()
        repo = init_repo(
            self.root,
            "demo",
            manifest,
            extra={"nix/package.nix": old_package},
        )
        write_package(
            self.pkg_dir,
            "stdx-0.1.0-OLD",
            package_manifest("stdx", "0.1.0", "0x1"),
        )
        mapping = {
            "https://baskingspot.dev/stdx/v0.2.0.tar.gz": {
                "hash": "stdx-0.2.0-NEW",
                "manifest": package_manifest("stdx", "0.2.0", "0x1"),
            }
        }
        counter = {"n": 0}

        def drifting(temp_repo: Path, source_repo: Path) -> str:
            counter["n"] += 1
            return f"sha256-RUN{counter['n']}="

        code, _out, err = run_update(
            make_args(self.root, repo=["demo"], apply=True, zig=str(self.zig)),
            tags={"stdx": {"v0.2.0": "2" * 40}},
            mapping=mapping,
            pkg_dir=self.pkg_dir,
            nix_hash=drifting,
        )
        self.assertEqual(1, code)
        self.assertIn("did not settle", err)
        self.assertEqual(manifest, (repo / "build.zig.zon").read_text())
        self.assertEqual(old_package, (repo / "nix/package.nix").read_text())

    def test_nix_hash_failure_is_an_error_and_writes_nothing(self):
        manifest = manifest_text(
            deps=dep_block(
                "stdx",
                "https://baskingspot.dev/stdx/v0.1.0.tar.gz",
                "stdx-0.1.0-OLD",
            )
        )
        old_package = self.package_nix()
        repo = init_repo(
            self.root,
            "demo",
            manifest,
            extra={"nix/package.nix": old_package},
        )
        write_package(
            self.pkg_dir,
            "stdx-0.1.0-OLD",
            package_manifest("stdx", "0.1.0", "0x1"),
        )
        mapping = {
            "https://baskingspot.dev/stdx/v0.2.0.tar.gz": {
                "hash": "stdx-0.2.0-NEW",
                "manifest": package_manifest("stdx", "0.2.0", "0x1"),
            }
        }

        def broken(temp_repo: Path, source_repo: Path) -> str:
            raise update_deps.UpdateError("just nix-hash failed")

        code, _out, err = run_update(
            make_args(self.root, repo=["demo"], apply=True, zig=str(self.zig)),
            tags={"stdx": {"v0.2.0": "2" * 40}},
            mapping=mapping,
            pkg_dir=self.pkg_dir,
            nix_hash=broken,
        )
        self.assertEqual(1, code)
        self.assertIn("just nix-hash failed", err)
        self.assertEqual(manifest, (repo / "build.zig.zon").read_text())
        self.assertEqual(old_package, (repo / "nix/package.nix").read_text())


class CliTests(unittest.TestCase):
    SCRIPT = Path(__file__).with_name("update-deps.py")

    def run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(self.SCRIPT), *args],
            capture_output=True,
            text=True,
            check=False,
        )

    def test_commit_and_push_are_refused(self):
        for flag in ("--commit", "--push"):
            result = self.run_cli(flag)
            self.assertNotEqual(0, result.returncode)
            self.assertIn("--commit and --push were removed", result.stderr)

    def test_ref_requires_a_named_dependency(self):
        result = self.run_cli("--ref", "v0.2.0")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("--ref requires a named dependency", result.stderr)

    def test_flag_validation_runs_before_the_root_check(self):
        with tempfile.TemporaryDirectory() as temp:
            missing = Path(temp) / "missing"
            result = self.run_cli("--root", str(missing), "--commit")
            self.assertNotEqual(0, result.returncode)
            self.assertIn("--commit and --push were removed", result.stderr)
            result = self.run_cli("--root", str(missing))
            self.assertNotEqual(0, result.returncode)
            self.assertIn("is not a directory", result.stderr)

    def test_apply_refuses_a_dirty_target_without_network(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = init_repo(root, "demo", manifest_text())
            (repo / "build.zig.zon").write_text(manifest_text() + "\n// dirty\n")
            result = self.run_cli("--root", str(root), "--repo", "demo", "--apply")
            self.assertNotEqual(0, result.returncode)
            self.assertIn("uncommitted changes", result.stderr)
            self.assertIn("// dirty", (repo / "build.zig.zon").read_text())


if __name__ == "__main__":
    unittest.main()
