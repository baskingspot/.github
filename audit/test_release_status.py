"""Tests for release_status.py's tag lookup."""

import unittest
from unittest.mock import patch

import release_status as rs


class LatestTagTests(unittest.TestCase):
    def test_latest_tag_reads_tags_and_picks_the_newest(self) -> None:
        tags = [
            {"name": "v0.14.1", "commit": {"sha": "a" * 40}},
            {"name": "v0.17.0", "commit": {"sha": "b" * 40}},
            {"name": "v0.16.1", "commit": {"sha": "c" * 40}},
        ]
        with patch.object(rs, "gh", return_value=tags) as gh:
            self.assertEqual(rs.latest_tag("gh-actions"), "v0.17.0")
        gh.assert_called_once_with("repos/baskingspot/gh-actions/tags?per_page=100")

    def test_a_repo_with_no_semver_tag_has_no_latest_tag(self) -> None:
        with patch.object(rs, "gh", return_value=[]):
            self.assertIsNone(rs.latest_tag("x"))

    def test_a_missing_tag_list_has_no_latest_tag(self) -> None:
        with patch.object(rs, "gh", return_value=None):
            self.assertIsNone(rs.latest_tag("x"))
