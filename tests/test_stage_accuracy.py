"""Check the report against controlled changes to the six documented outputs."""

import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory

from bkms.cli import main
from bkms.config import DEFAULTS
from bkms.evaluation import score_stages
from bkms.optimizer.use_case import SEMANTIC_NODES, read_case
from bkms.store import Store, dumps

DOCUMENT = Path(__file__).resolve().parents[1] / "docs" / "Use Case.md"


class StageAccuracyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.case = read_case(DOCUMENT)

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name))
        config = {"document_sha256": self.case.source_hash, "total_pages_in_db": 669}
        self.store.data.update(
            run=dict(
                DEFAULTS, run_id="fixture", status="completed", started_at="", config_json=dumps(config)
            ),
            inputs=[{"page_id": p} for p in range(1, 670)],
        )
        self.steps = dict(zip(SEMANTIC_NODES, range(1, 7), strict=True))
        for name, step in self.steps.items():
            self.store.data["steps"].append({"name": name, "step_id": step, "status": "completed"})
            for i, row in enumerate(reversed(self.case.stage_tables[name])):
                self.store.data["rows"].append({"row_no": i, "step_id": step, "row_json": dumps(row)})

    def find_row(self, stage, page_id, **fields):
        for record in self.store.records("rows"):
            if record["step_id"] == self.steps[stage]:
                row = json.loads(record["row_json"])
                if row["page_id"] == page_id and fields.items() <= row.items():
                    return record
        self.fail(f"Missing fixture row for {stage} on page {page_id}")

    def test_report_all_stages_with_reordered_rows(self):
        self.store.save()
        out = io.StringIO()
        with redirect_stdout(out):
            main(
                [
                    "report",
                    "--runs-dir",
                    str(self.store.directory),
                    "--run-id",
                    "fixture",
                    "--document",
                    str(DOCUMENT),
                ]
            )
        scores = json.loads(out.getvalue().splitlines()[1])["stage_accuracy"]
        self.assertEqual(scores["status"], "before_review")
        for stage, total in zip(SEMANTIC_NODES, (669, 669, 669, 1, 3, 13), strict=True):
            self.assertEqual(scores[stage]["total_pages"], total)
            self.assertEqual(scores[stage]["accuracy_pct"], 100)
        for stage, total in zip(SEMANTIC_NODES, (1, 3, 13, 1, 18, 2), strict=True):
            self.assertEqual(scores[stage]["precision_total"], total)
            self.assertEqual(scores[stage]["precision_pct"], 100)
            self.assertEqual(scores[stage]["recall_total"], total)
            self.assertEqual(scores[stage]["recall_hits"], total)
            self.assertEqual(scores[stage]["recall_pct"], 100)
        self.assertEqual(scores["DE"]["matched_rows"], 18)
        self.assertEqual(scores["ME"]["matched_rows"], 1)

    def test_apartment_scope(self):
        gt = self.case.stage_tables
        self.assertEqual([r["page_id"] for r in gt["M"]], [91])
        self.assertEqual([r["page_id"] for r in gt["D"]], [92, 93, 94])
        self.assertEqual({r["page_id"] for r in gt["DE"]}, {92})
        self.assertEqual([r["page_id"] for r in gt["S"]], list(range(140, 153)))
        self.assertEqual([(r["page_id"], r["detail_code"]) for r in gt["ME"]], [(91, "F-10")])
        for stage, page in (("M", 551), ("D", 553)):
            self.store.data["rows"].append(
                {"step_id": self.steps[stage], "row_no": 1, "row_json": dumps({"page_id": page})}
            )
        scores = score_stages(self.store, DOCUMENT)
        for stage, page, precision in (("M", 551, 50), ("D", 553, 75)):
            self.assertEqual(scores[stage]["false_positives"], 1)
            self.assertEqual(scores[stage]["mismatch_page_ids"], [page])
            self.assertEqual(scores[stage]["precision_pct"], precision)
            self.assertEqual(scores[stage]["recall_pct"], 100)

    def test_empty_detail_page_and_skipped_page_are_distinct(self):
        self.store.data["rows"].remove(self.find_row("D", 94))
        scores = score_stages(self.store, DOCUMENT)
        self.assertEqual(scores["D"]["recall_pct"], 66.67)
        self.assertEqual(scores["DE"]["recall_pct"], 100)
        self.assertEqual(scores["DE"]["skipped_page_ids"], [94])
        self.assertEqual(scores["DE"]["accuracy_pct"], 66.67)
        record = self.find_row("DE", 92, detail_code="F-10")
        extra = dict(json.loads(record["row_json"]), page_id=93, detail_code="B-9A")
        self.store.data["rows"].append(dict(record, row_no=18, row_json=dumps(extra)))
        score = score_stages(self.store, DOCUMENT)["DE"]
        self.assertEqual(score["mismatch_page_ids"], [93, 94])
        self.assertEqual(score["false_positives"], 1)
        self.assertEqual(score["precision_pct"], 94.74)

    def test_skipped_page_remains_in_denominator(self):
        self.store.data["rows"].remove(self.find_row("M", 91))
        self.store.data["rows"].remove(self.find_row("ME", 91))
        scores = score_stages(self.store, DOCUMENT)
        self.assertEqual(scores["M"]["correct_pages"], 668)
        self.assertEqual(scores["M"]["false_negatives"], 1)
        self.assertEqual(scores["M"]["accuracy_pct"], 99.85)
        self.assertIsNone(scores["M"]["precision_pct"])
        self.assertEqual(scores["M"]["recall_pct"], 0)
        self.assertEqual(scores["ME"]["skipped_page_ids"], [91])
        self.assertEqual(scores["ME"]["accuracy_pct"], 0)
        self.assertIsNone(scores["ME"]["precision_pct"])
        self.assertEqual(scores["ME"]["recall_pct"], 0)
        self.assertEqual(scores["ME"]["missing_rows"], 1)

    def test_repeated_diagrams_and_layer_order(self):
        record = self.find_row("DE", 92, detail_code="F-10")
        self.store.data["rows"].append(dict(record, row_no=18))
        score = score_stages(self.store, DOCUMENT)["DE"]
        self.assertEqual(score["mismatch_page_ids"], [92])
        self.assertEqual(score["matched_rows"], 18)
        self.assertEqual(score["extra_rows"], 1)
        self.assertEqual(score["precision_pct"], 94.74)
        self.assertEqual(score["recall_pct"], 100)
        self.store.data["rows"].pop()
        row = json.loads(record["row_json"])
        row["materials"].reverse()
        record["row_json"] = dumps(row)
        score = score_stages(self.store, DOCUMENT)["DE"]
        self.assertEqual(score["mismatch_page_ids"], [92])
        self.assertEqual(score["matched_rows"], 17)
        self.assertEqual(score["accuracy_pct"], 66.67)
        self.assertEqual(score["precision_pct"], 94.44)
        self.assertEqual(score["recall_pct"], 94.44)

    def test_missing_detail_only_reduces_recall(self):
        self.store.data["rows"].remove(self.find_row("DE", 92, detail_code="F-2"))
        score = score_stages(self.store, DOCUMENT)["DE"]
        self.assertEqual(score["precision_pct"], 100)
        self.assertEqual(score["recall_pct"], 94.44)
        self.assertEqual(score["false_negatives"], 1)

    def test_incorrect_section_issue_and_extra_result(self):
        record = self.find_row("G", 146)
        row = json.loads(record["row_json"])
        row["차이·미확인 항목"][0]["segment_no"] = 1
        record["row_json"] = dumps(row)
        self.store.data["rows"].append(dict(record, row_json=dumps(dict(row, page_id=200))))
        score = score_stages(self.store, DOCUMENT)["G"]
        self.assertEqual(score["mismatch_page_ids"], [146])
        self.assertEqual(score["extra_page_ids"], [200])
        self.assertEqual(score["correct_pages"], 12)
        self.assertEqual(score["precision_pct"], 66.67)
        self.assertEqual(score["false_positives"], 1)
        self.assertEqual(score["recall_pct"], 100)

    def test_mismatch_recall_counts_missed_and_misclassified_pages(self):
        self.store.data["rows"].remove(self.find_row("S", 146))
        self.store.data["rows"].remove(self.find_row("G", 146))
        scores = score_stages(self.store, DOCUMENT)
        self.assertEqual(scores["S"]["recall_pct"], 92.31)
        self.assertEqual(scores["G"]["recall_target"], "불일치")
        self.assertEqual(scores["G"]["precision_pct"], 100)
        self.assertEqual(scores["G"]["recall_pct"], 50)
        record = self.find_row("G", 148)
        record["row_json"] = dumps({**json.loads(record["row_json"]), "판정": "확인 불가"})
        score = score_stages(self.store, DOCUMENT)["G"]
        self.assertIsNone(score["precision_pct"])
        self.assertEqual(score["recall_pct"], 0)

    def test_fused_decision_is_independent_of_nonempty_records(self):
        self.store.data["steps"].pop(0)
        self.store.data["rows"] = [r for r in self.store.data["rows"] if r["step_id"] != self.steps["M"]]
        for page in range(1, 670):
            records = [r for r in self.case.stage_tables["ME"] if r["page_id"] == page]
            self.store.data["audits"].append(
                {
                    "step_id": self.steps["ME"],
                    "input_json": dumps({"page_id": page}),
                    "answer_json": dumps({"decision": page == 91, "records": records}),
                }
            )
        scores = score_stages(self.store, DOCUMENT)
        self.assertEqual(scores["M"]["true_positives"], 1)
        self.assertEqual(scores["ME"]["correct_pages"], 1)
        self.store.data["audits"][550]["answer_json"] = dumps({"decision": True, "records": []})
        score = score_stages(self.store, DOCUMENT)["M"]
        self.assertEqual(score["mismatch_page_ids"], [551])
        self.assertEqual(score["precision_pct"], 50)
        self.store.data["audits"][90]["answer_json"] = dumps({"decision": False, "records": [{}]})
        with self.assertRaisesRegex(ValueError, "Invalid fused"):
            score_stages(self.store, DOCUMENT)

    def test_incomplete_input_or_changed_document_has_no_score(self):
        self.assertEqual(score_stages(self.store, Path(__file__)), {"status": "document_mismatch"})
        self.store.data["inputs"].pop()
        self.assertEqual(score_stages(self.store, DOCUMENT), {"status": "incomplete_input"})
        self.store.data["run"]["status"] = "failed"
        self.assertEqual(score_stages(self.store, DOCUMENT), {"status": "incomplete"})
