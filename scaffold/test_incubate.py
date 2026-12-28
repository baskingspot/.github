"""Tests for incubate.py: the names it accepts and the text it writes."""

import hashlib
import json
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
        self.assertIn("ci: test lint", text)
        for recipe in ("test", "lint", "fmt", "ci"):
            self.assertRegex(
                text, rf'\[doc\("[^"]+"\)\]\n\[group\("[a-z]+"\)\]\n{recipe}'
            )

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
        for text in (inc.render_ci(SHA, "v1.2.3"), inc.render_zizmor(SHA, "v1.2.3")):
            self.assertIn(f"@{SHA} # v1.2.3", text)
            self.assertIn("permissions: {}", text)
        self.assertIn("secrets.CACHIX_AUTH_TOKEN", inc.render_ci(SHA, "v1.2.3"))
        self.assertNotIn("ubuntu-latest", inc.render_ci(SHA, "v1.2.3"))

    def test_agents_md_names_the_repo_and_the_settings_rule(self) -> None:
        text = inc.render_agents("mylib", "Does a thing.")
        self.assertIn("baskingspot/mylib", text)
        self.assertIn("just settings", text)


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
            "c790bb583c4e60e640c17725d8d67d6d015a3a770b3136aac927780ca2ac7127",
        )
        self.assertNotIn("check: test", text)
        self.assertIn("\n    ziglint\n", text)

    def test_the_single_version_agents_md_is_byte_identical(self) -> None:
        text = inc.render_agents("mylib", "Does a thing.")
        self.assertEqual(
            hashlib.sha256(text.encode()).hexdigest(),
            "70db91027f38298040df0724e0c5b46392d3aa41348003aabc492c975df90706",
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
        'try writer.print("Run `zig build test` to run the tests.\\n", .{});\n'
    )
    # What `zig init` in Zig 0.17 writes.
    MAIN_ZIG = (
        "    // Try command `zig build test --fuzz -Doptimize=ReleaseFast` to see if "
        "it manages to fail this test case!\n"
    )
    ZON = (
        "    // `zig build --fetch` can be used to fetch all dependencies of a "
        "package, recursively.\n"
    )

    def make_tree(self, root: Path) -> None:
        (root / "src").mkdir(parents=True)
        (root / "src" / "root.zig").write_text(self.ROOT_ZIG)
        (root / "src" / "main.zig").write_text(self.MAIN_ZIG)
        (root / "build.zig").write_text("pub fn build(b: *std.Build) void {}\n")
        (root / "build.zig.zon").write_text(self.ZON)

    def test_the_doc_comment_is_separated_from_the_import_block(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_tree(root)
            inc.patch_zig_init(root)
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
            inc.patch_zig_init(root)
            text = (root / "src" / "root.zig").read_text()
            self.assertIn("writer.writeAll(", text)
            self.assertNotIn("writer.print(", text)

    def test_the_long_comment_is_wrapped_to_the_house_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_tree(root)
            inc.patch_zig_init(root)
            text = (root / "src" / "main.zig").read_text()
            self.assertIn("-Doptimize=fast", text)
            self.assertNotIn("ReleaseFast", text)
            lines = text.splitlines()
            self.assertEqual(len(lines), 2)
            self.assertLessEqual(max(len(line.encode()) for line in lines), 100)

    def test_the_build_zig_is_left_alone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_tree(root)
            before = (root / "build.zig").read_text()
            inc.patch_zig_init(root)
            self.assertEqual((root / "build.zig").read_text(), before)

    def test_the_fetch_comment_names_the_all_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_tree(root)
            inc.patch_zig_init(root)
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
