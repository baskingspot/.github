"""Tests for origin validation and release preparation in release-prep.py."""

import importlib.util
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).with_name("release-prep.py")
_SPEC = importlib.util.spec_from_file_location("release_prep", SCRIPT)
assert _SPEC is not None and _SPEC.loader is not None
release_prep = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = release_prep
_SPEC.loader.exec_module(release_prep)


class Origin(unittest.TestCase):
    def repo_for(self, url):
        with mock.patch.object(release_prep, "run", return_value=url + "\n"):
            return release_prep.github_repo()

    def test_accepts_github_remote_forms(self):
        urls = [
            "git@github.com:baskingspot/raster",
            "git@github.com:baskingspot/raster.git",
            "git@github.com:/baskingspot/raster",
            "git@github.com:/baskingspot/raster.git",
            "ssh://git@github.com/baskingspot/raster.git",
            "https://github.com/baskingspot/raster",
            "https://github.com/baskingspot/raster.git",
        ]
        for url in urls:
            with self.subTest(url=url):
                self.assertEqual(self.repo_for(url), "baskingspot/raster")

    def test_rejects_non_github_remotes(self):
        urls = [
            "git@gitlab.com:/baskingspot/raster",
            "https://gitlab.com/baskingspot/raster.git",
            "https://example.com/github.com/baskingspot/raster",
            "/tmp/baskingspot/raster",
        ]
        for url in urls:
            with self.subTest(url=url):
                with self.assertRaises(SystemExit) as raised:
                    self.repo_for(url)
                self.assertIn("cannot read owner/repo", str(raised.exception))


class Fixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name)
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)

    def tearDown(self):
        self._tmp.cleanup()

    def set_origin(self, url):
        subprocess.run(
            ["git", "-C", str(self.repo), "remote", "add", "origin", url],
            check=True,
        )

    def write(self):
        (self.repo / "CHANGELOG.md").write_text(
            "# Changelog\n\n## [Unreleased]\n\n- something\n", encoding="utf-8"
        )
        (self.repo / "build.zig.zon").write_text(
            '.{\n    .name = .raster,\n    .version = "0.0.0",\n}\n',
            encoding="utf-8",
        )
        (self.repo / "README.md").write_text(
            "zig fetch --save git+https://github.com/baskingspot/raster\n",
            encoding="utf-8",
        )

    def run_script(self):
        return subprocess.run(
            [sys.executable, str(SCRIPT), "0.1.0"],
            cwd=self.repo,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_scp_absolute_origin_prepares_release(self):
        self.set_origin("git@github.com:/baskingspot/raster")
        self.write()
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        changelog = (self.repo / "CHANGELOG.md").read_text(encoding="utf-8")
        self.assertIn("## [0.1.0] - ", changelog)
        manifest = (self.repo / "build.zig.zon").read_text(encoding="utf-8")
        self.assertIn('.version = "0.1.0"', manifest)
        readme = (self.repo / "README.md").read_text(encoding="utf-8")
        self.assertIn("https://baskingspot.dev/raster/v0.1.0.tar.gz", readme)

    def test_starter_tracks_first_and_subsequent_tags(self):
        self.set_origin("https://github.com/baskingspot/pguana")
        self.write()
        (self.repo / "starter").mkdir()
        paths = [
            self.repo / p
            for p in (
                "README.md",
                "docs/content/_index.md",
                "skills/pguana/references/start.md",
            )
        ]
        for path in paths:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                "curl -fsSL https://github.com/baskingspot/pguana/archive/refs/heads/main.tar.gz | tar -xz --strip-components=2 pguana-main/starter\n"
                "nix flake init -t github:baskingspot/pguana\n"
                "zig fetch --save git+https://github.com/baskingspot/pguana\n"
                "nix flake init -t github:baskingspot/pguana-other\n",
                encoding="utf-8",
            )
        for version in ("0.1.0", "0.1.1"):
            (self.repo / "CHANGELOG.md").write_text(
                "## [Unreleased]\n\n- fix\n", encoding="utf-8"
            )
            subprocess.run(
                [sys.executable, str(SCRIPT), version],
                cwd=self.repo,
                check=True,
                capture_output=True,
            )
            archive = f"https://baskingspot.dev/pguana/v{version}.tar.gz"
            for path in paths:
                self.assertEqual(
                    path.read_text(encoding="utf-8"),
                    f"curl -fsSL {archive} | tar -xz --strip-components=2 pguana-{version}/starter\n"
                    f"nix flake init -t github:baskingspot/pguana/v{version}\n"
                    f"zig fetch --save {archive}\n"
                    "nix flake init -t github:baskingspot/pguana-other\n",
                )

    def test_rejects_non_github_origin_before_writing(self):
        self.set_origin("https://example.com/github.com/baskingspot/raster")
        self.write()
        before = {
            path.name: path.read_text(encoding="utf-8")
            for path in self.repo.iterdir()
            if path.is_file()
        }
        result = self.run_script()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cannot read owner/repo", result.stderr)
        for name, content in before.items():
            self.assertEqual((self.repo / name).read_text(encoding="utf-8"), content)
