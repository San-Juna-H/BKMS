"""Drive production prompt assembly, executor and scorer with deterministic, offline answers."""

import json
import unittest
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
from jsonschema import ValidationError

from bkms.core import Context
from bkms.evaluation import score_stages
from bkms.executor import execute_plan
from bkms.optimizer import Plan, Rules, candidates, optimize
from bkms.optimizer.use_case import SEMANTIC_NODES, read_case
from bkms.prompts import PromptBook
from bkms.store import Store, dumps, step_rows

DOCS = Path(__file__).resolve().parents[1] / "docs"
DOCUMENT = DOCS / "Use Case.md"


class MemoryStore(Store):
    def save(self):
        pass


class Pages:
    def __init__(self, rows):
        self.rows = {r["page_id"]: r for r in rows}

    def page(self, row, key):
        return self.rows[row[key]]

    def image(self, row, key):
        return f"image-{row[key]}.png"


class FixtureClient:
    """Read the wire request, not the plan, and return a response for that exact schema."""

    def __init__(self, case, *, uncertain=None, faulty=None):
        self.config = SimpleNamespace(workers=1)
        self.calls = []
        self.gt = case.stage_tables
        self.instructions = {case.plan.nodes[k].params["instruction"]: k for k in SEMANTIC_NODES}
        self.pages = {k: {r["page_id"] for r in self.gt[k]} for k in ("M", "D", "S")}
        self.uncertain = uncertain or set()
        self.faulty = faulty

    def complete(self, *, prompt, schema, images, mode, **kwargs):
        assert "Ground Truth" not in prompt and "F-10" not in prompt.split("# Input")[0]
        task, data = prompt.split("# Task Instruction\n")[1].split("# Input\n")
        task = task.strip()
        payload = json.loads(data)
        batch = isinstance(payload, list)
        parts = payload if batch else [payload]
        row_batch = batch and "row_id" in parts[0]
        if row_batch:
            assert [item["row_id"] for item in parts] == list(range(1, len(parts) + 1))
            parts = [item["input"] for item in parts]
        media = [p["page_image" if mode == "image" else "page_text"] for p in parts]
        ids = [p["page_id"] for p in media]
        if mode == "image":
            assert [p["attachment"] for p in media] == list(range(1, len(ids) + 1))
            assert images == [f"image-{i}.png" for i in ids]
        else:
            assert images == [] and all("text" in p for p in media)
        props = schema["properties"]["answer"]["properties"]
        answer = {"reason": "fixture"}
        sufficient = True
        predicates = []
        if (batch and not row_batch) or (
            "records" in props and "predicate_id" in props["records"]["items"]["properties"]
        ):
            if batch:
                assert "다른 쪽" in prompt and "Input은 한 행" not in prompt
            conditions = json.loads(task if batch else task.split("조건 목록: ")[1])
            predicates = [c["predicate_id"] for c in conditions]
            records = []
            for i in ids:
                for c in conditions:
                    name = self.instructions[c["instruction"]]
                    enough = (i, name) not in self.uncertain or (mode == "image" and not batch)
                    sufficient &= enough
                    correct = i in self.pages[name]
                    records.append(
                        dict(
                            {"page_id": i} if batch else {},
                            predicate_id=c["predicate_id"],
                            decision=correct if enough or batch else not correct,
                            evidence={"sufficient": enough},
                            reason="fixture",
                        )
                    )
            answer["records"] = records[::-1]
            if batch and self.faulty == "duplicate":
                answer["records"][0] = answer["records"][1]
            if batch and self.faulty == "missing":
                answer["records"].pop()
            if batch and self.faulty == "outside":
                answer["records"][0]["page_id"] = 9999
        else:
            if row_batch:
                assert "answer.items" in prompt
                props = props["items"]["items"]["properties"]["answer"]["properties"]
            fused = "decision" in props and "records" in props
            if fused:
                assert "필터 조건을 먼저" in prompt
                condition, task = task.removeprefix("필터 조건\n").split("\n\n통과한 경우의 추출 지시\n")
                parent = self.instructions[condition]
            stage = self.instructions[task]
            results = []
            for index, page in enumerate(ids, 1):
                enough = mode == "image" or (
                    (page, stage) not in self.uncertain
                    and (not fused or (page, parent) not in self.uncertain)
                )
                sufficient &= enough
                item = {"reason": "fixture"}
                if "records" in props:
                    fields = props["records"]["items"]["properties"]
                    item["records"] = (
                        [{k: r[k] for k in fields} for r in self.gt[stage] if r["page_id"] == page]
                        if enough
                        else []
                    )
                    if fused:
                        item["decision"] = page in self.pages[parent] and enough
                        if self.faulty == "contradiction" and item["records"]:
                            item["decision"] = False
                elif "decision" in props:
                    item["decision"] = (page in self.pages[stage]) == enough
                else:
                    assert stage == "G"
                    row = next(r for r in self.gt["G"] if r["page_id"] == page)
                    item = {
                        "result": {key: row[key] for key in ("판정", "차이·미확인 항목")},
                        "reason": row["reason"],
                    }
                    if not enough:
                        item["result"]["판정"] = "확인 불가"
                results.append({"row_id": index, "answer": item, "evidence": {"sufficient": enough}})
            if row_batch:
                answer["items"] = results[::-1]
                if self.faulty == "row-duplicate" and len(results) > 1:
                    answer["items"][0]["row_id"] = answer["items"][1]["row_id"]
                if self.faulty == "row-missing":
                    answer["items"].pop()
                if self.faulty == "row-outside":
                    answer["items"][0]["row_id"] = 9999
            else:
                answer = results[0]["answer"]
        self.calls.append((mode, ids, predicates))
        return {"answer": answer, "evidence": {"sufficient": sufficient}}


class ExperimentPlansTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.case = read_case(DOCUMENT)
        cls.book = PromptBook(DOCS / "Semantic Operators.md")
        cls.plans = {
            c.id: Plan.from_dict(json.loads(dumps(c.rewrite.plan.to_dict())))
            for c in candidates(cls.case.plan)
        }

    def execute(self, variant, ids=(91, 92, 93, 140, 143, 146, 148, 551, 553), **options):
        client = FixtureClient(self.case, **options)
        store = MemoryStore(".")
        store.data.update(
            run={
                "run_id": "fixture",
                "status": "completed",
                "config_json": dumps(
                    {
                        "total_pages_in_db": 669,
                        "document_sha256": self.case.source_hash,
                        "plan": self.plans[variant].to_dict(),
                    }
                ),
            },
            inputs=[{"page_id": i} for i in ids],
        )
        rows = [
            dict.fromkeys(self.case.plan.schemas()["P"], "") | {"page_id": i, "page_no": i, "title": str(i)}
            for i in ids
        ]
        context = Context(client, Pages(rows), store, "fixture", prompts=self.book)
        execute_plan(
            self.plans[variant], {"pages": pd.DataFrame(rows, columns=self.case.plan.schemas()["P"])}, context
        )
        return client.calls, store

    def test_single_rules_cover_all_matching_nodes(self):
        singles = {
            "V5": ("filter_fusion", {"M", "D", "S"}),
            "V6": ("filter_extract_fusion", {"M", "D", "ME", "DE"}),
            "V7": ("batch", set(SEMANTIC_NODES)),
            "V8": ("cascade", set(SEMANTIC_NODES)),
        }
        for candidate in candidates(self.case.plan):
            if candidate.id in singles:
                rule, nodes = singles[candidate.id]
                changes = candidate.rewrite.applied
                self.assertEqual({change["rule"] for change in changes}, {rule})
                self.assertEqual({n for change in changes for n in change["nodes"]}, nodes)

    def test_nine_plans_and_join(self):
        self.assertEqual(list(self.plans), [f"V{i}" for i in range(9)])
        batches = {"V1": [5, 4, 2, 4], "V2": [5, 4] * 3 + [4], "V7": [5, 4] * 3 + [2, 4]}
        for name, count in zip(self.plans, (34, 5, 7, 16, 31, 16, 31, 9, 34), strict=True):
            with self.subTest(name=name):
                calls, store = self.execute(name)
                self.assertEqual(len(calls), count)
                self.assertEqual([r["page_id"] for r in step_rows(store, "G")], [140, 143, 146, 148])
                self.assertEqual(len(step_rows(store, "DE")), 18)
                self.assertEqual(len(step_rows(store, "ME")), 1)
                self.assertEqual(len(step_rows(store, "J")), 1)
                self.assertEqual(step_rows(store, "J")[0]["detail"]["detail_code"], "F-10")
                self.assertEqual([len(ids) for _, ids, _ in calls if len(ids) > 1], batches.get(name, []))
                if name in ("V2", "V4", "V6"):
                    steps = {s["name"]: s["step_id"] for s in store.records("steps")}
                    for origin, extract in (("M", "ME"), ("D", "DE")):
                        self.assertNotIn(origin, steps)
                        self.assertEqual(
                            self.plans[name].nodes[extract].params["filter_extract"]["origin"], origin
                        )
                        audits = store.audits(steps[extract])
                        self.assertEqual(len(audits), 9)
                        for audit in audits:
                            self.assertTrue(
                                {"records", "decision"} <= json.loads(audit["answer_json"]).keys()
                            )

    def test_cascade_rechecks_only_uncertain_conditions(self):
        calls, store = self.execute("V3", uncertain={(92, "D"), (92, "S")})
        self.assertEqual(
            [(ids, p) for mode, ids, p in calls if mode == "image" and p], [([92], ["p2", "p3"])]
        )
        self.assertEqual([r["page_id"] for r in step_rows(store, "D")], [92, 93])
        calls, store = self.execute("V4", uncertain={(92, "D"), (92, "S")})
        self.assertEqual(len(calls), 33)
        self.assertEqual([ids for mode, ids, _ in calls if mode == "image"], [[92], [92]])
        self.assertEqual(len(step_rows(store, "DE")), 18)
        self.assertEqual(len(step_rows(store, "S")), 4)
        self.assertEqual(len(self.execute("V1", uncertain={(92, "D")})[0]), 5)

    def test_detail_sheets_with_no_floor_records_still_have_an_audit(self):
        for name in self.plans:
            with self.subTest(name=name):
                _, store = self.execute(name, ids=[91, 92, 93, 94, 153, 154, 553])
                step = next(s for s in store.records("steps") if s["name"] == "DE")
                outputs = {
                    json.loads(a["input_json"])["page_id"]: json.loads(a["answer_json"])
                    for a in store.audits(step["step_id"])
                }
                if name in ("V2", "V4", "V6"):
                    self.assertEqual(set(outputs), {91, 92, 93, 94, 153, 154, 553})
                    self.assertFalse(outputs[553]["decision"])
                    self.assertEqual(outputs[553]["records"], [])
                    outputs = {p: a for p, a in outputs.items() if a["decision"]}
                else:
                    self.assertEqual([r["page_id"] for r in step_rows(store, "D")], [92, 93, 94])
                self.assertEqual({p: len(a["records"]) for p, a in outputs.items()}, {92: 18, 93: 0, 94: 0})
                self.assertEqual(len(step_rows(store, "J")), 1)

    def test_cascade_replaces_uncertain_extractions_and_map_only(self):
        for name in ("V3", "V4", "V8"):
            with self.subTest(name=name):
                calls, store = self.execute(name, uncertain={(91, "ME"), (92, "DE"), (146, "G")})
                self.assertEqual([ids for mode, ids, _ in calls if mode == "image"], [[91], [92], [146]])
                self.assertEqual(len(step_rows(store, "DE")), 18)
                self.assertEqual(step_rows(store, "J")[0]["detail"]["detail_code"], "F-10")
                self.assertEqual(step_rows(store, "G")[2]["판정"], "불일치")
                for step in store.records("steps"):
                    if step["name"] in {"ME", "DE", "G"}:
                        audits = store.audits(step["step_id"])
                        self.assertEqual(len(audits), step["n_in"])
                        self.assertEqual(sum(a["mode"] == "image" for a in audits), 1)

    def test_invalid_responses_fail(self):
        for fault, error in (
            ("row-duplicate", ValueError),
            ("row-missing", ValidationError),
            ("row-outside", ValidationError),
            ("duplicate", ValueError),
            ("missing", ValidationError),
            ("outside", ValidationError),
        ):
            with self.subTest(fault=fault), self.assertRaises(error):
                self.execute("V1", faulty=fault)
        with self.assertRaisesRegex(ValueError, "rejected input"):
            self.execute("V2", faulty="contradiction")

    def test_no_batch_for_empty_input_and_final_singleton(self):
        self.assertEqual(self.execute("V1", ids=[])[0], [])
        calls, _ = self.execute("V1", ids=[91, 92, 93, 140, 143, 146])
        self.assertEqual([len(ids) for _, ids, p in calls if p], [5, 1])

    def test_invalid_combinations(self):
        for rules in (Rules(batch=True, cascade=True), Rules(filter_fusion=True, filter_extract_fusion=True)):
            with self.assertRaises(ValueError):
                optimize(self.case.plan, rules)

    def test_full_document_batch_and_conditional_scoring(self):
        for variant, count in (("V1", 139), ("V2", 405), ("V7", 407)):
            calls, store = self.execute(variant, ids=range(1, 670))
            self.assertEqual(len(calls), count)
            scores = score_stages(store, DOCUMENT)
            for stage in SEMANTIC_NODES:
                self.assertEqual(scores[stage]["precision_pct"], 100)
                self.assertEqual(scores[stage]["recall_pct"], 100)

    def test_fused_detail_filter_scored_separately_from_extraction(self):
        _, store = self.execute("V2", ids=range(1, 670))
        step = next(s for s in store.records("steps") if s["name"] == "DE")
        audits = {json.loads(a["input_json"])["page_id"]: a for a in store.audits(step["step_id"])}
        # Both pages have no records, but one should pass and the other should fail.
        audits[94]["answer_json"] = dumps({"decision": False, "records": []})
        audits[553]["answer_json"] = dumps({"decision": True, "records": []})
        scores = score_stages(store, DOCUMENT)
        self.assertEqual(scores["D"]["mismatch_page_ids"], [94, 553])
        self.assertEqual(scores["D"]["precision_pct"], 66.67)
        self.assertEqual(scores["D"]["recall_pct"], 66.67)
        self.assertEqual(scores["DE"]["skipped_page_ids"], [94])
        self.assertEqual(scores["DE"]["matched_rows"], 18)
        self.assertEqual(scores["M"]["mismatch_page_ids"], [])
        store.data["audits"].remove(audits[94])
        with self.assertRaisesRegex(ValueError, "one fused D/DE decision"):
            score_stages(store, DOCUMENT)
