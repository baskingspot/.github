"""Tests for incubate.py: the names it accepts and the text it writes."""

import hashlib
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import incubate as inc

SHA = "a" * 40


class NameTest(unittest.TestCase):
    def test_a_good_name_and_matching_directory_pass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            inc.check_name("my-lib", Path(tmp) / "my-lib")

    def test_a_bad_name_is_refused(self) -> None:
        for bad in ("My-Lib", "1lib", "my lib", "-lib", ""):
            with self.assertRaises(SystemExit, msg=bad):
                inc.check_name(bad, Path("/tmp") / (bad or "x"))

    def test_the_directory_must_be_named_for_the_project(self) -> None:
        with self.assertRaises(SystemExit) as caught:
            inc.check_name("mylib", Path("/tmp/other"))
        self.assertIn("zig init", str(caught.exception))

    def test_a_directory_with_files_is_refused_and_an_empty_one_is_not(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "mylib"
            target.mkdir()
            inc.check_name("mylib", target)
            (target / "x").write_text("x")
            with self.assertRaises(SystemExit):
                inc.check_name("mylib", target)


class TopicsTest(unittest.TestCase):
    def test_baseline_topics_are_always_added(self) -> None:
        self.assertEqual(["zig", "zig-lang", "zig-package"], inc.topics_for([]))

    def test_specific_topics_are_added_and_deduplicated(self) -> None:
        self.assertEqual(
            ["zig", "zig-lang", "zig-package", "wasm", "wasi"],
            inc.topics_for(["wasm", "zig", "wasi"]),
        )

    def test_a_bad_topic_is_refused(self) -> None:
        for bad in ("WASM", "wasm stuff", "-wasm", ""):
            with self.assertRaises(SystemExit, msg=bad):
                inc.topics_for([bad])


class PublishTest(unittest.TestCase):
    def test_publish_adds_the_baseline_and_specific_topics(self) -> None:
        calls: list[tuple[str, ...]] = []

        def fake_run(
            *args: str, cwd: Path | None = None, stdin: str | None = None
        ) -> str:
            calls.append(args)
            if args[:3] == ("git", "cat-file", "commit"):
                return "gpgsig"
            return ""

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(inc, "step"),
            patch.object(inc, "run", side_effect=fake_run),
        ):
            inc.publish(
                "mylib",
                Path(tmp),
                "Does a thing.",
                False,
                inc.topics_for(["wasm", "wasi"]),
            )
        edits = [args for args in calls if args[:3] == ("gh", "repo", "edit")]
        self.assertEqual(1, len(edits))
        self.assertEqual(
            (
                "gh",
                "repo",
                "edit",
                "baskingspot/mylib",
                "--add-topic",
                "zig",
                "--add-topic",
                "zig-lang",
                "--add-topic",
                "zig-package",
                "--add-topic",
                "wasm",
                "--add-topic",
                "wasi",
            ),
            edits[0],
        )


class ScaffoldTest(unittest.TestCase):
    def test_scaffold_does_not_write_actionlint_config(self) -> None:
        written: list[str] = []
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(inc, "step"),
            patch.object(inc, "run", return_value=""),
            patch.object(inc, "patch_zig_init"),
            patch.object(
                inc,
                "write",
                side_effect=lambda _directory, rel, _text: written.append(rel),
            ),
        ):
            inc.scaffold(
                "mylib",
                Path(tmp) / "mylib",
                "Does a thing.",
                "v1.2.3",
                SHA,
                "github:baskingspot/nix#zig-library",
            )
        self.assertNotIn(".github/actionlint.yaml", written)
        self.assertIn(".github/workflows/ci.yml", written)
        self.assertIn(".github/workflows/release.yml", written)
        self.assertIn(".github/workflows/zizmor.yml", written)


class WorkflowLintTest(unittest.TestCase):
    def test_generated_workflows_pass_stock_actionlint_without_config(self) -> None:
        actionlint = shutil.which("actionlint")
        if actionlint is None:
            self.skipTest("actionlint is not on PATH")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            workflows = root / ".github" / "workflows"
            workflows.mkdir(parents=True)
            (workflows / "ci.yml").write_text(
                inc.render_ci(SHA, "v1.2.3"), encoding="utf-8"
            )
            (workflows / "release.yml").write_text(
                inc.render_release(SHA, "v1.2.3"), encoding="utf-8"
            )
            (workflows / "zizmor.yml").write_text(
                inc.render_zizmor(SHA, "v1.2.3"), encoding="utf-8"
            )
            result = subprocess.run(
                [actionlint],
                cwd=root,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class TextTest(unittest.TestCase):
    def test_the_license_names_the_contributors_not_a_person(self) -> None:
        text = inc.render_license(2026)
        self.assertIn("Copyright (c) 2026 baskingspot contributors", text)
        self.assertTrue(text.startswith("MIT License"))
        self.assertNotIn("Robenolt", text)

    def test_the_readme_says_it_is_unstable(self) -> None:
        text = inc.render_readme("mylib", "Does a thing.")
        self.assertTrue(text.startswith("# mylib\n\nDoes a thing."))
        self.assertIn("incubating", text)

    def test_the_justfile_follows_the_house_style(self) -> None:
        text = inc.render_justfile("mylib", "Does a thing.")
        self.assertIn("[private]\ndefault:", text)
        self.assertIn("ci: test bench-smoke lint", text)
        self.assertIn("\n    baskingspot-lint src\n", text)
        self.assertIn("zig build bench -- {{ ARGS }}", text)
        self.assertIn("zig build bench -- --benchtime=8x --count=1 --no-env", text)
        self.assertEqual(text.count('[group("bench")]'), 2)
        for recipe in ("test", "bench", "bench-smoke", "lint", "fmt", "ci"):
            self.assertRegex(
                text, rf'\[doc\("[^"]+"\)\]\n\[group\("[a-z]+"\)\]\n{recipe}'
            )

    def test_the_bench_placeholder_is_honest_and_registers_a_row(self) -> None:
        text = inc.render_bench("my-lib")
        self.assertIn("Placeholder benchmark suite", text)
        self.assertIn("Replace these rows", text)
        self.assertIn("pub fn benchmarkMain(b: *testingx.B) !void {", text)
        self.assertIn('try b.add("Placeholder/Add", benchmarkAdd);', text)
        self.assertIn('const my_lib = @import("my_lib");', text)
        self.assertIn("my_lib.add(", text)

    def test_the_ziglint_config_keeps_the_house_line_length(self) -> None:
        # A path that does not exist is a ziglint error, so the list holds only
        # what `zig init` writes.
        self.assertEqual(
            inc.ZIGLINT,
            ".{\n"
            '    .paths = .{ "build.zig", "src" },\n'
            "    .rules = .{\n"
            "        .Z024 = .{ .max_length = 100 },\n"
            "    },\n"
            "}\n",
        )

    def test_the_workflows_pin_the_gh_actions_release_by_sha_with_its_tag(self) -> None:
        for text in (
            inc.render_ci(SHA, "v1.2.3"),
            inc.render_zizmor(SHA, "v1.2.3"),
            inc.render_release(SHA, "v1.2.3"),
        ):
            self.assertIn(f"@{SHA} # v1.2.3", text)
            self.assertIn("permissions: {}", text)
        self.assertIn("secrets.CACHIX_AUTH_TOKEN", inc.render_ci(SHA, "v1.2.3"))
        self.assertNotIn("ubuntu-latest", inc.render_ci(SHA, "v1.2.3"))

    def test_the_release_caller_grants_actions_read_for_the_ci_guard(self) -> None:
        text = inc.render_release(SHA, "v1.2.3")
        self.assertIn("      actions: read\n      contents: write\n", text)

    def test_agents_md_names_the_repo_and_the_settings_rule(self) -> None:
        text = inc.render_agents("mylib", "Does a thing.")
        self.assertIn("baskingspot/mylib", text)
        self.assertIn("just settings", text)
        self.assertIn("A change to a hot path brings its benchmark rows.", text)


class UnchangedTest(unittest.TestCase):
    """The rendered text is the bytes every single-version repo was created
    from.

    These are the bytes every single-version repo was created from. A
    deliberate change to the single-version template updates a hash here in
    the same commit, so the change is visible in the diff rather than assumed.
    """

    def test_the_single_version_justfile_is_byte_identical(self) -> None:
        text = inc.render_justfile("mylib", "Does a thing.")
        self.assertEqual(
            hashlib.sha256(text.encode()).hexdigest(),
            "93f57a1aa1fa6da6eff2d9eb1a05e665b5ca5422dd24fa3a7a292db7ac55df74",
        )
        self.assertNotIn("check: test", text)
        self.assertIn("\n    ziglint\n", text)

    def test_the_single_version_agents_md_is_byte_identical(self) -> None:
        text = inc.render_agents("mylib", "Does a thing.")
        self.assertEqual(
            hashlib.sha256(text.encode()).hexdigest(),
            "1e03b5b926bac732a54e1079c84e641327c03e5be4ffb4ecd23e684e747ff8e2",
        )


class LatestReleaseTests(unittest.TestCase):
    def test_newest_tag_orders_versions_numerically(self) -> None:
        tags = [
            {"name": "v0.9.0", "commit": {"sha": "a"}},
            {"name": "v0.17.0", "commit": {"sha": "b"}},
            {"name": "v0.10.0", "commit": {"sha": "c"}},
        ]
        self.assertEqual(inc.newest_tag(tags), ("v0.17.0", "b"))

    def test_latest_release_reads_the_tags_endpoint(self) -> None:
        tags = [
            {"name": "v0.14.1", "commit": {"sha": "old"}},
            {"name": "v0.17.0", "commit": {"sha": "new"}},
        ]
        with patch.object(inc, "run", return_value=json.dumps(tags)) as run:
            self.assertEqual(inc.latest_release(), ("v0.17.0", "new"))
        run.assert_called_once_with(
            "gh", "api", "repos/baskingspot/gh-actions/tags?per_page=100"
        )


class TemplateTest(unittest.TestCase):
    def test_the_template_is_the_single_version_library(self) -> None:
        self.assertEqual(inc.template_ref(None), "github:baskingspot/nix#zig-library")
        self.assertEqual(
            inc.template_ref("/tmp/nix#zig-library"),
            "/tmp/nix#zig-library",
        )


class ZigInitTest(unittest.TestCase):
    """The fix-ups for the tree `zig init` writes."""

    ROOT_ZIG = (
        "//! By convention, root.zig is the root source file when making a package.\n"
        'const std = @import("std");\n'
        "const Io = std.Io;\n"
        "\n"
        "/// Explain the function below.\n"
        'try writer.print("Run `zig build test` to run the tests.\\n", .{});\n'
        "\n"
        'test "basic add functionality" {\n'
        "    try std.testing.expect(add(3, 7) == 10);\n"
        "}\n"
    )
    # What `zig init` in Zig 0.17 writes.
    MAIN_ZIG = (
        'const std = @import("std");\n'
        "const Io = std.Io;\n"
        "\n"
        'const mylib = @import("mylib");\n'
        "\n"
        "pub fn main(init: std.process.Init) !void {\n"
        "    // Prints to stderr, unbuffered, ignoring potential errors.\n"
        '    std.debug.print("All your {s} are belong to us.\\n", .{"codebase"});\n'
        "\n"
        "    const arena: std.mem.Allocator = init.arena.allocator();\n"
        "\n"
        "    // Try command `zig build test --fuzz -Doptimize=ReleaseFast` to see if "
        "it manages to fail this test case!\n"
        "}\n"
        "\n"
        'test "one" {\n'
        "    const gpa = std.testing.allocator;\n"
        "    try std.testing.expectEqual(@as(i32, 42), 42);\n"
        "}\n"
        "\n"
        'test "two" {\n'
        "    try std.testing.fuzz({}, testOne, .{});\n"
        "    const gpa = std.testing.allocator;\n"
        "    try std.testing.expectEqualSlices(u8, &.{}, &.{});\n"
        "}\n"
        "fn testOne(context: void, smith: *std.testing.Smith) !void {\n"
        "    _ = context;\n"
        "    _ = smith;\n"
        "}\n"
    )
    ZON = (
        "    // `zig build --fetch` can be used to fetch all dependencies of a "
        "package, recursively.\n"
        "    .dependencies = .{\n"
        "        // See `zig fetch --save <url>` for a command-line interface for "
        "adding dependencies.\n"
        "    },\n"
    )
    BUILD_ZIG = """const std = @import("std");

pub fn build(b: *std.Build) void {
    const target = b.standardTargetOptions(.{});
    const optimize = b.standardOptimizeOption(.{});

    const mod = b.addModule("mylib", .{
        .root_source_file = b.path("src/root.zig"),
        .target = target,
    });

    // Here we define an executable. An executable needs to have a root module
    // which needs to expose a `main` function.
    const exe = b.addExecutable(.{
        .name = "mylib",
    });

    const mod_tests = b.addTest(.{
        .root_module = mod,
    });

    const run_mod_tests = b.addRunArtifact(mod_tests);

    const exe_tests = b.addTest(.{
        .root_module = exe.root_module,
    });

    const run_exe_tests = b.addRunArtifact(exe_tests);

    const test_step = b.step("test", "Run tests");
    test_step.dependOn(&run_mod_tests.step);
    test_step.dependOn(&run_exe_tests.step);
}
"""

    def make_tree(self, root: Path) -> None:
        (root / "src").mkdir(parents=True)
        (root / "src" / "root.zig").write_text(self.ROOT_ZIG)
        (root / "src" / "main.zig").write_text(self.MAIN_ZIG)
        (root / "build.zig").write_text(self.BUILD_ZIG)
        (root / "build.zig.zon").write_text(self.ZON)

    def test_the_doc_comment_is_separated_from_the_import_block(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_tree(root)
            inc.patch_zig_init(root, "mylib")
            lines = (root / "src" / "root.zig").read_text().splitlines()
            self.assertEqual(
                lines[0],
                "//! By convention, root.zig is the root source file when making a package.",
            )
            self.assertEqual(lines[1], "")
            self.assertEqual(lines[2], 'const std = @import("std");')

    def test_the_print_without_placeholders_becomes_a_write_all(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_tree(root)
            inc.patch_zig_init(root, "mylib")
            text = (root / "src" / "root.zig").read_text()
            self.assertIn("writer.writeAll(", text)
            self.assertNotIn("writer.print(", text)

    def test_the_long_comment_is_wrapped_to_the_house_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_tree(root)
            inc.patch_zig_init(root, "mylib")
            text = (root / "src" / "main.zig").read_text()
            self.assertIn("-Doptimize=fast", text)
            self.assertNotIn("ReleaseFast", text)
            lines = text.splitlines()
            self.assertLessEqual(max(len(line.encode()) for line in lines), 100)

    def test_std_uses_become_bare_aliases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_tree(root)
            inc.patch_zig_init(root, "mylib")
            root_text = (root / "src" / "root.zig").read_text()
            main_text = (root / "src" / "main.zig").read_text()
            self.assertIn("const testing = std.testing;", root_text)
            self.assertIn("try testing.expect(", root_text)
            self.assertNotIn("std.testing.", root_text)
            self.assertIn("const Allocator = std.mem.Allocator;", main_text)
            self.assertIn("const testing = std.testing;", main_text)
            self.assertIn("const print = std.debug.print;", main_text)
            self.assertNotIn("std.testing.", main_text)
            self.assertIn("const arena: Allocator = init.arena.allocator();", main_text)
            self.assertIn('    print("All your {s} are belong to us.', main_text)

    def test_the_build_zig_wires_the_runner_and_the_bench(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_tree(root)
            inc.patch_zig_init(root, "mylib")
            text = (root / "build.zig").read_text()
            self.assertIn("pub fn build(b: *std.Build) !void {", text)
            self.assertIn("if (b.pkg_hash.len != 0) return;", text)
            self.assertIn('b.dependencyLazy("testingx"', text)
            self.assertIn(".mode = .simple", text)
            self.assertEqual(text.count(".test_runner = test_runner,"), 2)
            self.assertIn("testingx.addBench(b, .{", text)
            self.assertIn(".optimize = .fast,", text)
            self.assertIn('.root_source_file = b.path("src/bench.zig"),', text)
            self.assertIn('.{ .name = "mylib", .module = bench_mod }', text)
            self.assertIn("run_bench.addPassthruArgs();", text)
            self.assertLess(
                text.index("if (b.pkg_hash.len != 0) return;"),
                text.index("b.addExecutable"),
            )

    def test_testingx_is_a_lazy_dependency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_tree(root)
            inc.patch_zig_init(root, "mylib")
            text = (root / "build.zig.zon").read_text()
            self.assertIn(f'.url = "{inc.TESTINGX_URL}",', text)
            self.assertIn(f'.hash = "{inc.TESTINGX_HASH}",', text)
            self.assertIn(".lazy = true,", text)
            self.assertTrue(
                inc.TESTINGX_URL.startswith("https://baskingspot.dev/testingx/v")
            )
            self.assertTrue(inc.TESTINGX_URL.endswith(".tar.gz"))

    def test_the_fetch_comment_names_the_all_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_tree(root)
            inc.patch_zig_init(root, "mylib")
            text = (root / "build.zig.zon").read_text()
            self.assertIn("`zig build --fetch=all`", text)
            self.assertNotIn("`zig build --fetch`", text)

    def test_a_tree_zig_did_not_write_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src").mkdir()
            (root / "src" / "root.zig").write_text("// nothing to patch\n")
            (root / "build.zig").write_text("pub fn build() void {}\n")
            with self.assertRaises(SystemExit):
                inc.patch_zig_init(root)


if __name__ == "__main__":
    unittest.main()
