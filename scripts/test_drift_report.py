#!/usr/bin/env python3
"""Tests for the version logic in drift-report.py. No network.

Run:
    python3 scripts/test_drift_report.py
"""
import contextlib
import importlib.util
import io
import json
import pathlib
import tempfile
import unittest
from unittest.mock import patch

SOURCE = pathlib.Path(__file__).resolve().parent / "drift-report.py"
SPEC = importlib.util.spec_from_file_location("drift_report", SOURCE)
assert SPEC and SPEC.loader
drift = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(drift)


class Versions(unittest.TestCase):
    def test_the_channel_version_string_parses(self):
        self.assertEqual(drift.parse_version("1.99.1 (58cf8f9c3 2026-10-13)"), (1, 99, 1))

    def test_three_digit_minor_version_sorts_numerically(self):
        version = drift.parse_version("1.100.0 (0ef1bc386 2026-11-09)")
        self.assertEqual(version, (1, 100, 0))
        self.assertGreater(version, drift.parse_version("1.99.1"))

    def test_a_pre_release_tail_is_dropped(self):
        self.assertEqual(drift.parse_version("0.32.0-beta.1"), (0, 32, 0))

    def test_caret_compatibility_follows_cargo(self):
        cases = [
            ((1, 53, 3), (1, 54, 1), True),
            ((1, 0, 0), (2, 0, 0), False),
            ((0, 12, 5), (0, 12, 9), True),
            ((0, 12, 5), (0, 13, 0), False),
            ((0, 0, 3), (0, 0, 4), False),
        ]
        for old, new, expected in cases:
            with self.subTest(old=old, new=new):
                self.assertEqual(drift.compatible(old, new), expected)


class DatedClaims(unittest.TestCase):
    def claims(self, text: str, pinned: str = "1.98.1") -> dict:
        with tempfile.TemporaryDirectory() as tmp:
            skill = pathlib.Path(tmp) / "rust-a"
            skill.mkdir()
            (skill / "SKILL.md").write_text(text, encoding="utf-8")
            original = drift.SKILLS
            try:
                drift.SKILLS = pathlib.Path(tmp)
                return drift.dated_claims(pinned)
            finally:
                drift.SKILLS = original

    def test_full_and_short_versions_count(self):
        self.assertEqual(self.claims("as of Rust 1.98.1, x. As well, as of Rust 1.98. y"), {"rust-a": 2})

    def test_wrapped_claim_stays_in_one_paragraph(self):
        self.assertEqual(self.claims("as of Rust\n  1.98.1. as of Rust\n\n1.98.1"), {"rust-a": 1})

    def test_a_longer_version_does_not_count(self):
        self.assertEqual(self.claims("as of Rust 1.98.10 and as of Rust 1.980"), {})

    def test_three_digit_minor_claims_keep_version_boundaries(self):
        self.assertEqual(
            self.claims("as of Rust 1.100.0; as of Rust 1.100; as of Rust 1.1000", "1.100.0"),
            {"rust-a": 2},
        )

    def test_another_release_does_not_count(self):
        self.assertEqual(self.claims("as of Rust 1.97.1"), {})


class Reports(unittest.TestCase):
    def test_aliases_share_one_registry_lookup(self):
        with tempfile.TemporaryDirectory() as directory:
            manifest = pathlib.Path(directory) / "Cargo.toml"
            manifest.write_text('[dependencies]\njni = "0.22"\njni021 = {package="jni",version="0.21"}\n')
            with patch.object(drift, "MANIFEST", manifest):
                self.assertEqual(drift.dependencies(), ["jni"])

    def test_complete_and_incomplete_crate_reports(self):
        latest = json.dumps({"crate": {"max_stable_version": "1.1.0"}})
        for version, replies, status in [
            ((1, 1, 0), [latest, latest], 0),
            ((1, 0, 0), [latest, latest], drift.DRIFT),
            ((1, 0, 0), [latest, OSError("offline")], 1),
        ]:
            with (
                self.subTest(status=status),
                patch.object(drift, "dependencies", return_value=["aa", "bb"]),
                patch.object(drift, "locked_versions", return_value={"aa": version, "bb": version}),
                patch.object(drift, "fetch", side_effect=replies),
                contextlib.redirect_stdout(io.StringIO()) as body,
                contextlib.redirect_stderr(io.StringIO()) as err,
            ):
                self.assertEqual(drift.crates_report(0), status)
                if status == 1:
                    self.assertEqual(body.getvalue(), "")
                    self.assertIn("offline", err.getvalue())
                else:
                    self.assertTrue(body.getvalue())

    def test_new_stable_toolchain_reports_the_pinned_claims(self):
        with (
            patch.object(drift, "pinned_toolchain", return_value="1.99.0"),
            patch.object(drift, "dated_claims", return_value={"rust-example": 2}),
            contextlib.redirect_stdout(io.StringIO()) as body,
        ):
            self.assertEqual(drift.toolchain_report("1.99.0"), 0)
            self.assertEqual(drift.toolchain_report("1.100.0"), drift.DRIFT)
            self.assertIn("rust-example", body.getvalue())


if __name__ == "__main__":
    unittest.main(verbosity=2)
