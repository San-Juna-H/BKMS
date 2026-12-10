"""Regression tests for documented contracts; no real model or source-data access."""

import copy
import json

import pandas as pd
import pytest
from conftest import response

from bkms.executor import execute_plan
from bkms.optimizer import Plan, candidates, col
from bkms.optimizer.token_cost import Assumptions, PromptBook, choose
from bkms.optimizer.token_plan import compare, planned_calls
from bkms.prompts import aggregate_columns
from bkms.semantic import SemAggregate, obj
from bkms.study import assess_answer


@pytest.mark.parametrize("variant", [0, 7])
def test_sorted_run_json_preserves_plan_columns(optimizer_case, variant):
    plan = candidates(optimizer_case.plan)[variant].rewrite.plan
    restored = Plan.from_dict(json.loads(json.dumps(plan.to_dict(), sort_keys=True)))
    assert restored.schemas() == plan.schemas()
    assert restored.fingerprint() == plan.fingerprint()
    assert optimizer_case.run(restored).aggregate_inputs == optimizer_case.run(plan).aggregate_inputs


def test_column_order_affects_plan_identity():
    plan = Plan()
    plan.add("source", "Scan", relation="test", columns=["a", "b"])
    plan.add("result", "Project", "source", fields={"a": col("a"), "b": col("b")})
    plan.outputs = {"result": "result"}
    other = plan.clone()
    other.nodes["result"].params["fields"] = {"b": col("b"), "a": col("a")}
    assert plan.fingerprint() != other.fingerprint()


@pytest.mark.parametrize(
    "schema,result",
    [
        (True, {"arbitrary": 1}),
        ({"type": ["object", "string"]}, {"arbitrary": 1}),
        (obj({"reason": {"type": "string"}}), {"reason": "result reason"}),
        ({"type": "object", "properties": {"declared": {"type": "integer"}}}, {"extra": 3}),
        (obj({"value": {"type": ["integer", "null"]}}), {"value": None}),
    ],
)
def test_aggregate_accepts_documented_result_schema_in_api_and_dag(context, schema, result):
    answer = response({"result": result, "reason": "outer evidence"})
    ctx = context([answer, answer])
    frame = pd.DataFrame(columns=["value"])
    direct = ctx.run(SemAggregate("summarize", ["value"], schema, name="direct"), frame)
    plan = Plan()
    plan.add("P", "Scan", relation="test", columns=["value"])
    plan.add("G", "SemAggregate", "P", instruction="summarize", fields=["value"], result_schema=schema)
    plan.outputs = {"result": "G"}
    dag = execute_plan(plan, {"test": frame}, ctx).outputs["result"]
    assert list(direct.columns) == list(aggregate_columns(schema)) == list(dag.columns)
    assert direct.to_dict("records") == dag.to_dict("records")
    assert direct.iloc[0]["reason"] == "outer evidence"
    assert len(ctx.client.calls) == 2


def test_aggregate_default_schema_and_empty_input(context):
    ctx = context([response({"result": "empty", "reason": "no input"})])
    out = ctx.run(SemAggregate("summarize", ["page_image"]), pd.DataFrame(columns=["page_id"]))
    assert out.iloc[0]["result"] == "empty"
    assert ctx.client.calls[0]["images"] == []


def test_answer_review_distinguishes_wrong_pending_and_unavailable(optimizer_case):
    expected = optimizer_case.documented_answer
    assert assess_answer(expected, expected)[0] == "정답"
    for mutation in ("verdict", "missing", "extra", "citation"):
        actual = copy.deepcopy(expected)
        if mutation == "verdict":
            actual["판정"] = "일치"
        elif mutation == "missing":
            actual["차이·미확인 항목"] = []
        elif mutation == "extra":
            actual["차이·미확인 항목"].append({**actual["차이·미확인 항목"][0], "segment_no": 100})
        else:
            actual["차이·미확인 항목"][0]["section_page_id"] = 100
        assert assess_answer(actual, expected)[0] == "오답"
    actual = copy.deepcopy(expected)
    actual["차이·미확인 항목"][0]["issue"] = "설명을 다시 표현했다"
    assert assess_answer(actual, expected)[0] == "검수 대기"
    actual["차이·미확인 항목"].append(
        {**actual["차이·미확인 항목"][0], "issue": "같은 구간의 차이를 나누어 설명"}
    )
    assert assess_answer(actual, expected)[0] == "검수 대기"
    assert assess_answer(expected, None)[0] == "미평가"
    assert assess_answer(None, expected)[0] == "미완료"


def test_token_planner_counts_original_extraction_for_uncertain_empty_keys(optimizer_case):
    case = copy.deepcopy(optimizer_case)
    case.extracted["ME"][1][0].update(detail_code=None, missing=["기호 판독 불가"])
    book = PromptBook()
    pages = {r["page_id"]: r for r in case.pages}
    plan = candidates(case.plan)[3]
    calls = planned_calls(plan, case, book, pages)
    fallback = next(c for c in calls if c["phase"] == "restriction_fallback")
    assert "_allowed_keys" not in fallback["input_json"]
    assert fallback["sample_output"]["answer"]["records"] == case.extracted["DE"][2]
    assert fallback["weight"] == {"kind": "always"}


def test_token_planner_restricts_prompt_before_input_limit_and_charges_fallback(optimizer_case):
    candidate = candidates(optimizer_case.plan)[3]
    restricted = next(n for n in candidate.rewrite.plan.nodes.values() if n.params.get("restriction"))
    restricted.params["instruction"] += "x" * 20000
    pages = {r["page_id"]: r for r in optimizer_case.pages}
    calls = planned_calls(candidate, optimizer_case, PromptBook(), pages, max_input_chars=15000)
    assert len(calls) == 12
    assert any(c["phase"] == "restriction_fallback" for c in calls)
    assert all(len(c["prompt"]) <= 15000 for c in calls)


def test_auto_excludes_over_limit_candidates_and_rejects_nonfinite_costs(optimizer_case):
    from types import SimpleNamespace

    pages = {r["page_id"]: {**r, "page_text": "x" * 20000} for r in optimizer_case.pages}
    images = {key: {"width": 100, "height": 100} for key in pages}
    profiles, _ = compare(
        optimizer_case,
        PromptBook(),
        pages,
        images,
        SimpleNamespace(encode=lambda text, **kwargs: list(text)),
        Assumptions(),
        max_input_chars=15000,
    )
    for profile in profiles:
        by_id = {r["id"]: r for r in profile["candidates"]}
        assert not by_id["V1"]["feasible"]
        assert by_id[profile["auto"]]["feasible"]
    with pytest.raises(ValueError, match="finite"):
        choose([{"id": "V0", "total": float("nan")}])
    assert choose([{"id": "V0", "total": 1, "feasible": False}, {"id": "V1", "total": 2}]) == "V1"


def test_inadequate_restricted_records_are_charged_even_with_zero_retry_rate(optimizer_case):
    case = copy.deepcopy(optimizer_case)
    case.extracted["DE"][2][0]["missing"] = ["층 판독 불가"]
    pages = {r["page_id"]: r for r in case.pages}
    calls = planned_calls(candidates(case.plan)[3], case, PromptBook(), pages)
    assert next(c for c in calls if c["phase"] == "restriction_retry")["weight"] == {"kind": "always"}


@pytest.mark.parametrize(
    "setting,value", [("model", "another-model"), ("reasoning_effort", "high"), ("strategy", "unknown")]
)
def test_executor_rejects_unhonored_settings_before_any_call(context, setting, value):
    plan = Plan()
    plan.add("P", "Scan", relation="test", columns=["text"])
    plan.add("F", "SemFilter", "P", instruction="filter", fields=["text"], **{setting: value})
    plan.outputs = {"result": "F"}
    ctx = context([])
    with pytest.raises(ValueError, match="Declared|Unsupported strategy"):
        execute_plan(plan, {"test": pd.DataFrame([{"text": "test"}])}, ctx)
    assert ctx.client.calls == []


def test_cli_rejects_conflicting_use_case_strategy_before_preflight(monkeypatch):
    from argparse import Namespace

    from bkms.cli import run
    from bkms.codex import CodexClient

    def forbidden(*args, **kwargs):
        raise AssertionError("No Codex process may be started")

    monkeypatch.setattr(CodexClient, "preflight", forbidden)
    with pytest.raises(ValueError, match="strategy conflicts"):
        run(Namespace(config=None, task="use-case", variant="V0", strategy="cascade"))
