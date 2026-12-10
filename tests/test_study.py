"""Study lifecycle tests use temporary blank PDFs and a fake, metered client."""

import copy
import json
import sqlite3
import uuid
from argparse import Namespace

import pandas as pd
import pymupdf
import pytest
from test_executor import Model

from bkms import study
from bkms.optimizer.use_case import read_case
from bkms.store import Store, digest, dumps


@pytest.fixture
def prepared(tmp_path, optimizer_case, monkeypatch):
    pytest.importorskip("tiktoken")
    case = copy.deepcopy(optimizer_case)
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    query = (
        (root / "docs/Use Case.md").read_text().split("# Ground Truth")[0].replace("전체 669쪽", "전체 3쪽")
    )
    query += """# Ground Truth
## 판정
- 전체 판정: **불일치**.
## 차이·미확인 항목
| detail_page_id | section_page_id | segment_no | issue |
| --- | --- | --- | --- |
| 2 | 3 | 1 | 재료 B 대신 재료 C |
"""
    document = tmp_path / "query.md"
    document.write_text(query)
    for row in case.pages:
        row.update(page_text="synthetic OCR", ocr_status="ok", ocr_metadata="{}")
    case.source_hash = read_case(document).source_hash
    database = tmp_path / "pages.sqlite"
    with sqlite3.connect(database) as connection:
        pd.DataFrame(case.pages).to_sql("pages", connection, index=False)
    pdf = tmp_path / "blank.pdf"
    with pymupdf.open() as doc:
        for _ in range(3):
            doc.new_page(width=100, height=100)
        doc.save(pdf)
    workload = tmp_path / "workload.json"
    workload.write_text(
        dumps(
            {
                "source_sha256": case.source_hash,
                "pages": case.pages,
                "filter_ids": case.filter_ids,
                "extracted": case.extracted,
                "expected_rows": case.expected_rows,
            }
        )
    )
    args = Namespace(
        directory=tmp_path / "study",
        document=document,
        workload=workload,
        operators=root / "docs/Semantic Operators.md",
        database=database,
        pdf=pdf,
        dpi=72,
        encoding="o200k_base",
        image_profile="patch_high2500_1.2",
        uncertainty=0.25,
        restriction_retry=0,
        reason_tokens=32,
        reasoning_tokens=0,
        input_overhead=0,
        model="test-model",
        reasoning_effort="low",
        codex="NEVER_EXECUTE",
        timeout=60,
        max_calls=100,
        max_input_chars=300000,
    )

    class MeteredModel(Model):
        preflights = 0
        model_calls = 0
        fail_variant = None

        def __init__(self, config, store, run_id=None):
            super().__init__(case)
            self.config, self.store, self.run_id = config, store, run_id

        def preflight(self):
            type(self).preflights += 1
            return "fake-cli"

        def complete(self, **call):
            type(self).model_calls += 1
            config = json.loads(self.store.data["run"]["config_json"])
            failed = config["variant"] == self.fail_variant
            answer = None if failed else super().complete(**call)
            self.store.insert(
                "calls",
                {
                    "call_id": uuid.uuid4().hex,
                    "mode": call["mode"],
                    "thread_id": uuid.uuid4().hex,
                    "prompt": call["prompt"],
                    "logical_id": call["logical_id"],
                    "step_id": call["step_id"],
                    "status": "failed" if failed else "completed",
                    "input_tokens": None if failed else 100,
                    "output_tokens": None if failed else 20,
                    "cached_input_tokens": None if failed else 30,
                    "reasoning_output_tokens": None if failed else 4,
                    "usage_complete": 0 if failed else 1,
                },
            )
            if failed:
                raise RuntimeError("synthetic failure")
            return answer

    monkeypatch.setattr(study, "CodexClient", MeteredModel)
    return args, MeteredModel, case


def test_prepare_freezes_selection_without_executing_and_preserves_existing(prepared):
    args, client, _ = prepared
    manifest = study.prepare(args)
    assert client.model_calls == client.preflights == 0
    assert not (args.directory / "runs").exists()
    assert manifest["selection"]["auto"] == study.choose(manifest["selection"]["estimates"])
    assert set(manifest["plans"]) == {f"V{i}" for i in range(8)}
    original = (args.directory / "selection.json").read_bytes()
    with pytest.raises(ValueError, match="already exists"):
        study.prepare(args)
    assert (args.directory / "selection.json").read_bytes() == original


@pytest.mark.parametrize("chosen,count,total,saving", [("V0", 1, 12, 0), ("V7", 2, 18, 0.5)])
def test_run_executes_each_plan_once_and_reports_real_usage(
    prepared, monkeypatch, chosen, count, total, saving
):
    args, client, _ = prepared
    monkeypatch.setattr(study, "choose", lambda estimates: chosen)
    study.prepare(args)
    study.run_study(args)
    assert client.model_calls == total
    assert len(list((args.directory / "runs").glob("*.json"))) == count
    rows = study.comparison(args.directory)
    assert rows[0]["total_tokens"] == 1440  # excludes cached/reasoning subsets
    assert rows[1]["saving"] == saving
    assert all(row["review"] == "정답" for row in rows)
    report = (args.directory / "report.md").read_text()
    assert report.count("| 계획 |") == 1
    with pytest.raises(ValueError, match="once"):
        study.run_study(args)
    assert client.model_calls == total


@pytest.mark.parametrize("target", ["selection", "operators", "pdf", "database", "code"])
def test_changed_inputs_refuse_execution_before_preflight(prepared, monkeypatch, target):
    args, client, _ = prepared
    study.prepare(args)
    if target == "selection":
        data = study.read_json(args.directory / "selection.json")
        data["selection"]["auto"] = "changed"
        study.write_json(args.directory / "selection.json", data)
    elif target == "operators":
        (args.directory / "operators.md").write_text("changed")
    elif target == "code":
        monkeypatch.setattr("bkms.cli.code_hash", lambda: "changed")
    else:
        path = getattr(args, target)
        path.write_bytes(path.read_bytes() + b"changed")
    with pytest.raises(ValueError, match="modified|changed"):
        study.run_study(args)
    assert client.model_calls == client.preflights == 0


def test_failure_is_saved_and_saving_remains_na(prepared, monkeypatch):
    args, client, _ = prepared
    monkeypatch.setattr(study, "choose", lambda estimates: "V7")
    study.prepare(args)
    client.fail_variant = "V0"
    with pytest.raises(RuntimeError, match="incomplete"):
        study.run_study(args)
    assert study.read_json(args.directory / "state.json")["status"] == "failed"
    rows = study.comparison(args.directory)
    assert rows[0]["status"] == "failed" and rows[0]["review"] == "미완료"
    assert rows[1]["status"] == "completed" and rows[1]["saving"] is None
    assert "N/A" in (args.directory / "report.md").read_text()


def test_equal_but_wrong_answers_are_not_marked_correct_and_human_review_is_bound(prepared, monkeypatch):
    args, _, _ = prepared
    monkeypatch.setattr(study, "choose", lambda estimates: "V0")
    study.prepare(args)
    study.run_study(args)
    state = study.read_json(args.directory / "state.json")
    store = Store.read(args.directory / "runs", state["runs"]["V0"])
    final = store.data["rows"][-1]
    wrong = json.loads(final["row_json"])
    wrong["차이·미확인 항목"] = []  # same verdict, missing the issue and citation
    final["row_json"] = dumps(wrong)
    store.save()
    assert all(row["review"] == "오답" for row in study.comparison(args.directory))
    review = Namespace(directory=args.directory, plan="AUTO", verdict="오답", note="차이 및 출처 누락")
    rows = study.review_study(review)
    assert all(row["review"] == "오답" for row in rows)
    saved = study.read_json(args.directory / "state.json")["reviews"]["V0"]
    assert saved["answer_sha256"] == digest(study.result_answer(store))


def test_incomplete_usage_never_claims_saving(prepared, monkeypatch):
    args, _, _ = prepared
    monkeypatch.setattr(study, "choose", lambda estimates: "V0")
    study.prepare(args)
    study.run_study(args)
    state = study.read_json(args.directory / "state.json")
    store = Store.read(args.directory / "runs", state["runs"]["V0"])
    store.data["calls"][0]["usage_complete"] = 0
    store.save()
    assert study.comparison(args.directory)[1]["saving"] is None


def test_metered_failed_attempt_in_a_completed_run_is_included(prepared, monkeypatch):
    args, _, _ = prepared
    monkeypatch.setattr(study, "choose", lambda estimates: "V0")
    study.prepare(args)
    study.run_study(args)
    state = study.read_json(args.directory / "state.json")
    store = Store.read(args.directory / "runs", state["runs"]["V0"])
    store.insert(
        "calls",
        {
            "call_id": "recovered-failure",
            "mode": "text",
            "status": "failed",
            "input_tokens": 10,
            "output_tokens": 2,
            "usage_complete": 1,
        },
    )
    rows = study.comparison(args.directory)
    assert rows[0]["total_tokens"] == 1452
    assert rows[1]["saving"] == 0


def test_prepare_rejects_stale_ocr_workload_without_model_calls(prepared):
    args, client, _ = prepared
    with sqlite3.connect(args.database) as connection:
        connection.execute("UPDATE pages SET page_text='changed OCR' WHERE page_id=1")
    with pytest.raises(ValueError, match="page/OCR differs"):
        study.prepare(args)
    assert client.model_calls == client.preflights == 0
    assert not args.directory.exists()


def test_different_variant_ids_with_identical_plans_execute_only_once(prepared, monkeypatch):
    args, client, case = prepared
    variants = study.candidates(case.plan)
    variants[7].rewrite.plan = variants[0].rewrite.plan.clone()
    variants[7].rewrite.applied = []
    monkeypatch.setattr(study, "candidates", lambda plan: variants)
    monkeypatch.setattr(study, "choose", lambda estimates: "V7")
    study.prepare(args)
    study.run_study(args)
    assert client.model_calls == 12
    assert len(list((args.directory / "runs").glob("*.json"))) == 1
    rows = study.comparison(args.directory)
    assert rows[1]["saving"] == 0
    assert not any(rows[1]["rules"].values())
