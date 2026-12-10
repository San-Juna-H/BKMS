"""Execute synthetic DAGs against deterministic fakes, never the drawing or a model."""

import copy
import json
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest
from conftest import FakeSource, response

from bkms.core import Context
from bkms.executor import execute_plan
from bkms.optimizer import candidates
from bkms.optimizer.token_plan import payload_for
from bkms.prompts import PromptBook
from bkms.semantic import SemAggregate

ROOT = Path(__file__).resolve().parents[1]


def payload(call):
    return json.loads(call["prompt"].split("# Input\n", 1)[1])


class Model:
    def __init__(self, case, change=None):
        self.case, self.change, self.calls = case, change, []

    def complete(self, **call):
        self.calls.append(call)
        fields = call["schema"]["properties"]["answer"]["properties"]
        data = payload(call)
        instruction = call["prompt"].split("# Task Instruction\n")[1].split("\n\n# Input")[0]
        labels = {
            self.case.plan.nodes[n].params["instruction"]: ids for n, ids in self.case.filter_ids.items()
        }
        row = call["input_record"]
        if "decision" in fields:
            result = response({"decision": row["page_id"] in labels[instruction], "reason": "fixed"})
        elif "result" in fields:
            result = response({"result": self.case.documented_answer, "reason": "synthetic result"})
        else:
            schema = fields["records"]["items"]["properties"]
            if "predicate_id" in schema:
                conditions = json.loads(instruction.split("조건 목록: ")[1])
                records = [
                    {
                        "predicate_id": c["predicate_id"],
                        "decision": row["page_id"] in labels[c["instruction"]],
                        "reason": "fixed",
                        "evidence": {"sufficient": True, "missing": []},
                    }
                    for c in conditions
                ]
            else:
                origin = "ME" if "scope_label" in schema else "DE"
                records = copy.deepcopy(self.case.extracted[origin].get(row["page_id"], []))
                if "_allowed_keys" in data:
                    records = [
                        r
                        for r in records
                        if r["detail_code"] is not None
                        and r["detail_code"].replace("-", "") in data["_allowed_keys"]
                    ]
            result = response({"records": records, "reason": "fixed"})
        return self.change(call, result) if self.change else result


@pytest.fixture
def runtime(optimizer_case, store, tmp_path):
    def make(variant=0, change=None):
        case = copy.deepcopy(optimizer_case)
        pages = pd.DataFrame(case.pages, dtype=object)
        ctx = Context(Model(case, change), FakeSource(pages, tmp_path), store, store.test_run)
        plan = candidates(case.plan)[variant].rewrite.plan
        return case, pages, ctx, plan

    return make


@pytest.mark.parametrize("variant", range(8))
def test_all_variants_execute_documented_dag_and_aggregate_images(runtime, variant):
    case, pages, ctx, plan = runtime(variant)
    result = execute_plan(plan, {"pages": pages}, ctx)
    assert result.relations["U"].to_dict("records") == case.expected_rows
    assert result.outputs["result"].iloc[0]["판정"] == case.documented_answer["판정"]
    assert len(ctx.client.calls) == (6 if variant in {2, 4, 6, 7} else 12)
    final = ctx.client.calls[-1]
    assert len(final["images"]) == 1
    assert payload(final)[0].keys() == {"assignment", "detail"}
    assert payload(final)[1]["page_image"] == {"page_id": 3, "page_no": 3, "attachment": 1}
    expected, _ = payload_for(plan.nodes["G"], case.expected_rows, ctx.source.pages, "image")
    assert final["prompt"] == PromptBook(ROOT / "docs/Semantic Operators.md").render(
        plan.nodes["G"], expected
    )
    assert all(list(result.relations[n].columns) == list(columns) for n, columns in plan.schemas().items())


def test_fused_cascade_rechecks_only_uncertain_predicates(runtime):
    def change(call, answer):
        if (
            call["mode"] == "text"
            and "predicate_id" in str(call["schema"])
            and call["input_record"]["page_id"] == 1
        ):
            record = answer["answer"]["records"][1]
            record["evidence"] = {"sufficient": True, "missing": ["uncertain-only-here"]}
            record["reason"] = "DO_NOT_FORWARD_THIS_RESPONSE"
            answer["evidence"]["sufficient"] = False
        return answer

    _, pages, ctx, plan = runtime(4, change)
    execute_plan(plan, {"pages": pages}, ctx)
    initial, retry = ctx.client.calls[:2]
    assert [initial["mode"], retry["mode"]] == ["text", "image"]
    assert initial["logical_id"] == retry["logical_id"]
    assert retry["schema"]["properties"]["answer"]["properties"]["records"]["minItems"] == 1
    assert "DO_NOT_FORWARD_THIS_RESPONSE" not in retry["prompt"]
    assert '"predicate_id": "p2"' in retry["prompt"]
    assert '"predicate_id": "p1"' not in retry["prompt"]
    assert len(ctx.client.calls) == 7


def test_classifier_rejects_duplicate_or_missing_predicate(runtime):
    def change(call, answer):
        records = answer["answer"]["records"]
        records[1] = copy.deepcopy(records[0])
        return answer

    _, pages, ctx, plan = runtime(2, change)
    with pytest.raises(ValueError, match="each predicate exactly once"):
        execute_plan(plan, {"pages": pages}, ctx)
    assert len(ctx.client.calls) == 1
    assert ctx.store.data["steps"][-1]["status"] == "failed"


@pytest.mark.parametrize("uncertain_keys", [False, True])
def test_empty_keys_skip_only_when_confirmed(runtime, uncertain_keys):
    def change(call, answer):
        if "scope_label" in call["schema"]["properties"]["answer"].get("properties", {}).get(
            "records", {}
        ).get("items", {}).get("properties", {}):
            answer = response({"records": [], "reason": "empty"}, not uncertain_keys)
        return answer

    _, pages, ctx, plan = runtime(3, change)
    execute_plan(plan, {"pages": pages}, ctx)
    detail_calls = [
        c
        for c in ctx.client.calls
        if "materials"
        in c["schema"]["properties"]["answer"]["properties"]
        .get("records", {})
        .get("items", {})
        .get("properties", {})
    ]
    assert len(detail_calls) == int(uncertain_keys)
    if detail_calls:
        assert "_allowed_keys" not in payload(detail_calls[0])


def test_restriction_fallback_is_independent_and_counted(runtime):
    def change(call, answer):
        if "_allowed_keys" in payload(call):
            return response({"records": [], "reason": "DO_NOT_FORWARD_RESTRICTION"}, False, ["unreadable"])
        return answer

    case, pages, ctx, plan = runtime(3, change)
    result = execute_plan(plan, {"pages": pages}, ctx)
    first = next(i for i, c in enumerate(ctx.client.calls) if "_allowed_keys" in payload(c))
    restricted, fallback = ctx.client.calls[first : first + 2]
    assert restricted["logical_id"] == fallback["logical_id"]
    assert "_allowed_keys" not in payload(fallback)
    assert "DO_NOT_FORWARD_RESTRICTION" not in fallback["prompt"]
    assert result.relations["U"].to_dict("records") == case.expected_rows
    assert len(ctx.client.calls) == 13
    assert any("insufficient_extraction_evidence" in a["routing_json"] for a in ctx.store.data["audits"])


def test_input_limit_uses_original_extraction_without_failed_model_call(runtime):
    case, pages, ctx, plan = runtime(3)
    # Enlarge only the restriction instruction; all original prompts fit.
    restricted = next(n for n in plan.nodes.values() if n.params.get("restriction"))
    restricted.params["instruction"] += "x" * 20000
    ctx.client.config = SimpleNamespace(max_input_chars=15000)
    result = execute_plan(plan, {"pages": pages}, ctx)
    assert result.relations["U"].to_dict("records") == case.expected_rows
    assert len(ctx.client.calls) == 12
    assert any("input_limit" in a["routing_json"] for a in ctx.store.data["audits"])


def test_left_join_preserves_duplicate_assignments_and_null_keys(runtime):
    case, pages, ctx, plan = runtime(7)
    assignment = case.extracted["ME"][1][0]
    case.extracted["ME"][1] = [assignment, copy.deepcopy(assignment), {**assignment, "detail_code": None}]
    result = execute_plan(plan, {"pages": pages}, ctx)
    joined = result.relations["J"].to_dict("records")
    assert len(joined) == 3 and joined[0] == joined[1]
    assert joined[2]["detail"] is None
    assert any("uncertain_keys" in a["routing_json"] for a in ctx.store.data["audits"])


def test_invalid_scan_identity_fails_before_any_call(runtime):
    _, pages, ctx, plan = runtime(7)
    pages.loc[1, "page_id"] = pages.loc[0, "page_id"]
    with pytest.raises(ValueError, match="unique key"):
        execute_plan(plan, {"pages": pages}, ctx)
    assert not ctx.client.calls


def test_aggregate_null_images_duplicates_and_empty_input(context):
    ctx = context([response({"result": "ok", "reason": "test"})])
    rows = pd.DataFrame([{"page_id": None}, {"page_id": 30}, {"page_id": 30}], dtype=object)
    ctx.run(SemAggregate("all", ["page_image"]), rows)
    call = ctx.client.calls[0]
    assert payload(call)[0] == {}
    assert payload(call)[1] == payload(call)[2]
    assert len(call["images"]) == 1
