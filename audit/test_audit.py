"""Tests for the pure parts of audit.py."""

import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch


def _load() -> Any:
    """audit.py by path: `import audit` can mean the audit/ directory."""
    spec = importlib.util.spec_from_file_location(
        "audit_script", Path(__file__).with_name("audit.py")
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up here
    spec.loader.exec_module(module)
    return module


audit = _load()

NOW = datetime(2026, 10, 17, tzinfo=UTC)


def repo(stage: str | None, created: str) -> dict[str, object]:
    return {
        "custom_properties": {"stage": stage} if stage else {},
        "created_at": created,
    }


class StageTest(unittest.TestCase):
    def test_a_stable_repo_is_audited(self) -> None:
        self.assertIsNone(
            audit.stage_finding("r", repo("stable", "2026-01-01T00:00:00Z"), NOW)
        )

    def test_a_repo_with_no_stage_counts_as_stable(self) -> None:
        self.assertIsNone(
            audit.stage_finding("r", repo(None, "2026-01-01T00:00:00Z"), NOW)
        )

    def test_a_new_incubating_repo_is_only_noted(self) -> None:
        finding = audit.stage_finding(
            "r", repo("incubating", "2026-10-01T00:00:00Z"), NOW
        )
        assert finding is not None
        self.assertEqual(finding.level, "info")
        self.assertIn("not audited", finding.message)

    def test_an_old_incubating_repo_is_a_warning(self) -> None:
        finding = audit.stage_finding(
            "r", repo("incubating", "2026-06-01T00:00:00Z"), NOW
        )
        assert finding is not None
        self.assertEqual(finding.level, "warn")
        self.assertIn("incubating for", finding.message)

    def test_a_mirror_is_never_a_warning_however_old(self) -> None:
        finding = audit.stage_finding("r", repo("mirror", "2025-01-01T00:00:00Z"), NOW)
        assert finding is not None
        self.assertEqual(finding.level, "info")

    def test_the_ideas_tracker_is_not_audited(self) -> None:
        finding = audit.exempt_finding(
            "ideas", repo("incubating", "2026-10-01T00:00:00Z"), NOW
        )
        assert finding is not None
        self.assertEqual(finding.level, "info")
        self.assertIn("issue tracker", finding.message)

    def test_the_ideas_tracker_skips_the_incubation_clock(self) -> None:
        finding = audit.exempt_finding(
            "ideas", repo("incubating", "2025-01-01T00:00:00Z"), NOW
        )
        assert finding is not None
        self.assertEqual(finding.level, "info")
        self.assertNotIn("incubating for", finding.message)


class PhraseTests(unittest.TestCase):
    def test_reserved_seats_are_found_singular_and_plural(self) -> None:
        self.assertEqual(
            audit.phrase_hits("Any other level is a Reserved Seat."), ["reserved seat"]
        )
        self.assertEqual(
            audit.phrase_hits("Three reserved seats, one empty seat."),
            ["reserved seat", "empty seat"],
        )

    def test_plain_text_and_lookalikes_are_clean(self) -> None:
        self.assertEqual(audit.phrase_hits("Take a seat. The seats are reserved."), [])
        self.assertEqual(audit.phrase_hits("unreserved seating"), [])


if __name__ == "__main__":
    unittest.main()


class TopicTests(unittest.TestCase):
    def test_a_zig_repo_carries_zig_and_zig_lang(self) -> None:
        self.assertEqual(
            audit.missing_topics(zig=True, package=False, topics=["zig"]), ["zig-lang"]
        )
        self.assertEqual(
            audit.missing_topics(zig=True, package=False, topics=["zig", "zig-lang"]),
            [],
        )

    def test_a_zig_package_also_carries_zig_package(self) -> None:
        self.assertEqual(
            audit.missing_topics(zig=True, package=True, topics=["zig", "zig-lang"]),
            ["zig-package"],
        )

    def test_specific_topics_are_allowed_on_top(self) -> None:
        self.assertEqual(
            audit.missing_topics(
                zig=True,
                package=True,
                topics=["zig", "zig-lang", "zig-package", "zstd"],
            ),
            [],
        )

    def test_a_repo_that_is_not_zig_needs_none_of_them(self) -> None:
        self.assertEqual(
            audit.missing_topics(zig=False, package=False, topics=["nix"]), []
        )

    def test_audit_reports_drift_from_topics_json(self) -> None:
        repo = audit.Repo("markdown", {}, Path("/nonexistent"))
        audit.check_topics(repo, ["zig", "zig-lang", "zig-package"])
        errors = [
            f for f in repo.findings if f.check == "topics" and f.level == "error"
        ]
        self.assertEqual(1, len(errors))
        self.assertIn("commonmark", errors[0].message)

    def test_audit_reports_a_repo_missing_from_topics_json(self) -> None:
        repo = audit.Repo("brand-new", {}, Path("/nonexistent"))
        audit.check_topics(repo, ["zig"])
        errors = [
            f for f in repo.findings if f.check == "topics" and f.level == "error"
        ]
        self.assertEqual(1, len(errors))
        self.assertIn("not in audit/topics.json", errors[0].message)


class LicenseTests(unittest.TestCase):
    def test_mit_and_apache_texts_match_their_spdx_id(self) -> None:
        self.assertTrue(
            audit.license_text_matches("MIT", "MIT License\n\nCopyright ...")
        )
        self.assertTrue(
            audit.license_text_matches("Apache-2.0", "Apache License\nVersion 2.0")
        )
        self.assertFalse(
            audit.license_text_matches("MIT", "Apache License\nVersion 2.0")
        )
        self.assertFalse(audit.license_text_matches("BSD-3-Clause", "anything"))


class ReleaseTests(unittest.TestCase):
    def test_a_tag_with_a_changelog_section_and_matching_manifest_is_clean(
        self,
    ) -> None:
        self.assertEqual(
            audit.release_findings(
                "0.2.0",
                "## [Unreleased]\n\n## [0.2.0] - 2026-10-19\n",
                '.version = "0.2.0",',
            ),
            [],
        )

    def test_a_tag_without_its_changelog_section_is_an_error(self) -> None:
        errors = audit.release_findings(
            "0.2.0", "## [Unreleased]\n", '.version = "0.2.0",'
        )
        self.assertEqual(len(errors), 1)
        self.assertIn("no `## [0.2.0]` section", errors[0])

    def test_a_manifest_that_disagrees_with_the_tag_is_an_error(self) -> None:
        errors = audit.release_findings("0.2.0", "## [0.2.0]\n", '.version = "0.1.0",')
        self.assertEqual(len(errors), 1)
        self.assertIn("says 0.1.0", errors[0])

    def test_a_manifest_without_a_version_is_an_error(self) -> None:
        errors = audit.release_findings("0.2.0", "## [0.2.0]\n", "")
        self.assertEqual(len(errors), 1)
        self.assertIn("no .version field", errors[0])

    def test_a_repo_without_a_changelog_or_a_manifest_is_clean(self) -> None:
        self.assertEqual(audit.release_findings("0.13.3", None, None), [])


class AboutTextTests(unittest.TestCase):
    def test_inline_code_does_not_separate_the_about_from_the_readme(self) -> None:
        self.assertEqual(
            audit.normal("Flags: `-xvf`, and a `while` loop."),
            audit.normal("Flags: -xvf, and a while loop."),
        )


class ReadmeHeadingTests(unittest.TestCase):
    GOOD = "\n".join(f"## {h}\n" for h in audit.README_SECTIONS)

    def test_the_house_order_is_clean(self) -> None:
        self.assertEqual(audit.readme_heading_findings(self.GOOD), [])

    def test_an_extra_section_is_an_error(self) -> None:
        text = self.GOOD.replace("## Install", "## Design\n\n## Install")
        findings = audit.readme_heading_findings(text)
        self.assertEqual(len(findings), 1)
        self.assertIn("## Design", findings[0])

    def test_sections_out_of_order_are_an_error(self) -> None:
        text = self.GOOD.replace("Install", "TMP").replace("Documentation", "Install")
        text = text.replace("TMP", "Documentation")
        self.assertIn("out of order", " ".join(audit.readme_heading_findings(text)))

    def test_a_missing_section_is_an_error(self) -> None:
        text = self.GOOD.replace("## Work on it\n", "")
        self.assertEqual(
            audit.readme_heading_findings(text),
            ["README has no `## Work on it`"],
        )

    def test_a_heading_inside_a_code_fence_is_ignored(self) -> None:
        text = self.GOOD + "\n```sh\n## not a heading\n```\n"
        self.assertEqual(audit.readme_heading_findings(text), [])


class ChapterListTests(unittest.TestCase):
    GUIDE = (
        "Tagline.\n\n- [Parsing](#parsing): one.\n- [Limits](#limits): two.\n\n"
        "# Getting started\n\n## Install\n\n# Parsing\n\n# Limits\n"
    )
    README = (
        "## What is in it\n\n- [Parsing](https://baskingspot.dev/x/#parsing): one.\n\n"
        "## Install\n"
    )

    def findings(self, readme: str, guide: str) -> list[str]:
        return audit.chapter_list_findings("x", readme, guide)

    def test_matching_lists_are_clean(self) -> None:
        self.assertEqual(self.findings(self.README, self.GUIDE), [])

    def test_a_chapter_missing_from_the_guide_list_is_an_error(self) -> None:
        guide = self.GUIDE.replace("- [Parsing](#parsing): one.\n", "")
        self.assertIn("`#parsing`", " ".join(self.findings(self.README, guide)))

    def test_a_readme_link_to_nothing_is_an_error(self) -> None:
        readme = self.README.replace("#parsing", "#parsin")
        self.assertIn("`#parsin`", " ".join(self.findings(readme, self.GUIDE)))

    def test_a_readme_without_a_chapter_bullet_is_an_error(self) -> None:
        guide = self.GUIDE.replace("# Limits\n", "# Parsing again\n\n# Limits\n", 1)
        guide = guide.replace(
            "- [Limits](#limits)",
            "- [Parsing again](#parsing-again): x.\n- [Limits](#limits)",
        )
        self.assertIn("`#parsing-again`", " ".join(self.findings(self.README, guide)))

    def test_a_guide_without_getting_started_is_an_error(self) -> None:
        self.assertEqual(len(self.findings(self.README, "# Parsing\n")), 1)

    def test_a_guide_with_getting_started_as_a_section_is_an_error(self) -> None:
        guide = self.GUIDE.replace("# Getting started", "## Getting started")
        self.assertEqual(
            self.findings(self.README, guide),
            ["the guide has no `# Getting started` chapter"],
        )

    def test_a_chapter_written_as_a_section_is_not_a_chapter(self) -> None:
        guide = self.GUIDE.replace("# Parsing", "## Parsing")
        findings = self.findings(self.README, guide)
        self.assertIn(
            "links `#parsing`, which is a `##` section, not a `#` chapter",
            " ".join(findings),
        )


class SplitFrontMatterTests(unittest.TestCase):
    ROOT = '+++\ntitle = "Quickstart"\ntemplate = "quickstart.html"\n+++\n'
    GUIDE = '+++\ntitle = "Guide"\ntemplate = "index.html"\n+++\n'

    def test_the_split_pages_carry_the_house_title_and_template(self) -> None:
        self.assertEqual(audit.split_front_matter_findings(self.ROOT, self.GUIDE), [])

    def test_invalid_toml_reports_the_page(self) -> None:
        for root in ("", self.ROOT.replace("title =", "title ==")):
            findings = audit.split_front_matter_findings(root, self.GUIDE)
            self.assertEqual(len(findings), 1)
            self.assertIn("docs/content/_index.md", findings[0])

    def test_a_wrong_guide_title_is_an_error(self) -> None:
        guide = self.GUIDE.replace('title = "Guide"', 'title = "Docs"')
        findings = audit.split_front_matter_findings(self.ROOT, guide)
        self.assertEqual(len(findings), 1)
        self.assertIn("docs/content/guide/_index.md", findings[0])
        self.assertIn("Guide", findings[0])

    def test_a_missing_quickstart_template_is_an_error(self) -> None:
        root = '+++\ntitle = "Quickstart"\n+++\n'
        findings = audit.split_front_matter_findings(root, self.GUIDE)
        self.assertEqual(len(findings), 1)
        self.assertIn("docs/content/_index.md", findings[0])
        self.assertIn("quickstart.html", findings[0])


class SplitGuideTests(unittest.TestCase):
    ROOT = (
        "+++\n"
        'title = "Quickstart"\n'
        'template = "quickstart.html"\n'
        "+++\n\n"
        "# Build widgets.\n\n"
        "Run the starter and get a widget.\n\n"
        "## Install\n\n"
        "Install it with Zig 0.17.\n\n"
        "## Run the extension\n\n"
        "Run it.\n\n"
        "## Test and stop\n\n"
        "Test it.\n\n"
        "Try [parsing](guide/#parsing), [pick a format](guide/#pick-a-format) "
        "or the [API reference](api/).\n"
    )
    GUIDE = (
        "+++\n"
        'title = "Guide"\n'
        'template = "index.html"\n'
        "+++\n\n"
        "# Getting started\n\n"
        "[Run the first widget](../#install) or look up a symbol in the "
        "[API reference](../api/).\n\n"
        "# Parsing\n\n"
        "## Pick a format\n\n"
        "Text.\n\n"
        "# Limits\n\n"
        "Not implemented: none.\n"
    )
    README = (
        "<h1>\n"
        '  <img src="docs/static/logo.svg" alt="x">\n'
        "</h1>\n\n"
        "Build widgets.\n\n"
        "## What is in it\n\n"
        "- [Pick a format](https://baskingspot.dev/x/guide/#pick-a-format): two.\n"
        "- [Parsing](https://baskingspot.dev/x/guide/#parsing): one.\n\n"
        "## Install\n"
    )

    def findings(self, readme: str, root: str, guide: str) -> list[str]:
        return audit.split_guide_findings("x", readme, root, guide)

    def test_a_split_guide_with_selected_headings_is_clean(self) -> None:
        self.assertEqual(
            self.findings(self.README, self.ROOT, self.GUIDE),
            [],
        )

    def test_a_quickstart_headline_that_differs_from_the_tagline_is_an_error(
        self,
    ) -> None:
        root = self.ROOT.replace("# Build widgets.", "# Build something else.")
        findings = self.findings(self.README, root, self.GUIDE)
        self.assertIn("not the tagline", " ".join(findings))

    def test_a_quickstart_without_a_headline_is_an_error(self) -> None:
        root = self.ROOT.replace("# Build widgets.", "Build widgets.")
        findings = self.findings(self.README, root, self.GUIDE)
        self.assertIn("no `#` tagline headline", " ".join(findings))

    def test_a_readme_link_to_nothing_is_an_error(self) -> None:
        readme = self.README.replace("#parsing", "#parsin")
        findings = self.findings(readme, self.ROOT, self.GUIDE)
        self.assertIn("`#parsin`", " ".join(findings))

    def test_a_quickstart_link_to_nothing_is_an_error(self) -> None:
        root = self.ROOT.replace("guide/#pick-a-format", "guide/#missing")
        findings = self.findings(self.README, root, self.GUIDE)
        self.assertIn("docs/content/_index.md", " ".join(findings))
        self.assertIn("`#missing`", " ".join(findings))

    def test_a_split_guide_with_getting_started_as_a_section_is_an_error(self) -> None:
        guide = self.GUIDE.replace("# Getting started", "## Getting started")
        self.assertEqual(
            self.findings(self.README, self.ROOT, guide),
            ["the guide has no `# Getting started` chapter"],
        )

    def test_a_parent_link_to_a_missing_quickstart_heading_is_an_error(self) -> None:
        guide = self.GUIDE.replace("../#install", "../#install-missing")
        findings = self.findings(self.README, self.ROOT, guide)
        self.assertIn("`../#install-missing`", " ".join(findings))


class InstallCommandTests(unittest.TestCase):
    def test_a_released_library_installs_through_the_site(self) -> None:
        line = "zig fetch --save https://baskingspot.dev/cli/v0.1.0.tar.gz\n"
        self.assertEqual(
            audit.install_findings("cli", "0.1.0", line, line),
            [],
        )

    def test_the_old_git_form_is_an_error_once_released(self) -> None:
        line = "zig fetch --save git+https://github.com/baskingspot/cli\n"
        errors = audit.install_findings("cli", "0.1.0", line, line)
        self.assertEqual(len(errors), 2)
        self.assertIn("README.md", errors[0])
        self.assertIn("https://baskingspot.dev/cli/v0.1.0.tar.gz", errors[0])

    def test_a_repo_without_an_install_line_is_not_flagged(self) -> None:
        self.assertEqual(audit.install_findings("cli", "0.1.0", "# cli\n", ""), [])

    def test_prose_mentioning_the_command_is_not_an_install_line(self) -> None:
        guide = (
            "A tool that adds its own checks can run ziglint's rules itself. Add the\n"
            "package with `zig fetch --save`, and import its module in `build.zig`:\n"
        )
        self.assertEqual(audit.install_findings("ziglint", "0.13.2", "", guide), [])

    def test_an_indented_command_line_is_checked(self) -> None:
        line = "    zig fetch --save git+https://github.com/baskingspot/cli\n"
        errors = audit.install_findings("cli", "0.1.0", line, "")
        self.assertEqual(len(errors), 1)
        self.assertIn("README.md", errors[0])

    def test_a_program_has_no_library_install_url(self) -> None:
        line = "zig fetch --save git+https://github.com/baskingspot/ziglint\n"
        self.assertEqual(
            audit.install_findings("ziglint", "0.13.2", line, line, program=True),
            [],
        )


class ZigVersionTests(unittest.TestCase):
    README = (
        "## Install\n\n"
        "```sh\nzig fetch --save git+https://github.com/baskingspot/cli\n```\n\n"
        "`cli` builds with Zig 0.17.\n"
    )
    GUIDE = (
        "# Getting started\n\n"
        "## Install\n\n"
        "Install it.\n\n"
        "`cli` builds with Zig 0.17.\n\n"
        "## Import it\n\n"
        "Nothing here.\n"
    )

    def test_a_matching_major_minor_is_clean(self) -> None:
        self.assertEqual(
            audit.zig_version_findings("0.17", self.README, self.GUIDE), []
        )

    def test_the_patch_version_may_differ(self) -> None:
        readme = self.README.replace("Zig 0.17", "Zig 0.17.1 or later")
        self.assertEqual(audit.zig_version_findings("0.17", readme, self.GUIDE), [])

    def test_a_different_major_minor_is_an_error(self) -> None:
        readme = self.README.replace("Zig 0.17", "Zig 0.16")
        errors = audit.zig_version_findings("0.17", readme, self.GUIDE)
        self.assertEqual(len(errors), 1)
        self.assertIn("README.md", errors[0])
        self.assertIn("Zig 0.16", errors[0])
        self.assertIn("Zig 0.17", errors[0])

    def test_a_missing_version_sentence_is_an_error(self) -> None:
        guide = "# Getting started\n\n## Install\n\nInstall it.\n"
        errors = audit.zig_version_findings("0.17", self.README, guide)
        self.assertEqual(len(errors), 1)
        self.assertIn("docs/content/_index.md", errors[0])
        self.assertIn("does not name", errors[0])

    def test_the_version_must_be_in_the_last_sentence(self) -> None:
        readme = self.README.replace(
            "`cli` builds with Zig 0.17.\n",
            "`cli` builds with Zig 0.17. It has one dependency.\n",
        )
        errors = audit.zig_version_findings("0.17", readme, self.GUIDE)
        self.assertEqual(len(errors), 1)
        self.assertIn("README.md", errors[0])

    def test_a_version_inside_a_code_fence_does_not_count(self) -> None:
        readme = "## Install\n\n```\nZig 0.17\n```\n\nInstall it with `zig fetch`.\n"
        errors = audit.zig_version_findings("0.17", readme, self.GUIDE)
        self.assertEqual(len(errors), 1)

    def test_a_patch_version_does_not_split_the_sentence(self) -> None:
        self.assertEqual(
            audit.last_sentence(
                "`html` requires Zig 0.17.1 or later in the 0.17 series."
            ),
            "`html` requires Zig 0.17.1 or later in the 0.17 series.",
        )

    def test_a_lowercase_sentence_start_is_a_new_sentence(self) -> None:
        self.assertEqual(
            audit.last_sentence("It depends on compress. image builds with Zig 0.17."),
            "image builds with Zig 0.17.",
        )

    def test_an_abbreviation_does_not_end_the_sentence(self) -> None:
        self.assertEqual(
            audit.last_sentence(
                "It supports formats, e.g. PNG. It builds with Zig 0.17."
            ),
            "It builds with Zig 0.17.",
        )
        self.assertEqual(
            audit.last_sentence("It builds with Zig 0.17, e.g. on Linux."),
            "It builds with Zig 0.17, e.g. on Linux.",
        )

    def test_an_html_tag_after_the_sentence_does_not_hide_it(self) -> None:
        self.assertEqual(
            audit.last_sentence("Both shells include Zig 0.17.1.\n\n</details>"),
            "Both shells include Zig 0.17.1.",
        )

    def test_the_manifest_version_is_major_minor(self) -> None:
        manifest = '    .minimum_zig_version = "0.17.1",\n'
        self.assertEqual(audit.minimum_zig(manifest), "0.17")
        self.assertIsNone(audit.minimum_zig("pub const x = 1;\n"))


class LayeringTests(unittest.TestCase):
    def test_a_leaf_importing_its_root_is_an_error(self) -> None:
        sources = {
            "src/root.zig": 'pub const Writer = @import("Writer.zig");\n',
            "src/Writer.zig": 'const root = @import("root.zig");\n',
        }
        findings = audit.layering_findings(sources)
        self.assertEqual(len(findings), 1)
        self.assertIn("src/Writer.zig:1", findings[0])
        self.assertIn("src/root.zig", findings[0])

    def test_a_subdirectory_importing_the_root_by_relative_path_is_an_error(
        self,
    ) -> None:
        sources = {
            "src/root.zig": "",
            "src/h2/engine/transport/tls.zig": 'const http = @import("../../../root.zig");\n',
        }
        findings = audit.layering_findings(sources)
        self.assertEqual(len(findings), 1)
        self.assertIn("src/h2/engine/transport/tls.zig:1", findings[0])

    def test_a_root_importing_leaves_and_leaves_importing_leaves_are_clean(
        self,
    ) -> None:
        sources = {
            "src/root.zig": 'pub const a = @import("a.zig");\n',
            "src/a.zig": 'const b = @import("b.zig");\n',
            "src/b.zig": 'const std = @import("std");\n',
        }
        self.assertEqual(audit.layering_findings(sources), [])

    def test_an_import_inside_a_test_block_is_exempt(self) -> None:
        sources = {
            "src/root.zig": "",
            "src/gauge.zig": (
                'const std = @import("std");\n'
                'test "writes a gauge" {\n'
                '    const Writer = @import("root.zig").Writer;\n'
                "    try std.testing.expect(true);\n"
                "}\n"
            ),
        }
        self.assertEqual(audit.layering_findings(sources), [])

    def test_an_import_after_a_test_block_is_still_checked(self) -> None:
        sources = {
            "src/root.zig": "",
            "src/mixed.zig": ('test {}\nconst root = @import("root.zig");\n'),
        }
        self.assertEqual(len(audit.layering_findings(sources)), 1)

    def test_braces_in_strings_and_comments_do_not_end_a_test_block(self) -> None:
        sources = {
            "src/root.zig": "",
            "src/tricky.zig": (
                'test "braces" {\n'
                '    const s = "}";\n'
                "    // }\n"
                '    const x = @import("root.zig");\n'
                "    _ = s;\n"
                "}\n"
            ),
        }
        self.assertEqual(audit.layering_findings(sources), [])

    def test_test_files_are_exempt(self) -> None:
        for name in (
            "src/test.zig",
            "src/aead_conformance_tests.zig",
            "src/tests/fixture.zig",
            "src/x86_64/dispatch_tests.zig",
            "src/bench/report.zig",
            "src/gzip/fuzz.zig",
        ):
            sources = {"src/root.zig": "", name: 'const root = @import("root.zig");\n'}
            if "/" in name and name.split("/")[1] in ("tests", "bench"):
                sources[name] = 'const root = @import("../root.zig");\n'
            self.assertEqual(audit.layering_findings(sources), [], name)

    def test_nested_module_roots_are_not_the_package_root(self) -> None:
        sources = {
            "src/root.zig": 'pub const h1 = @import("h1/root.zig");\n',
            "src/h1/root.zig": 'pub const leaf = @import("leaf.zig");\n',
            "src/h1/leaf.zig": 'const h1 = @import("root.zig");\n',
        }
        self.assertEqual(audit.layering_findings(sources), [])

    def test_an_integration_module_root_is_checked_in_its_own_tree(self) -> None:
        sources = {
            "src/root.zig": "",
            "integrations/tls-std/src/root.zig": "",
            "integrations/tls-std/src/client.zig": 'const tls = @import("root.zig");\n',
        }
        findings = audit.layering_findings(sources)
        self.assertEqual(len(findings), 1)
        self.assertIn("integrations/tls-std/src/client.zig", findings[0])

    def test_an_import_in_a_comment_is_ignored(self) -> None:
        sources = {
            "src/root.zig": "",
            "src/doc.zig": '//! Use `@import("root.zig")` nowhere.\n',
        }
        self.assertEqual(audit.layering_findings(sources), [])


class NewestTagTests(unittest.TestCase):
    def test_newest_tag_orders_versions_numerically(self) -> None:
        tags = [
            {"name": "v0.9.0", "commit": {"sha": "a"}},
            {"name": "v0.17.0", "commit": {"sha": "b"}},
            {"name": "v0.10.0", "commit": {"sha": "c"}},
        ]
        self.assertEqual(audit.release_tags.newest_tag(tags), ("v0.17.0", "b"))

    def test_non_semver_and_sha_less_tags_are_ignored(self) -> None:
        tags = [
            {"name": "nightly", "commit": {"sha": "a"}},
            {"name": "v0.18.0", "commit": {}},
            {"name": "v0.16.1", "commit": {"sha": "b"}},
        ]
        self.assertEqual(audit.release_tags.newest_tag(tags), ("v0.16.1", "b"))

    def test_no_tags_has_no_newest_tag(self) -> None:
        self.assertIsNone(audit.release_tags.newest_tag([]))

    def test_latest_release_reads_the_tags_endpoint(self) -> None:
        tags = [
            {"name": "v0.14.1", "commit": {"sha": "old"}},
            {"name": "v0.17.0", "commit": {"sha": "new"}},
        ]
        with patch.object(audit, "gh_json", return_value=tags) as gh_json:
            self.assertEqual(audit.latest_release(), ("v0.17.0", "new"))
        gh_json.assert_called_once_with(
            "repos/baskingspot/gh-actions/tags?per_page=100"
        )


class DependencyUrlTests(unittest.TestCase):
    def test_the_site_url_and_a_commit_pin_are_both_fine(self) -> None:
        text = """
            .url = "https://baskingspot.dev/testingx/v0.1.1.tar.gz",
            .url = "git+https://github.com/baskingspot/stdx#e8290a5c5eb5374066b4feb4946bf06aaba8e1f1",
        """
        self.assertEqual(audit.dependency_url_findings(text), [])

    def test_the_github_archive_url_is_an_error(self) -> None:
        text = "https://github.com/baskingspot/cli/archive/refs/tags/v0.1.0.tar.gz"
        errors = audit.dependency_url_findings(text)
        self.assertEqual(len(errors), 1)
        self.assertIn("git+...#<commit>", errors[0])

    def test_a_branch_pin_is_an_error(self) -> None:
        errors = audit.dependency_url_findings(
            "git+https://github.com/baskingspot/stdx#main"
        )
        self.assertEqual(len(errors), 1)

    def test_a_site_url_without_the_archive_extension_is_an_error(self) -> None:
        errors = audit.dependency_url_findings(
            "https://baskingspot.dev/testingx/v0.1.1"
        )
        self.assertEqual(len(errors), 1)
        self.assertIn("/vX.Y.Z.tar.gz", errors[0])


class ReleaseCallerTests(unittest.TestCase):
    def test_a_source_only_repo_has_no_requirement(self) -> None:
        self.assertEqual(
            audit.release_caller_findings(False, "release-library.yml"), []
        )

    def test_a_program_caller_is_fine(self) -> None:
        caller = (
            "uses: baskingspot/gh-actions/.github/workflows/release.yml@abc # v1.0.0"
        )
        self.assertEqual(audit.release_caller_findings(True, caller), [])

    def test_the_library_caller_is_an_error_for_a_program(self) -> None:
        errors = audit.release_caller_findings(True, "release-library.yml")
        self.assertEqual(len(errors), 2)
        self.assertIn("uses the program workflow", errors[0])

    def test_a_missing_caller_is_an_error_for_a_program(self) -> None:
        errors = audit.release_caller_findings(True, "")
        self.assertEqual(len(errors), 1)
        self.assertIn("does not call the program workflow", errors[0])


class ReleasePermissionTests(unittest.TestCase):
    LIBRARY = """name: release

on:
  workflow_dispatch:

permissions: {}

jobs:
  release:
    permissions:
      actions: read
      contents: write
    uses: baskingspot/gh-actions/.github/workflows/release-library.yml@abc # v1.0.0
"""

    def test_a_library_caller_with_actions_read_is_clean(self) -> None:
        self.assertEqual(audit.release_permission_findings(self.LIBRARY), [])

    def test_a_library_caller_without_actions_read_is_an_error(self) -> None:
        caller = self.LIBRARY.replace("      actions: read\n", "")
        errors = audit.release_permission_findings(caller)
        self.assertEqual(len(errors), 1)
        self.assertIn("actions: read", errors[0])

    def test_a_library_caller_needs_contents_write(self) -> None:
        caller = self.LIBRARY.replace("contents: write", "contents: read")
        errors = audit.release_permission_findings(caller)
        self.assertEqual(len(errors), 1)
        self.assertIn("contents: write", errors[0])

    def test_another_job_does_not_hide_a_missing_permission(self) -> None:
        caller = self.LIBRARY.replace(
            "jobs:\n  release:\n",
            "jobs:\n  archive-size:\n    permissions:\n      contents: read\n"
            "    runs-on: ubuntu-26.04\n"
            "    steps:\n      - run: true\n  release:\n",
        )
        self.assertEqual(audit.release_permission_findings(caller), [])

    def test_a_program_caller_grants_its_full_permission_set(self) -> None:
        caller = """permissions: {}

jobs:
  release:
    permissions:
      contents: write
      id-token: write
      attestations: write
    uses: baskingspot/gh-actions/.github/workflows/release.yml@abc # v1.0.0
"""
        self.assertEqual(audit.release_permission_findings(caller), [])
        errors = audit.release_permission_findings(
            caller.replace("      id-token: write\n", "")
        )
        self.assertEqual(len(errors), 1)
        self.assertIn("id-token: write", errors[0])

    def test_a_workflow_that_is_not_a_release_caller_is_ignored(self) -> None:
        self.assertEqual(
            audit.release_permission_findings("jobs:\n  ci:\n    uses: x\n"), []
        )


class SlopLinkTests(unittest.TestCase):
    def test_a_human_doc_cannot_link_slop(self) -> None:
        findings = audit.slop_link_findings("README.md", "See docs/slop/notes.md.")
        self.assertEqual(len(findings), 1)
        self.assertIn("README.md line 1", findings[0])

    def test_plain_text_passes(self) -> None:
        self.assertEqual(audit.slop_link_findings("README.md", "See the guide."), [])


class GuideLinkTests(unittest.TestCase):
    def test_a_relative_link_into_the_repo_is_an_error(self) -> None:
        findings = audit.guide_link_findings("See [the example](../examples/wire.zig).")
        self.assertEqual(len(findings), 1)
        self.assertIn("line 1 links ../examples/wire.zig", findings[0])

    def test_github_and_anchor_links_pass(self) -> None:
        text = "See [wire](https://github.com/baskingspot/x/blob/main/e.zig) and [wire](#wire)."
        self.assertEqual(audit.guide_link_findings(text), [])

    def test_a_single_page_guide_cannot_link_to_the_quickstart(self) -> None:
        findings = audit.guide_link_findings("See [install](../#install).")
        self.assertEqual(len(findings), 1)
        self.assertIn("../#install", findings[0])

    def test_a_split_guide_links_to_the_quickstart_and_api_reference(self) -> None:
        text = (
            "See [install](../#install), [run](../#run-the-extension), "
            "and [api](../api/)."
        )
        self.assertEqual(
            audit.guide_link_findings(text, "docs/content/guide/_index.md", split=True),
            [],
        )

    def test_a_split_guide_still_cannot_link_repo_files(self) -> None:
        findings = audit.guide_link_findings(
            "See [wire](../examples/wire.zig).",
            "docs/content/guide/_index.md",
            split=True,
        )
        self.assertEqual(len(findings), 1)
        self.assertIn("../examples/wire.zig", findings[0])


class FileLinkTests(unittest.TestCase):
    TRACKED = (
        "LICENSE",
        "examples/README.md",
        "docs/research/bench.md",
        "docs/content/_index.md",
    )

    def findings(
        self,
        text: str,
        *,
        name: str = "x",
        path: str = "README.md",
        tracked: set[str] | None = None,
    ) -> list[str]:
        return audit.file_link_findings(
            name, path, text, set(self.TRACKED) if tracked is None else tracked
        )

    def test_readme_relative_files_and_directories_pass(self) -> None:
        text = (
            "[license](LICENSE)\n"
            "[examples](examples/)\n"
            "[evidence](docs/research/bench.md)\n"
            "[research](docs/research/)\n"
            "[wire](docs/content/_index.md#wire-format)\n"
        )
        self.assertEqual(self.findings(text), [])

    def test_readme_relative_link_to_unknown_file_is_an_error(self) -> None:
        findings = self.findings("See [notes](docs/notes.md).\n")
        self.assertEqual(len(findings), 1)
        self.assertIn("README.md line 1", findings[0])
        self.assertIn("not a tracked file", findings[0])

    def test_readme_relative_link_outside_the_repo_is_an_error(self) -> None:
        findings = self.findings("See [x](../outside.md).\n")
        self.assertEqual(len(findings), 1)
        self.assertIn("not a tracked file", findings[0])

    def test_external_anchor_and_absolute_links_are_ignored(self) -> None:
        text = (
            "[site](https://baskingspot.dev/x/#install)\n"
            "[anchor](#install)\n"
            "[root](/style.css)\n"
            "[mail](mailto:a@b)\n"
        )
        self.assertEqual(self.findings(text), [])

    def test_links_in_code_fences_and_inline_code_are_ignored(self) -> None:
        text = "Use `[x](missing.md)`.\n\n```md\n[y](missing.md)\n```\n"
        self.assertEqual(self.findings(text), [])

    def test_github_blob_and_tree_links_to_this_repo_pass(self) -> None:
        text = (
            "[bench](https://github.com/baskingspot/x/blob/main/"
            "docs/research/bench.md)\n"
            "[examples](https://github.com/baskingspot/x/tree/main/examples/)\n"
            "[line](https://github.com/baskingspot/x/blob/main/LICENSE#L1-L2)\n"
        )
        self.assertEqual(self.findings(text), [])

    def test_github_main_link_to_unknown_path_is_an_error(self) -> None:
        text = "[x](https://github.com/baskingspot/x/blob/main/missing.md)\n"
        findings = self.findings(text)
        self.assertEqual(len(findings), 1)
        self.assertIn("not a tracked file", findings[0])

    def test_other_repo_and_non_main_refs_are_ignored(self) -> None:
        text = (
            "[ai](https://github.com/baskingspot/.github/blob/main/docs/AI.md)\n"
            "[old](https://github.com/baskingspot/x/blob/abc123/old.md)\n"
        )
        self.assertEqual(self.findings(text), [])

    def test_guide_github_main_links_are_checked(self) -> None:
        text = "[wire](https://github.com/baskingspot/x/blob/main/examples/README.md)\n"
        self.assertEqual(self.findings(text, path="docs/content/_index.md"), [])
        findings = self.findings(
            "[wire](https://github.com/baskingspot/x/blob/main/nope.zig)\n",
            path="docs/content/_index.md",
        )
        self.assertEqual(len(findings), 1)
        self.assertIn("docs/content/_index.md line 1", findings[0])


class DisclosureTests(unittest.TestCase):
    def test_another_authors_byline_is_recognised(self) -> None:
        text = "MIT License\n\nCopyright (c) 2025 Tim Culverhouse\n"
        self.assertTrue(audit.other_authors_hold_the_copyright(text))

    def test_the_adopters_byline_is_not(self) -> None:
        self.assertFalse(
            audit.other_authors_hold_the_copyright(
                "Copyright (c) 2026 Matt Robenolt and contributors"
            )
        )

    def test_the_org_byline_is_not(self) -> None:
        self.assertFalse(
            audit.other_authors_hold_the_copyright(
                "Copyright (c) 2026 baskingspot contributors"
            )
        )

    def test_a_license_with_no_holder_is_not(self) -> None:
        self.assertFalse(audit.other_authors_hold_the_copyright("Apache License"))


class SlugTest(unittest.TestCase):
    def test_punctuation_becomes_one_hyphen(self) -> None:
        self.assertEqual("http-3", audit.slug("HTTP/3"))

    def test_a_dot_separates_words(self) -> None:
        self.assertEqual("h1-serverconn", audit.slug("h1.ServerConn"))

    def test_plain_headings_are_unchanged(self) -> None:
        self.assertEqual("the-h1-message", audit.slug("The h1 message"))

    def test_backticks_do_not_split(self) -> None:
        self.assertEqual("use-std-io", audit.slug("Use `std.Io`"))

    def test_a_latin_accent_is_transliterated(self) -> None:
        self.assertEqual("hehe", audit.slug("héhé"))

    def test_a_dotted_capital_i_is_transliterated(self) -> None:
        self.assertEqual("input", audit.slug("İnput"))

    def test_a_non_latin_heading_is_transliterated(self) -> None:
        self.assertEqual("ri-ben", audit.slug("日本"))


class PythonPinTests(unittest.TestCase):
    INFRA = (
        "[dependency-groups]\n"
        'dev = ["pytest==9.1.1", "moto[ec2]==5.2.4", '
        '"ruff==0.17.2", "ty==0.0.91"]\n'
    )

    def reference(self) -> dict[str, str]:
        return dict(audit.dev_requirements(self.INFRA))

    def findings(self, text: str, path: str = "bench/pyproject.toml") -> list[str]:
        return audit.python_pin_findings(self.reference(), path, text)

    def test_infra_reference_normalizes_names_and_extras(self) -> None:
        self.assertEqual(
            audit.dev_requirements(self.INFRA),
            [
                ("pytest", "==9.1.1"),
                ("moto", "==5.2.4"),
                ("ruff", "==0.17.2"),
                ("ty", "==0.0.91"),
            ],
        )

    def test_matching_exact_pins_pass(self) -> None:
        text = (
            "[dependency-groups]\n"
            'dev = ["pytest==9.1.1", "ruff==0.17.2", "ty==0.0.91"]\n'
        )
        self.assertEqual(self.findings(text), [])

    def test_extra_tools_and_absent_tools_are_allowed(self) -> None:
        text = (
            "[dependency-groups]\n"
            'dev = ["pytest==9.1.1", "ruff==0.17.2", '
            '"ty==0.0.91", "matplotlib>=3.11.2"]\n'
        )
        self.assertEqual(self.findings(text), [])

    def test_extras_are_ignored_in_the_version_comparison(self) -> None:
        text = '[dependency-groups]\ndev = ["moto[ec2]==5.2.4"]\n'
        self.assertEqual(self.findings(text), [])
        floor = '[dependency-groups]\ndev = ["moto[ec2]>=5.2.4"]\n'
        self.assertEqual(len(self.findings(floor)), 1)

    def test_a_floor_is_an_error(self) -> None:
        text = (
            "[dependency-groups]\n"
            'dev = ["pytest>=9.2.0", "ruff>=0.17.7", "ty>=1.4.0"]\n'
        )
        errors = self.findings(text)
        self.assertEqual(len(errors), 3)
        self.assertIn("bench/pyproject.toml: ruff pins >=0.17.7, want ==0.17.2", errors)

    def test_a_different_exact_pin_is_an_error(self) -> None:
        text = '[dependency-groups]\ndev = ["ruff==0.16.8"]\n'
        errors = self.findings(text)
        self.assertEqual(len(errors), 1)
        self.assertIn("ruff pins ==0.16.8, want ==0.17.2", errors[0])

    def test_an_unpinned_tool_is_an_error(self) -> None:
        text = '[dependency-groups]\ndev = ["ruff"]\n'
        errors = self.findings(text)
        self.assertEqual(len(errors), 1)
        self.assertIn("pins nothing, want ==0.17.2", errors[0])

    def test_project_dependencies_are_not_checked(self) -> None:
        text = (
            "[project]\n"
            'dependencies = ["pytest>=8"]\n'
            "[dependency-groups]\n"
            'dev = ["ruff>=0.15.16", "ty>=0.0.44"]\n'
        )
        errors = self.findings(text)
        self.assertEqual(len(errors), 2)
        self.assertIn("ruff", errors[0])
        self.assertIn("ty", errors[1])

    def test_a_project_without_a_dev_group_passes(self) -> None:
        text = '[project]\nname = "harness"\n'
        self.assertEqual(self.findings(text), [])
        self.assertEqual(self.findings("not toml ["), [])

    def test_reference_comes_from_the_given_pins_not_constants(self) -> None:
        reference = {"ruff": "==1.2.3"}
        good = '[dependency-groups]\ndev = ["ruff==1.2.3"]\n'
        bad = '[dependency-groups]\ndev = ["ruff==0.17.2"]\n'
        self.assertEqual(
            audit.python_pin_findings(reference, "pyproject.toml", good), []
        )
        findings = audit.python_pin_findings(reference, "pyproject.toml", bad)
        self.assertIn("want ==1.2.3", findings[0])

    def test_check_discovers_non_root_pyproject_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bench = Path(tmp) / "bench" / "pyproject.toml"
            bench.parent.mkdir()
            bench.write_text(
                '[dependency-groups]\ndev = ["ruff>=0.17.7"]\n', encoding="utf-8"
            )
            untracked = Path(tmp) / "extra" / "pyproject.toml"
            untracked.parent.mkdir()
            untracked.write_text(
                '[dependency-groups]\ndev = ["ruff>=0.16.8"]\n', encoding="utf-8"
            )
            repo = audit.Repo("tls", {}, Path(tmp))
            with patch.object(
                audit, "tracked_files", return_value={"bench/pyproject.toml"}
            ):
                audit.check_python_pins(repo, self.reference())
            errors = [f for f in repo.findings if f.check == "python"]
            self.assertEqual(len(errors), 1)
            self.assertIn("bench/pyproject.toml", errors[0].message)

    def test_reference_pins_accept_exact_pins(self) -> None:
        pins, errors = audit.reference_pins(self.INFRA)
        self.assertEqual([], errors)
        self.assertEqual(
            pins,
            {
                "pytest": "==9.1.1",
                "moto": "==5.2.4",
                "ruff": "==0.17.2",
                "ty": "==0.0.91",
            },
        )

    def test_reference_pins_reject_floors_wildcards_and_unpinned_tools(self) -> None:
        cases = (
            ('[dependency-groups]\ndev = ["ruff>=0.17.2"]\n', "ruff pins >=0.17.2"),
            ('[dependency-groups]\ndev = ["ruff==1.*"]\n', "ruff pins ==1.*"),
            ('[dependency-groups]\ndev = ["ruff"]\n', "ruff pins nothing"),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                pins, errors = audit.reference_pins(text)
                self.assertEqual(pins, {})
                self.assertEqual(len(errors), 1)
                self.assertIn(expected, errors[0])
                self.assertIn("want an exact == pin", errors[0])

    def test_reference_pins_surface_a_missing_or_malformed_reference(self) -> None:
        cases = (
            None,
            "not toml [",
            '[project]\nname = "infra"\n',
            "[dependency-groups]\ndev = []\n",
            "[dependency-groups]\ndev = [1]\n",
        )
        for text in cases:
            with self.subTest(text=text):
                pins, errors = audit.reference_pins(text)
                self.assertEqual(pins, {})
                self.assertEqual(len(errors), 1)
                self.assertIn("infra/pyproject.toml", errors[0])

    def test_an_invalid_reference_pin_cannot_match_a_repo_floor(self) -> None:
        text = '[dependency-groups]\ndev = ["ruff>=0.17.2"]\n'
        findings = audit.python_pin_findings(
            {"ruff": ">=0.17.2"}, "pyproject.toml", text
        )
        self.assertEqual(len(findings), 1)
        self.assertIn("no exact infra pin", findings[0])

    def test_check_matches_basename_and_skips_symlinks_outside_the_clone(
        self,
    ) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            tempfile.TemporaryDirectory() as outside,
        ):
            root = Path(tmp)
            bench = root / "bench" / "pyproject.toml"
            bench.parent.mkdir()
            bench.write_text(
                '[dependency-groups]\ndev = ["ruff>=0.17.7"]\n', encoding="utf-8"
            )
            decoy = root / "bench" / "notpyproject.toml"
            decoy.write_text(
                '[dependency-groups]\ndev = ["ruff>=0.16.8"]\n', encoding="utf-8"
            )
            outside_file = Path(outside) / "pyproject.toml"
            outside_file.write_text(
                '[dependency-groups]\ndev = ["ruff>=0.15.0"]\n', encoding="utf-8"
            )
            link = root / "linked" / "pyproject.toml"
            link.parent.mkdir()
            link.symlink_to(outside_file)
            repo = audit.Repo("x", {}, root)
            tracked = {
                "bench/pyproject.toml",
                "bench/notpyproject.toml",
                "linked/pyproject.toml",
            }
            with patch.object(audit, "tracked_files", return_value=tracked):
                audit.check_python_pins(repo, self.reference())
            errors = [f.message for f in repo.findings if f.check == "python"]
            self.assertEqual(len(errors), 1)
            self.assertIn("bench/pyproject.toml", errors[0])


class LintToolTests(unittest.TestCase):
    def recipes(
        self, body: list[str], dependencies: list[tuple[str, list[str]]] | None = None
    ) -> dict[str, Any]:
        recipes: dict[str, Any] = {
            "lint": {
                "body": [[line] for line in body],
                "dependencies": [{"recipe": name} for name, _ in dependencies or []],
            }
        }
        for name, lines in dependencies or []:
            recipes[name] = {
                "body": [[line] for line in lines],
                "dependencies": [],
            }
        return recipes

    def findings(
        self,
        tracked: set[str],
        body: list[str],
        dependencies: list[tuple[str, list[str]]] | None = None,
        name: str = "x",
    ) -> list[str]:
        return audit.lint_tool_findings(name, tracked, self.recipes(body, dependencies))

    def test_a_matching_lint_closure_is_clean(self) -> None:
        tracked = {
            "build.zig",
            "flake.nix",
            "pyproject.toml",
            "scripts/run.sh",
            "infra/main.tf",
            ".github/workflows/ci.yml",
            "README.md",
            "justfile",
        }
        body = [
            "ziglint",
            "ziglint fmt --check src build.zig",
            "nix fmt -- --ci",
            "ruff check",
            "ruff format --check",
            "ty check",
            "shellcheck scripts/run.sh",
            "shfmt -d scripts/run.sh",
            "tofu fmt -check",
            "tflint",
            "actionlint",
            "zizmor .",
            "oxfmt --check README.md",
            "just --fmt --check",
        ]
        self.assertEqual(self.findings(tracked, body), [])

    def test_dependency_closure_supplies_tools(self) -> None:
        tracked = {"flake.nix", "scripts/run.sh"}
        findings = self.findings(
            tracked,
            ["just other/lint"],
            [
                (
                    "lint-sh",
                    [
                        "shellcheck scripts/run.sh",
                        "shfmt -d scripts/run.sh",
                        "nix fmt -- --ci",
                    ],
                )
            ],
        )
        self.assertEqual(findings, [])

    def test_zig_requires_the_linter_separately_from_the_formatter(self) -> None:
        findings = self.findings({"build.zig"}, ["ziglint fmt --check build.zig"])
        self.assertEqual(findings, ["just lint does not run ziglint for Zig"])
        self.assertEqual(
            self.findings({"build.zig"}, ["zig fmt --check build.zig"]),
            ["just lint does not run ziglint for Zig"],
        )
        self.assertEqual(
            self.findings({"build.zig"}, ["ziglint"]),
            ["just lint does not run ziglint fmt for Zig"],
        )

    def test_ziglint_self_test_is_not_reported(self) -> None:
        self.assertEqual(
            self.findings(
                {"build.zig"},
                ["baskingspot-lint src", "zig fmt --check src"],
                name="ziglint",
            ),
            [],
        )

    def test_python_manifest_requires_ruff_and_ty(self) -> None:
        findings = self.findings({"bench/pyproject.toml"}, ["oxfmt --check"])
        self.assertEqual(
            findings,
            [
                "just lint does not run ruff check for Python",
                "just lint does not run ruff format for Python",
                "just lint does not run ty for Python",
            ],
        )

    def test_shell_ignores_historical_evidence_and_fixtures(self) -> None:
        for path in (
            "docs/slop/results/run.sh",
            "docs/research/capture/run.sh",
            "vendor/lib/run.sh",
            "corpus/gen/run.sh",
            "tests/fixtures/make.sh",
        ):
            self.assertEqual(self.findings({path}, []), [], path)
        findings = self.findings({"scripts/run.sh"}, [])
        self.assertEqual(
            findings,
            [
                "just lint does not run shellcheck for Shell",
                "just lint does not run shfmt for Shell",
            ],
        )

    def test_comments_do_not_satisfy_a_tool_check(self) -> None:
        findings = self.findings(
            {"scripts/run.sh"}, ["# shellcheck disable=SC2046", "echo ok"]
        )
        self.assertIn("just lint does not run shellcheck for Shell", findings)

    def test_terraform_actions_docs_and_nushell_rules(self) -> None:
        self.assertEqual(
            self.findings({"infra/main.tf"}, ["tofu fmt -check"]),
            ["just lint does not run tflint for Terraform"],
        )
        self.assertEqual(
            self.findings({".github/workflows/ci.yml"}, ["oxfmt --check"]),
            [
                "just lint does not run actionlint for GitHub Actions",
                "just lint does not run zizmor for GitHub Actions",
            ],
        )
        self.assertEqual(
            self.findings({"README.md"}, []),
            ["just lint does not run oxfmt for docs and config"],
        )
        self.assertEqual(
            self.findings({"scripts/setup.nu"}, []),
            ["just lint does not run nufmt for Nushell"],
        )

    def test_just_fmt_check_accepts_either_flag_order(self) -> None:
        self.assertEqual(
            self.findings(
                {"justfile"}, ["just --check --fmt --unstable --justfile {}"]
            ),
            [],
        )
        self.assertEqual(self.findings({"justfile"}, ["just --fmt --check"]), [])


FAKE_GH = """#!__PY__
import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
with Path(os.environ["MOCK_GH_LOG"]).open("a", encoding="utf-8") as log:
    log.write(json.dumps(args) + "\\n")

def out(value, headers=False):
    text = json.dumps(value)
    sys.stdout.write(("HTTP/2 200\\n\\n" if headers else "") + text + "\\n")

if "-i" in args:
    out([], headers=True)
    raise SystemExit(0)
path = args[-1]
if path.startswith("repos/baskingspot/gh-actions/tags"):
    out([{"name": "v1.0.0", "commit": {"sha": "a" * 40}}])
elif path.startswith("orgs/baskingspot/repos"):
    repos = [
        {"name": ".github", "archived": False, "fork": False, "private": False},
        {"name": "site", "archived": False, "fork": False, "private": False},
    ]
    if "type=all" in path:
        repos.append(
            {"name": "secret-repo", "archived": False, "fork": False, "private": True}
        )
    out(repos)
elif path == "orgs/baskingspot":
    out({"description": __BIO__, "blog": "https://baskingspot.dev"})
elif path.startswith("repos/baskingspot/.github/releases"):
    out([])
elif path.startswith("repos/baskingspot/.github"):
    out({
        "name": ".github",
        "description": "The org repo.",
        "topics": ["zig", "zig-lang"],
        "default_branch": "main",
        "license": {"spdx_id": "MIT"},
        "private": False,
        "archived": False,
        "fork": False,
    })
else:
    out([])
"""


class PublicModeTests(unittest.TestCase):
    def test_public_metadata_skips_admin_settings(self) -> None:
        repo = audit.Repo(
            "x",
            {
                "description": "Does a thing.",
                "topics": ["zig", "zig-lang", "zig-package"],
                "default_branch": "main",
                "license": {"spdx_id": "MIT"},
            },
            Path("/nonexistent"),
        )
        with (
            patch.object(audit, "check_topics"),
            patch.object(audit, "check_settings") as settings,
            patch.object(audit, "check_labels") as labels,
            patch.object(audit, "check_social") as social,
        ):
            audit.check_metadata(repo, {}, public=True)
            settings.assert_not_called()
            labels.assert_called_once_with(repo)
            social.assert_called_once_with(repo)
        with (
            patch.object(audit, "check_topics"),
            patch.object(audit, "check_settings") as settings,
            patch.object(audit, "check_labels"),
            patch.object(audit, "check_social"),
        ):
            audit.check_metadata(repo, {})
            settings.assert_called_once_with(repo)

    def test_public_org_skips_admin_calls(self) -> None:
        org_json = json.dumps(
            {"description": audit.BIO, "blog": "https://baskingspot.dev"}
        )
        with (
            patch.object(audit.repo_settings, "read_org") as read_org,
            patch.object(audit.repo_settings, "missing_grants") as missing,
            patch.object(audit, "run", return_value=org_json),
        ):
            self.assertEqual(audit.check_org(None, {}, public=True), [])
            read_org.assert_not_called()
            missing.assert_not_called()
        with (
            patch.object(
                audit.repo_settings,
                "read_org",
                return_value=audit.repo_settings.want_org(),
            ) as read_org,
            patch.object(
                audit.repo_settings, "missing_grants", return_value={}
            ) as missing,
            patch.object(audit, "run", return_value=org_json),
        ):
            self.assertEqual(audit.check_org(None, {}), [])
            read_org.assert_called_once()
            missing.assert_called_once()

    def test_public_cli_uses_public_listing_and_skips_admin_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            gh = bin_dir / "gh"
            gh.write_text(
                FAKE_GH.replace("__PY__", sys.executable).replace(
                    "__BIO__", json.dumps(audit.BIO)
                ),
                encoding="utf-8",
            )
            gh.chmod(0o755)
            git = bin_dir / "git"
            git.write_text(
                "#!/bin/sh\n"
                'if [ "$1" = "clone" ]; then\n'
                "  for last; do :; done\n"
                '  mkdir -p "$last"\n'
                "fi\n"
                "exit 0\n",
                encoding="utf-8",
            )
            git.chmod(0o755)
            log = root / "gh.log"
            env = {
                **os.environ,
                "PATH": f"{bin_dir}:{os.environ['PATH']}",
                "GH_TOKEN": "test-token",
                "MOCK_GH_LOG": str(log),
            }
            result = subprocess.run(
                [
                    sys.executable,
                    str(Path(__file__).with_name("audit.py")),
                    "--public",
                    "--repo",
                    ".github",
                ],
                cwd=root,
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(result.returncode, 1, result.stderr)
            calls = [
                " ".join(json.loads(line)) for line in log.read_text().splitlines()
            ]
            self.assertTrue(
                any(
                    "orgs/baskingspot/repos?type=public&per_page=100" in c
                    for c in calls
                )
            )
            self.assertFalse(any("type=all" in c for c in calls))
            for forbidden in (
                "actions/permissions",
                "actions/variables",
                "actions/secrets",
                "rulesets",
                "vulnerability-alerts",
                "automated-security-fixes",
                "private-vulnerability-reporting",
                "code-scanning",
            ):
                self.assertFalse(any(forbidden in c for c in calls), forbidden)
            self.assertIn("public mode skips", result.stdout)
            self.assertNotIn("secret-repo", result.stdout)

    def test_warnings_do_not_fail_the_audit(self) -> None:
        repo = audit.Repo("x", {}, Path("/nonexistent"))
        repo.add("warn", "tooling", "warning")
        with patch("sys.stdout", io.StringIO()):
            self.assertEqual(audit.report({"x": repo}, [], []), 0)
        repo.add("error", "tooling", "error")
        with patch("sys.stdout", io.StringIO()):
            self.assertEqual(audit.report({"x": repo}, [], []), 1)

    def test_clone_uses_https_for_hosted_runners(self) -> None:
        with patch.object(audit, "run", return_value="") as run:
            audit.clone("demo", Path("/tmp/out"))
        args = run.call_args.args
        self.assertIn("https://github.com/baskingspot/demo.git", args)
        self.assertFalse(any("git@" in arg or arg.startswith("ssh://") for arg in args))
