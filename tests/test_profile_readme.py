"""Verify the organization profile README stays accurate and has no dead brand links."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PROFILE_README = ROOT / "profile" / "README.md"


class ProfileReadmeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.text = PROFILE_README.read_text(encoding="utf-8")

    def test_uses_official_logo_not_robot_mascot(self) -> None:
        self.assertIn("https://obs-rust.com/assets/obs-rust-logo.png", self.text)
        for retired in ("obs-rust-bot-logo", "obs-rust-bot-badge", "obs-rust-badge"):
            with self.subTest(retired=retired):
                self.assertNotIn(retired, self.text)

    def test_no_stale_not_started_claims(self) -> None:
        self.assertNotIn("the Rust work is ahead of us", self.text)
        self.assertNotIn("Not started", self.text)
        self.assertNotIn("obs-studio-rs", self.text)

    def test_leaderboard_is_not_mislabeled_bug_leaderboard(self) -> None:
        self.assertNotRegex(self.text, re.compile(r"bug leaderboard", re.I))
        self.assertIn("https://obs-rust.github.io/obs-studio/", self.text)

    def test_links_key_org_destinations(self) -> None:
        for url in (
            "https://obs-rust.com/#download",
            "https://github.com/obs-rust/obs-studio",
            "https://discord.gg/6MWWX4x9pf",
            "https://obs-rust.github.io/propaganda/",
            "https://github.com/obs-rust/constitution/blob/main/CONSTITUTION.md",
        ):
            with self.subTest(url=url):
                self.assertIn(url, self.text)


if __name__ == "__main__":
    unittest.main()
