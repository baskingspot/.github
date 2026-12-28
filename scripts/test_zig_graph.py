"""Tests for the read-only Zig package graph checker."""

import importlib.util
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

_SPEC = importlib.util.spec_from_file_location(
    "zig_graph", Path(__file__).with_name("zig_graph.py")
)
assert _SPEC is not None and _SPEC.loader is not None
zig_graph = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = zig_graph
_SPEC.loader.exec_module(zig_graph)


def dep_url(key: str, url: str, hash_value: str, lazy: bool = False) -> str:
    lazy_line = "            .lazy = true,\n" if lazy else ""
    return (
        f"        .{key} = .{{\n"
        f'            .url = "{url}",\n'
        f'            .hash = "{hash_value}",\n'
        f"{lazy_line}"
        f"        }},\n"
    )


def dep_path(key: str, path: str) -> str:
    return f'        .{key} = .{{ .path = "{path}" }},\n'


def write_manifest(
    path: Path,
    *,
    name: str = "pkg",
    version: str = "1.0.0",
    fingerprint: str | None = "0x1111111111111111",
    deps: str = "",
) -> None:
    fingerprint_line = (
        f"    .fingerprint = {fingerprint},\n" if fingerprint is not None else ""
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        ".{\n"
        f"    .name = .{name},\n"
        f'    .version = "{version}",\n'
        f"{fingerprint_line}"
        "    .dependencies = .{\n"
        f"{deps}"
        "    },\n"
        '    .paths = .{ "build.zig", "build.zig.zon" },\n'
        "}\n"
    )


def make_package(pkg_dir: Path, hash_value: str, **kwargs: Any) -> None:
    write_manifest(pkg_dir / hash_value / "build.zig.zon", **kwargs)


class GraphTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.tmp = Path(self._temp.name)
        self.pkg_dir = self.tmp / "pkg"
        self.pkg_dir.mkdir()
        self.root_dir = self.tmp / "root"
        self.root_dir.mkdir()

    def root_manifest(self, deps: str, **kwargs: Any) -> Path:
        path = self.root_dir / "build.zig.zon"
        write_manifest(path, name="root", deps=deps, **kwargs)
        return path

    def walk(
        self,
        deps: str,
        *,
        fetch: zig_graph.FetchFunc | None = None,
        offline: bool = True,
        **kwargs: Any,
    ) -> zig_graph.GraphResult:
        manifest = self.root_manifest(deps, **kwargs)
        store = zig_graph.PackageStore([self.pkg_dir], fetch=fetch, offline=offline)
        return zig_graph.GraphWalker(store).walk(manifest, "root")


class WalkTests(GraphTestCase):
    def test_walks_eager_chain_and_records_paths(self) -> None:
        make_package(
            self.pkg_dir,
            "a-1.0.0-A",
            name="a",
            fingerprint="0x1",
            deps=dep_url("b", "https://example.test/b.tar.gz", "b-1.0.0-B"),
        )
        make_package(
            self.pkg_dir,
            "b-1.0.0-B",
            name="b",
            fingerprint="0x2",
        )
        result = self.walk(dep_url("a", "https://example.test/a.tar.gz", "a-1.0.0-A"))
        self.assertTrue(result.ok, result.errors)
        self.assertEqual(
            {"a-1.0.0-A", "b-1.0.0-B"},
            {node.identifier for node in result.hash_nodes},
        )
        self.assertEqual(
            ("root", "a [a-1.0.0-A]", "b [b-1.0.0-B]"),
            result.paths["b-1.0.0-B"],
        )

    def test_dedupes_visits_by_hash(self) -> None:
        make_package(
            self.pkg_dir,
            "c-1.0.0-C",
            name="c",
            fingerprint="0x3",
        )
        make_package(
            self.pkg_dir,
            "a-1.0.0-A",
            name="a",
            fingerprint="0x1",
            deps=dep_url("c", "https://example.test/c.tar.gz", "c-1.0.0-C"),
        )
        make_package(
            self.pkg_dir,
            "b-1.0.0-B",
            name="b",
            fingerprint="0x2",
            deps=dep_url("c", "https://example.test/c.tar.gz", "c-1.0.0-C"),
        )
        result = self.walk(
            dep_url("a", "https://example.test/a.tar.gz", "a-1.0.0-A")
            + dep_url("b", "https://example.test/b.tar.gz", "b-1.0.0-B")
        )
        self.assertTrue(result.ok, result.errors)
        self.assertEqual(3, len(result.hash_nodes))
        self.assertEqual(
            ("root", "a [a-1.0.0-A]", "c [c-1.0.0-C]"),
            result.paths["c-1.0.0-C"],
        )

    def test_cycle_safety_for_local_paths(self) -> None:
        root = self.root_dir / "build.zig.zon"
        write_manifest(root, name="root", deps=dep_path("a", "a"))
        write_manifest(
            self.root_dir / "a" / "build.zig.zon",
            name="a",
            fingerprint="0x1",
            deps=dep_path("b", "../b"),
        )
        write_manifest(
            self.root_dir / "b" / "build.zig.zon",
            name="b",
            fingerprint="0x2",
            deps=dep_path("a", "../a"),
        )
        store = zig_graph.PackageStore([self.pkg_dir], offline=True)
        result = zig_graph.GraphWalker(store).walk(root, "root")
        self.assertTrue(result.ok, result.errors)
        self.assertEqual(2, len(result.local_nodes))
        self.assertEqual(0, len(result.hash_nodes))

    def test_missing_hash_is_rejected(self) -> None:
        deps = (
            "        .broken = .{\n"
            '            .url = "https://example.test/broken.tar.gz",\n'
            "        },\n"
        )
        result = self.walk(deps)
        self.assertFalse(result.ok)
        self.assertTrue(any("no hash" in error for error in result.errors))
        self.assertIn("root: ERROR", zig_graph.format_result(result)[0])

    def test_missing_package_is_rejected_when_offline(self) -> None:
        result = self.walk(
            dep_url("missing", "https://example.test/m.tar.gz", "missing-1.0.0-M")
        )
        self.assertFalse(result.ok)
        self.assertTrue(any("missing-1.0.0-M" in error for error in result.errors))
        self.assertIn("ERROR", zig_graph.format_result(result)[0])

    def test_fetch_failure_is_reported(self) -> None:
        def failing_fetch(url: str, hash_value: str) -> Path:
            raise zig_graph.FetchError(f"cannot fetch {url}")

        result = self.walk(
            dep_url("a", "https://example.test/a.tar.gz", "a-1.0.0-A"),
            fetch=failing_fetch,
            offline=False,
        )
        self.assertFalse(result.ok)
        self.assertTrue(
            any(
                "cannot fetch https://example.test/a.tar.gz" in error
                for error in result.errors
            )
        )

    def test_leaf_archive_without_manifest_is_not_an_n_v_project(self) -> None:
        for leaf in ("N-V-leaf-one", "N-V-leaf-two"):
            directory = self.pkg_dir / leaf
            directory.mkdir()
            (directory / "README").write_text("not a Zig package\n")
        result = self.walk(
            dep_url("one", "https://example.test/one.zip", "N-V-leaf-one")
            + dep_url("two", "https://example.test/two.zip", "N-V-leaf-two")
        )
        self.assertTrue(result.ok, result.errors)
        self.assertEqual(2, len(result.hash_nodes))
        self.assertTrue(all(node.manifest is None for node in result.hash_nodes))
        self.assertEqual([], result.duplicates)

    def test_public_optional_grpc_tls_is_followed(self) -> None:
        make_package(
            self.pkg_dir,
            "tls-0.9.0-T",
            name="tls",
            fingerprint="0x3",
        )
        make_package(
            self.pkg_dir,
            "grpc-0.4.0-G",
            name="grpc",
            version="0.4.0",
            fingerprint=f"0x{zig_graph.GRPC_FINGERPRINT:016x}",
            deps=dep_url(
                "tls", "https://example.test/tls.tar.gz", "tls-0.9.0-T", lazy=True
            ),
        )
        result = self.walk(
            dep_url("grpc", "https://example.test/grpc.tar.gz", "grpc-0.4.0-G")
        )
        self.assertTrue(result.ok, result.errors)
        self.assertIn("tls-0.9.0-T", {node.identifier for node in result.hash_nodes})
        self.assertEqual(
            ("root", "grpc [grpc-0.4.0-G]", "tls [tls-0.9.0-T]"),
            result.paths["tls-0.9.0-T"],
        )

    def test_public_optional_name_fallback_when_fingerprint_missing(self) -> None:
        make_package(
            self.pkg_dir,
            "tls-0.9.0-T",
            name="tls",
            fingerprint="0x3",
        )
        make_package(
            self.pkg_dir,
            "grpc-0.4.0-G",
            name="grpc",
            version="0.4.0",
            fingerprint=None,
            deps=dep_url(
                "tls", "https://example.test/tls.tar.gz", "tls-0.9.0-T", lazy=True
            ),
        )
        result = self.walk(
            dep_url("grpc", "https://example.test/grpc.tar.gz", "grpc-0.4.0-G")
        )
        self.assertTrue(result.ok, result.errors)
        self.assertIn("tls-0.9.0-T", result.paths)

    def test_public_optional_requires_matching_fingerprint(self) -> None:
        make_package(
            self.pkg_dir,
            "tls-0.9.0-T",
            name="tls",
            fingerprint="0x3",
        )
        make_package(
            self.pkg_dir,
            "grpc-0.4.0-G",
            name="grpc",
            version="0.4.0",
            fingerprint="0x1234",
            deps=dep_url(
                "tls", "https://example.test/tls.tar.gz", "tls-0.9.0-T", lazy=True
            ),
        )
        result = self.walk(
            dep_url("grpc", "https://example.test/grpc.tar.gz", "grpc-0.4.0-G")
        )
        self.assertTrue(result.ok, result.errors)
        self.assertNotIn("tls-0.9.0-T", result.paths)

    def test_lazy_example_and_tool_dependencies_are_excluded(self) -> None:
        make_package(
            self.pkg_dir,
            "http-0.8.2-H",
            name="http",
            fingerprint="0x3",
        )
        make_package(
            self.pkg_dir,
            "testingx-0.6.0-T",
            name="testingx",
            fingerprint="0x4",
        )
        make_package(
            self.pkg_dir,
            "websocket-0.3.0-W",
            name="websocket",
            fingerprint="0x5",
            deps=(
                dep_url(
                    "http",
                    "https://example.test/http.tar.gz",
                    "http-0.8.2-H",
                    lazy=True,
                )
                + dep_url(
                    "testingx",
                    "https://example.test/testingx.tar.gz",
                    "testingx-0.6.0-T",
                    lazy=True,
                )
            ),
        )
        result = self.walk(
            dep_url(
                "websocket",
                "https://example.test/websocket.tar.gz",
                "websocket-0.3.0-W",
            )
        )
        self.assertTrue(result.ok, result.errors)
        self.assertEqual(
            {"websocket-0.3.0-W"},
            {node.identifier for node in result.hash_nodes},
        )

    def test_local_path_is_followed_locally(self) -> None:
        dep_dir = self.tmp / "dep"
        make_package(
            self.pkg_dir,
            "c-1.0.0-C",
            name="c",
            fingerprint="0x3",
        )
        write_manifest(
            dep_dir / "build.zig.zon",
            name="dep",
            fingerprint="0x4",
            deps=dep_url("c", "https://example.test/c.tar.gz", "c-1.0.0-C"),
        )
        result = self.walk(dep_path("dep", "../dep"))
        self.assertTrue(result.ok, result.errors)
        self.assertEqual(1, len(result.local_nodes))
        self.assertEqual(1, len(result.hash_nodes))
        local = result.local_nodes[0]
        self.assertEqual(f"path:{dep_dir.resolve()}", local.identifier)
        self.assertEqual("path:../dep", local.url)

    def test_local_path_without_manifest_is_rejected(self) -> None:
        (self.tmp / "empty").mkdir()
        result = self.walk(dep_path("empty", "../empty"))
        self.assertFalse(result.ok)
        self.assertTrue(any("no build.zig.zon" in error for error in result.errors))

    def test_path_escape_from_fetched_package_is_rejected(self) -> None:
        outside = self.pkg_dir / "outside"
        write_manifest(outside / "build.zig.zon", name="outside", fingerprint="0x9")
        make_package(
            self.pkg_dir,
            "a-1.0.0-A",
            name="a",
            fingerprint="0x1",
            deps=dep_path("outside", "../outside"),
        )
        result = self.walk(dep_url("a", "https://example.test/a.tar.gz", "a-1.0.0-A"))
        self.assertFalse(result.ok)
        self.assertTrue(
            any("escapes the package directory" in error for error in result.errors)
        )

    def test_fetch_called_once_per_hash(self) -> None:
        calls: list[str] = []

        def fake_fetch(url: str, hash_value: str) -> Path:
            calls.append(hash_value)
            make_package(
                self.pkg_dir,
                hash_value,
                name=hash_value.split("-")[0],
                fingerprint=None,
            )
            return self.pkg_dir / hash_value

        make_package(
            self.pkg_dir,
            "a-1.0.0-A",
            name="a",
            fingerprint="0x1",
            deps=dep_url("c", "https://example.test/c.tar.gz", "c-1.0.0-C"),
        )
        make_package(
            self.pkg_dir,
            "b-1.0.0-B",
            name="b",
            fingerprint="0x2",
            deps=dep_url("c", "https://example.test/c.tar.gz", "c-1.0.0-C"),
        )
        # a and b are present; c is fetched once even though two edges name it.
        result = self.walk(
            dep_url("a", "https://example.test/a.tar.gz", "a-1.0.0-A")
            + dep_url("b", "https://example.test/b.tar.gz", "b-1.0.0-B"),
            fetch=fake_fetch,
            offline=False,
        )
        self.assertTrue(result.ok, result.errors)
        # c's package directory was absent, so a second fetch attempt would
        # fail PackageStore.find; calls must contain c exactly once.
        # Allow one fetch for a and one for b only if missing; here only c.
        self.assertEqual(["c-1.0.0-C"], calls)


class DuplicateTests(GraphTestCase):
    def test_transitive_duplicate_reports_both_paths_versions_and_urls(self) -> None:
        make_package(
            self.pkg_dir,
            "c1-1.0.0-C1",
            name="c",
            version="1.0.0",
            fingerprint="0xC",
        )
        make_package(
            self.pkg_dir,
            "c2-2.0.0-C2",
            name="c",
            version="2.0.0",
            fingerprint="0xC",
        )
        make_package(
            self.pkg_dir,
            "a-1.0.0-A",
            name="a",
            fingerprint="0xA",
            deps=dep_url("c", "https://example.test/c1.tar.gz", "c1-1.0.0-C1"),
        )
        make_package(
            self.pkg_dir,
            "b-1.0.0-B",
            name="b",
            fingerprint="0xB",
            deps=dep_url("c", "https://example.test/c2.tar.gz", "c2-2.0.0-C2"),
        )
        result = self.walk(
            dep_url("a", "https://example.test/a.tar.gz", "a-1.0.0-A")
            + dep_url("b", "https://example.test/b.tar.gz", "b-1.0.0-B")
        )
        self.assertFalse(result.ok)
        self.assertEqual(1, len(result.duplicates))
        group = result.duplicates[0]
        self.assertEqual(0xC, group.fingerprint)
        self.assertEqual(2, len(group.occurrences))
        lines = "\n".join(zig_graph.format_result(result))
        self.assertIn("SPLIT", lines)
        self.assertIn("root -> a [a-1.0.0-A] -> c [c1-1.0.0-C1]", lines)
        self.assertIn("root -> b [b-1.0.0-B] -> c [c2-2.0.0-C2]", lines)
        self.assertIn("version (1.0.0 vs 2.0.0)", lines)
        self.assertIn(
            "url (https://example.test/c1.tar.gz vs https://example.test/c2.tar.gz)",
            lines,
        )

    def test_same_version_different_hash_is_a_failure(self) -> None:
        make_package(
            self.pkg_dir,
            "http-0.8.2-ONE",
            name="http",
            version="0.8.2",
            fingerprint="0x4",
        )
        make_package(
            self.pkg_dir,
            "http-0.8.2-TWO",
            name="http",
            version="0.8.2",
            fingerprint="0x4",
        )
        result = self.walk(
            dep_url("one", "https://example.test/one.tar.gz", "http-0.8.2-ONE")
            + dep_url("two", "https://example.test/two.tar.gz", "http-0.8.2-TWO")
        )
        self.assertFalse(result.ok)
        self.assertEqual(1, len(result.duplicates))
        lines = "\n".join(zig_graph.format_result(result))
        self.assertIn(
            "url (https://example.test/one.tar.gz vs https://example.test/two.tar.gz)",
            lines,
        )
        self.assertNotIn("differs: version", lines)

    def test_missing_fingerprint_falls_back_to_name(self) -> None:
        make_package(
            self.pkg_dir,
            "pkg-1.0.0-ONE",
            name="pkg",
            fingerprint=None,
        )
        make_package(
            self.pkg_dir,
            "pkg-1.0.0-TWO",
            name="pkg",
            fingerprint=None,
        )
        result = self.walk(
            dep_url("one", "https://example.test/one.tar.gz", "pkg-1.0.0-ONE")
            + dep_url("two", "https://example.test/two.tar.gz", "pkg-1.0.0-TWO")
        )
        self.assertFalse(result.ok)
        self.assertEqual(1, len(result.duplicates))
        self.assertIsNone(result.duplicates[0].fingerprint)
        self.assertEqual("pkg", result.duplicates[0].name)

    def test_clean_format_prints_summary(self) -> None:
        make_package(
            self.pkg_dir,
            "a-1.0.0-A",
            name="a",
            fingerprint="0x1",
        )
        result = self.walk(dep_url("a", "https://example.test/a.tar.gz", "a-1.0.0-A"))
        self.assertEqual(["root: clean (1 hash)"], zig_graph.format_result(result))


class DiscoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.root = Path(self._temp.name)

    def init_repo(self, name: str, files: list[str]) -> Path:
        repo = self.root / name
        repo.mkdir(parents=True)
        subprocess.run(
            ["git", "init", "-q", str(repo)],
            check=True,
            capture_output=True,
            text=True,
        )
        for rel in files:
            path = repo / rel
            write_manifest(path, name="x", deps="")
            (path.parent / "build.zig").write_text("")
        subprocess.run(
            ["git", "-C", str(repo), "add", *files],
            check=True,
            capture_output=True,
            text=True,
        )
        return repo

    def test_discovers_tracked_roots_and_active_nested_builds(self) -> None:
        repo = self.init_repo(
            "alpha",
            [
                "build.zig.zon",
                "tls/integrations/a/build.zig.zon",
                "tls/tests/consumer/build.zig.zon",
                "arch/test/app/build.zig.zon",
                "compress/bench/build.zig.zon",
                "aho-corasick/tools/build.zig.zon",
                "bs/src/new/build.zig.zon",
                "nix/pkgs/fixture/build.zig.zon",
                "utf/docs/slop/results/old/build.zig.zon",
            ],
        )
        (repo / "untracked").mkdir()
        write_manifest(repo / "untracked" / "build.zig.zon")
        self.init_repo("beta", ["build.zig.zon"])
        discovery = zig_graph.discover_roots(self.root)
        self.assertEqual(
            ["alpha", "alpha/tls/integrations/a", "beta"],
            [root.label for root in discovery.roots],
        )
        excluded = {item.label: item.reason for item in discovery.excluded}
        self.assertEqual("test or tool", excluded["alpha/tls/tests/consumer"])
        self.assertEqual("test or tool", excluded["alpha/arch/test/app"])
        self.assertEqual("tool or bench", excluded["alpha/compress/bench"])
        self.assertEqual("tool or bench", excluded["alpha/aho-corasick/tools"])
        self.assertEqual("fixture or template", excluded["alpha/bs/src/new"])
        self.assertEqual("fixture or template", excluded["alpha/nix/pkgs/fixture"])
        self.assertEqual(
            "historical result", excluded["alpha/utf/docs/slop/results/old"]
        )

    def test_root_repo_is_discovered_beside_a_child_checkout(self) -> None:
        subprocess.run(
            ["git", "init", "-q", str(self.root)],
            check=True,
            capture_output=True,
            text=True,
        )
        write_manifest(self.root / "build.zig.zon", name="root", deps="")
        (self.root / "build.zig").write_text("")
        subprocess.run(
            ["git", "-C", str(self.root), "add", "build.zig", "build.zig.zon"],
            check=True,
            capture_output=True,
            text=True,
        )
        child = self.root / "checker"
        child.mkdir()
        subprocess.run(
            ["git", "init", "-q", str(child)],
            check=True,
            capture_output=True,
            text=True,
        )
        discovery = zig_graph.discover_roots(self.root)
        self.assertEqual([self.root.name], [root.label for root in discovery.roots])


class CliCheckTests(GraphTestCase):
    def init_repo(self, manifest: Path) -> None:
        subprocess.run(
            ["git", "init", "-q", str(manifest.parent)],
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            ["git", "-C", str(manifest.parent), "add", "build.zig.zon"],
            check=True,
            capture_output=True,
            text=True,
        )

    def run_check(self, root: Path) -> subprocess.CompletedProcess[str]:
        script = Path(__file__).with_name("update-deps.py")
        return subprocess.run(
            [
                sys.executable,
                str(script),
                "--check",
                "--root",
                str(root),
                "--pkg-dir",
                str(self.pkg_dir),
                "--offline",
            ],
            capture_output=True,
            text=True,
            check=False,
        )

    def test_clean_root_exits_zero_with_summary(self) -> None:
        make_package(
            self.pkg_dir,
            "a-1.0.0-A",
            name="a",
            fingerprint="0x1",
        )
        manifest = self.root_manifest(
            dep_url("a", "https://example.test/a.tar.gz", "a-1.0.0-A")
        )
        self.init_repo(manifest)
        before = manifest.read_text()
        result = self.run_check(self.root_dir)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("root: clean (1 hash)", result.stdout)
        self.assertEqual(before, manifest.read_text())

    def test_split_root_exits_one_and_prints_paths(self) -> None:
        for hash_value, version in (
            ("a-1.0.0-ONE", "1.0.0"),
            ("a-2.0.0-TWO", "2.0.0"),
        ):
            make_package(
                self.pkg_dir,
                hash_value,
                name="a",
                version=version,
                fingerprint="0xA",
            )
        manifest = self.root_manifest(
            dep_url("one", "https://example.test/one.tar.gz", "a-1.0.0-ONE")
            + dep_url("two", "https://example.test/two.tar.gz", "a-2.0.0-TWO")
        )
        self.init_repo(manifest)
        result = self.run_check(self.root_dir)
        self.assertEqual(1, result.returncode, result.stderr)
        self.assertIn("root: SPLIT", result.stdout)
        self.assertIn("a (0x000000000000000a): 2 hashes", result.stdout)
        self.assertIn("root -> one [a-1.0.0-ONE]", result.stdout)
        self.assertIn("root -> two [a-2.0.0-TWO]", result.stdout)

    def test_independent_roots_may_use_different_versions(self) -> None:
        for name, hash_value, version in (
            ("one", "a-1.0.0-ONE", "1.0.0"),
            ("two", "a-2.0.0-TWO", "2.0.0"),
        ):
            repo = self.tmp / name
            repo.mkdir()
            make_package(
                self.pkg_dir,
                hash_value,
                name="a",
                version=version,
                fingerprint="0xA",
            )
            manifest = repo / "build.zig.zon"
            write_manifest(
                manifest,
                name=name,
                deps=dep_url("a", f"https://example.test/{name}.tar.gz", hash_value),
            )
            self.init_repo(manifest)
        result = self.run_check(self.tmp)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("one: clean (1 hash)", result.stdout)
        self.assertIn("two: clean (1 hash)", result.stdout)

    def test_check_rejects_mutating_flags(self) -> None:
        script = Path(__file__).with_name("update-deps.py")
        result = subprocess.run(
            [sys.executable, str(script), "--check", "--commit"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(0, result.returncode)
        self.assertIn("--check is read-only", result.stderr)


if __name__ == "__main__":
    unittest.main()
