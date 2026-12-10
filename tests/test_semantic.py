import json

import pandas as pd
import pytest
from conftest import response

from bkms.semantic import STRING, SemAggregate, SemExtract, SemFilter, SemJoin, nullable, obj

LAYER = obj({"layer_no": {"type": "integer", "minimum": 1}, "material": nullable("string")})


@pytest.mark.parametrize("sufficient,missing", [(False, []), (True, ["도면 종류 불명확"])])
def test_only_uncertain_filter_reruns_with_independent_image_input(context, pages, sufficient, missing):
    text = response({"decision": False, "reason": "text-only-uncertain"}, sufficient, missing)
    image = response({"decision": True, "reason": "drawing"})
    ctx = context([text, image])
    out = ctx.run(SemFilter("detail?", ["page_image"]), pages.iloc[:1])
    assert out.page_id.tolist() == [10]
    assert [c["mode"] for c in ctx.client.calls] == ["text", "image"]
    assert ctx.client.calls[0]["logical_id"] == ctx.client.calls[1]["logical_id"]
    assert "text-only-uncertain" not in ctx.client.calls[1]["prompt"]
    assert ctx.client.calls[1]["images"]
    audit = ctx.store.audits(ctx.step_id)[0]
    assert json.loads(audit["routing_json"]) == ["insufficient_evidence"]


@pytest.mark.parametrize("strategy", ["text", "image", "cascade"])
def test_visual_extract_always_starts_with_image(context, pages, strategy):
    ctx = context(
        [response({"records": [{"layer_no": 1, "material": "마루"}], "reason": "drawing"})], strategy
    )
    out = ctx.run(SemExtract("read layers", LAYER, ["page_image"]), pages.iloc[:1])
    assert out.material.tolist() == ["마루"]
    assert [c["mode"] for c in ctx.client.calls] == ["image"]
    assert ctx.source.rendered == [10]
    assert json.loads(ctx.store.audits(ctx.step_id)[0]["routing_json"]) == []


@pytest.mark.parametrize("strategy", ["text", "image", "cascade"])
def test_visual_join_always_starts_with_image(context, pages, strategy):
    ctx = context([response({"decision": True, "reason": "직접 그려진 상세"})], strategy)
    out = ctx.run(
        SemJoin(pages.iloc[:1], "same detail?", {"left": ["detail_code"], "right": ["page_image"]}),
        pd.DataFrame([{"detail_code": "F10"}]),
    )
    assert out.page_id.tolist() == [10]
    assert [c["mode"] for c in ctx.client.calls] == ["image"]
    assert "F-10 거실 마감 상세" not in ctx.client.calls[0]["prompt"]  # no original OCR pre-pass


def test_uncertain_image_filter_does_not_retry_again(context, pages):
    uncertain = response({"decision": False, "reason": "판독 불가"}, False, ["제목 불명확"])
    ctx = context([uncertain, uncertain])
    out = ctx.run(SemFilter("detail?", ["page_image"]), pages.iloc[:1])
    assert out.empty
    assert [c["mode"] for c in ctx.client.calls] == ["text", "image"]
    assert not json.loads(ctx.store.audits(ctx.step_id)[0]["evidence_json"])["sufficient"]


@pytest.mark.parametrize("strategy,mode", [("text", "text"), ("image", "image")])
def test_filter_baselines_remain_explicit(context, pages, strategy, mode):
    ctx = context([response({"decision": False, "reason": "판독 불가"}, False)], strategy)
    ctx.run(SemFilter("detail?", ["page_image"]), pages.iloc[:1])
    assert [c["mode"] for c in ctx.client.calls] == [mode]


def test_filter_preserves_columns_and_text_saves_image_calls(context, pages):
    ctx = context(
        [response({"decision": True, "reason": "detail"}), response({"decision": False, "reason": "section"})]
    )
    out = ctx.run(SemFilter("detail?", ["page_image"]), pages)
    assert list(out.columns) == list(pages.columns)
    assert out.page_id.tolist() == [10]
    assert len(ctx.client.calls) == 2
    assert not ctx.source.rendered
    assert len(ctx.store.audits(ctx.step_id)) == 2


def test_confident_filter_can_use_title_even_without_ocr(context, pages):
    ctx = context([response({"decision": True, "reason": "제목으로 확인"})])
    ctx.source.pages[10]["page_text"] = ""
    ctx.source.pages[10]["ocr_status"] = "pending"
    rows = pages.iloc[:1].assign(title="실내재료마감상세도")
    out = ctx.run(SemFilter("detail?", ["title", "page_image"]), rows)
    assert out.page_id.tolist() == [10]
    assert [c["mode"] for c in ctx.client.calls] == ["text"]
    assert not ctx.source.rendered


def test_empty_extract_still_has_evidence(context, pages):
    ctx = context(
        [response({"records": [], "reason": "참조기호만 표시됨"}, False, ["재료 표기 없음"])], "text"
    )
    out = ctx.run(SemExtract("layers", LAYER, ["page_image"]), pages.iloc[:1])
    assert out.empty and "layer_no" in out.columns
    audit = ctx.store.audits(ctx.step_id)[0]
    assert json.loads(audit["input_json"])["page_id"] == 10
    assert "참조기호" in audit["reason"]


def test_alias_source_resolution_for_section_image(context, pages):
    ctx = context([response({"records": [], "reason": "none"})], "image")
    row = pd.DataFrame([{"section_page_id": 30, "segment_id": 7}])
    ctx.run(SemExtract("layers", LAYER, ["page_image"], page_key="section_page_id"), row)
    assert ctx.source.rendered == [30]
    assert "page-2.png" in str(ctx.client.calls[0]["images"][0])


def test_semjoin_pair_evidence_and_collision_suffixes(context):
    ctx = context(
        [response({"decision": True, "reason": "same"}), response({"decision": False, "reason": "different"})]
    )
    left = pd.DataFrame([{"page_id": 10, "value": "x"}])
    right = pd.DataFrame([{"page_id": 20, "value": "x"}, {"page_id": 30, "value": "y"}])
    result = ctx.run(SemJoin(right, "same?", {"left": ["value"], "right": ["value"]}), left)
    assert result.to_dict("records") == [
        {"page_id_left": 10, "value_left": "x", "page_id_right": 20, "value_right": "x"}
    ]
    assert len(ctx.store.audits(ctx.step_id)) == 2


def test_aggregate_empty_input_calls_once(context):
    ctx = context([response({"result": {"verdict": "unknown"}, "reason": "empty input"}, False)])
    out = ctx.run(
        SemAggregate("compare", ["material"], obj({"verdict": STRING})), pd.DataFrame(columns=["material"])
    )
    assert out.iloc[0].verdict == "unknown"
    assert len(ctx.client.calls) == 1


def test_extract_cannot_overwrite_identity(context, pages):
    ctx = context([])
    with pytest.raises(ValueError, match="overwrite"):
        ctx.run(SemExtract("page", obj({"page_id": STRING}), ["page_text"]), pages)
    assert not ctx.client.calls
