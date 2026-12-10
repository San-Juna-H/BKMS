"""Deterministic token accounting; semantic results use synthetic unit-test inputs."""

import copy
import json
from pathlib import Path

import pytest

from bkms.optimizer import candidates
from bkms.optimizer.token_cost import (
    PROFILES,
    Assumptions,
    ImageProfile,
    PromptBook,
    choose,
    count_call,
    dumps,
    reason_slots,
    summarize,
    weight,
)
from bkms.optimizer.token_plan import compare, main, payload_for, planned_calls, subset_classifier

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def encoding():
    return pytest.importorskip("tiktoken").get_encoding("o200k_base")


@pytest.fixture
def data(optimizer_case):
    case = optimizer_case
    book = PromptBook(ROOT / "docs/Semantic Operators.md")
    pages = {
        row["page_id"]: {**row, "page_text": "읽을 수 있는 OCR 본문", "ocr_status": "ok"}
        for row in case.pages
    }
    images = {key: {"width": 4963, "height": 3509, "page_no": key} for key in pages}
    return case, book, pages, images


@pytest.mark.parametrize(
    "width,height,tokens", [(1024, 1024, 1229), (2048, 2048, 3000), (4096, 512, 2458), (4963, 3509, 2974)]
)
def test_patch_budget_matches_documented_examples(width, height, tokens):
    value = PROFILES[1].count(width, height)
    assert value["tokens"] == tokens
    assert value["patches"] <= 2500
    assert PROFILES[1].count(height, width)["tokens"] == tokens


def test_original_profile_and_limits():
    assert PROFILES[0].count(4963, 3509) == {"width": 4963, "height": 3509, "patches": 17160, "tokens": 20592}
    with pytest.raises(ValueError, match="30,000"):
        PROFILES[0].count(6000, 6000)
    assert ImageProfile("tiny", 1).count(1, 65000)["patches"] == 1
    with pytest.raises(ValueError, match="dimensions"):
        PROFILES[0].count(0, 100)
    with pytest.raises(ValueError, match="allowances"):
        Assumptions(reason_tokens=-1)


def test_prompt_uses_current_docs_schema_and_selected_fields(data, tmp_path):
    case, book, pages, _ = data
    row = {**case.pages[0], "unused_large_field": "x" * 100_000}
    payload, image_ids = payload_for(case.plan.nodes["M"], [row], pages, "image")
    assert set(payload) == {"title", "page_image"}
    assert image_ids == [1]
    prompt = book.render(case.plan.nodes["M"], payload)
    assert "# Common Instruction" in prompt and "# Answer Schema" in prompt and "# Input" in prompt
    assert "unused_large_field" not in prompt and "모드:" not in prompt
    assert book.common in prompt and case.plan.nodes["M"].params["instruction"] in prompt
    text_payload, images = payload_for(case.plan.nodes["M"], [row], pages, "text")
    assert images == []
    assert text_payload["page_text"]["text"] == pages[1]["page_text"]
    amended = tmp_path / "operators.md"
    amended.write_text(book.text.replace("너는 설계도서", "수정된 공통 지시. 너는 설계도서"))
    assert "수정된 공통 지시." in PromptBook(amended).render(case.plan.nodes["M"], payload)


def test_aggregate_has_one_section_image_and_identical_prompt_in_every_plan(data):
    case, book, pages, _ = data
    prompts = []
    for candidate in candidates(case.plan):
        call = next(c for c in planned_calls(candidate, case, book, pages) if c["phase"] == "aggregate")
        assert call["image_ids"] == [3]
        assert "page_image" not in call["input_json"][0]
        assert call["input_json"][1]["page_image"]["attachment"] == 1
        assert call["sample_output"]["answer"]["result"] == case.documented_answer
        prompts.append(call["prompt"])
    assert len(set(prompts)) == 1


def test_fusion_charges_shared_input_once_and_subsets_only_on_uncertainty(data):
    case, book, pages, _ = data
    variants = candidates(case.plan)
    baseline = planned_calls(variants[0], case, book, pages)
    fused = planned_calls(variants[2], case, book, pages)
    assert len(baseline) == 12 and len(fused) == 6
    assert all(len(c["image_ids"]) == 1 for c in baseline + fused)
    cascade = planned_calls(variants[4], case, book, pages)
    rechecks = [c for c in cascade if c["phase"] == "cascade_image"]
    assert len(rechecks) == 3 * 7
    assert sum(weight(c, 0, 0) for c in rechecks) == 0
    assert sum(weight(c, 1, 0) for c in rechecks) == 3
    assert sum(weight(c, 0.25, 0) for c in rechecks) == pytest.approx(3 * (1 - 0.75**3))
    assert sum(
        weight(c, 0.25, 0) * len(c["sample_output"]["answer"]["records"]) for c in rechecks
    ) == pytest.approx(3 * 3 * 0.25)
    classifier = next(n for n in variants[4].rewrite.plan.nodes.values() if "classification" in n.params)
    old = copy.deepcopy(classifier.params)
    subset = subset_classifier(classifier, (2,))
    assert subset.params["answer_schema"]["properties"]["records"]["minItems"] == 1
    assert subset.params["classification"]["conditions"][0]["predicate_id"] == "p3"
    assert classifier.params == old


def test_restriction_counts_original_retry_and_keeps_image_cost(data, encoding):
    case, book, pages, images = data
    variants = candidates(case.plan)
    original = next(c for c in planned_calls(variants[0], case, book, pages) if c["node"] == "DE")
    calls = planned_calls(variants[3], case, book, pages)
    retry = next(c for c in calls if c["phase"] == "restriction_retry")
    limited = next(c for c in calls if c["node"] == retry["node"] and c["phase"] == "initial")
    assert len(limited["sample_output"]["answer"]["records"]) == 1
    assert len(retry["sample_output"]["answer"]["records"]) == 2
    assert retry["prompt"] == original["prompt"]
    assert retry["sample_output"] == original["sample_output"]
    assert limited["image_ids"] == original["image_ids"] == [2]
    counts = [count_call(c, encoding, images, PROFILES[0], Assumptions()) for c in calls]
    no_retry, retried = summarize(calls, counts, 0.25, 0), summarize(calls, counts, 0.25, 1)
    assert (
        retried["total"] - no_retry["total"]
        == count_call(retry, encoding, images, PROFILES[0], Assumptions())["total"]
    )


def test_exact_text_plus_explicit_output_overhead_budgets(data, encoding):
    case, book, pages, images = data
    call = planned_calls(candidates(case.plan)[2], case, book, pages)[0]
    base = count_call(call, encoding, images, PROFILES[0], Assumptions(0, 0, 0))
    assert base["input_text"] == len(encoding.encode(call["prompt"], disallowed_special=()))
    assert base["output_visible"] == len(encoding.encode(dumps(call["sample_output"]), disallowed_special=()))
    assert reason_slots(call["sample_output"]) == 4
    budget = count_call(call, encoding, images, PROFILES[0], Assumptions(32, 100, 50))
    assert budget["total"] - base["total"] == 4 * 32 + 100 + 50
    with pytest.raises(ValueError, match="Rates"):
        weight(call, 1.1, 0)
    with pytest.raises(ValueError, match="Rates"):
        weight(call, float("nan"), 0)
    assert choose([{"id": "V7", "total": 10}, {"id": "V2", "total": 10}]) == "V2"


def test_comparison_totals_and_sensitivity(data, encoding):
    case, book, pages, images = data
    profiles, calls = compare(case, book, pages, images, encoding, Assumptions())
    assert len(profiles) == 2 and len(calls) == 8
    for profile in profiles:
        assert len(profile["sensitivity"]) == 15
        assert profile["auto"] == choose(profile["candidates"])
        for row in profile["candidates"]:
            assert row["total"] == pytest.approx(
                sum(
                    row[k]
                    for k in (
                        "input_text",
                        "input_image",
                        "input_overhead",
                        "output_visible",
                        "output_reasoning",
                    )
                )
            )
        v0, _, v2, v3 = profile["candidates"][:4]
        assert v0["image_calls"] == 12 and v2["image_calls"] == 6
        assert v3["input_image"] == v0["input_image"]
        assert v3["output_visible"] < v0["output_visible"]


def test_cli_does_not_call_model_or_token_api(data, encoding, monkeypatch, tmp_path, capsys):
    import requests

    from bkms.codex import CodexClient
    from bkms.optimizer import token_plan
    from bkms.semantic import SemAggregate, SemExtract, SemFilter

    case, _, pages, images = data

    def forbidden(*args, **kwargs):
        raise AssertionError("Token plans must not call models or a token-count API")

    monkeypatch.setattr(CodexClient, "__init__", forbidden)
    monkeypatch.setattr(requests.sessions.Session, "request", forbidden)
    for cls in (SemAggregate, SemExtract, SemFilter):
        monkeypatch.setattr(cls, "run", forbidden)
    monkeypatch.setattr(token_plan, "load_evidence", lambda *args: (pages, images, {}))
    monkeypatch.setattr(token_plan, "load_workload", lambda *args: case)
    workload = tmp_path / "workload.json"
    workload.write_text("{}")
    main(
        [
            "--document",
            str(ROOT / "docs/Use Case.md"),
            "--workload",
            str(workload),
            "--operators",
            str(ROOT / "docs/Semantic Operators.md"),
            "--out",
            str(tmp_path),
        ]
    )
    assert json.loads(capsys.readouterr().out)["model_calls"] == 0
    result = json.loads((tmp_path / "comparison.json").read_text())
    assert result["token_api_calls"] == 0 and result["model_profile_verified"] is False
    assert len(json.loads((tmp_path / "calls.json").read_text())) == 8


def test_cli_requires_workload_instead_of_using_partial_gt(capsys):
    with pytest.raises(SystemExit) as exc:
        main([])
    assert exc.value.code == 2
    assert "--workload" in capsys.readouterr().err
