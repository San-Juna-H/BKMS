"""Check that extending a study cannot rerun or silently replace the original plans."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from bkms.study import (
    ORIGINAL_PLANS,
    VARIANTS,
    digest,
    freeze_previous,
    local_plans,
    previous_rows,
    write_json,
)


class StudyTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.source = Path(temp.name) / "prior"
        self.target = Path(temp.name) / "expanded"
        self.source.mkdir()
        self.target.mkdir()
        self.manifest = dict.fromkeys(
            [
                "config",
                "environment",
                "pdf_sha256",
                "database_sha256",
                "input_sha256",
                "snapshots",
                "ground_truth",
                "page_ground_truth",
            ],
            "fixed",
        )
        old = {**self.manifest, "version": 2, "code_sha256": "old"}
        for key in ("rules", "rewrites", "plans"):
            self.manifest[key] = {v: v for v in VARIANTS}
            old[key] = {v: v for v in ORIGINAL_PLANS}
        state = {"selection_sha256": digest(old), "status": "completed", "cli_version": "1"}
        write_json(self.source / "selection.json", old)
        write_json(self.source / "state.json", state)
        self.rows = [{"variant": v, "complete_usage": True, "pages": {140: {}}} for v in ORIGINAL_PLANS]
        write_json(self.source / "comparison.json", self.rows)

    def test_only_run_new_plans_and_pin_prior_report(self):
        self.assertEqual(local_plans(self.manifest), list(VARIANTS))
        with patch("bkms.study.comparison", return_value=self.rows):
            self.manifest["reuse"] = freeze_previous(self.source, self.target, self.manifest)
        self.assertEqual(local_plans(self.manifest), ["V5", "V6", "V7", "V8"])
        self.assertEqual(digest(previous_rows(self.target, self.manifest)), digest(self.rows))
        write_json(self.source / "comparison.json", self.rows[:-1])
        with self.assertRaisesRegex(ValueError, "Prior report changed"):
            previous_rows(self.target, self.manifest)

    def test_reject_different_inputs_or_plans(self):
        for key, value in (
            ("snapshots", "new"),
            ("config", "new"),
            ("plans", self.manifest["plans"] | {"V0": "new"}),
        ):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, key):
                freeze_previous(self.source, self.target, self.manifest | {key: value})

    def test_reject_incomplete_measurements(self):
        self.rows[0]["complete_usage"] = False
        with (
            patch("bkms.study.comparison", return_value=self.rows),
            self.assertRaisesRegex(ValueError, "incomplete"),
        ):
            freeze_previous(self.source, self.target, self.manifest)
