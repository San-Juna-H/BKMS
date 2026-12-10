"""Test the live-check scorer without invoking a model or opening real drawings."""

import importlib
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def checker(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    return importlib.import_module("check_semantic_operators")


def score(checker, expected, rows):
    check = SimpleNamespace(expected=expected)
    store = SimpleNamespace(data={"audits": [], "calls": []})
    return checker.evaluate(check, checker.frame(rows), store)


def test_scorer_rejects_unknown_page_mentioned_only_in_reason(checker):
    expected = {"verdict": "불일치", "citations": [[92, 146, 2], [None, 143, None]]}
    issues = [{"detail_page_id": 92, "section_page_id": 146, "segment_no": 2, "issue": "재료 차이"}]
    result = {"판정": "불일치", "차이·미확인 항목": issues, "reason": "143쪽은 거실 미표시"}
    assert score(checker, expected, [result])
    issues.append(
        {"detail_page_id": None, "section_page_id": 143, "segment_no": None, "issue": "거실 미표시"}
    )
    assert score(checker, expected, [result]) == []


def test_scorer_accepts_explanations_but_requires_exact_segment_coverage(checker):
    expected = {"problem_segments": ["A"]}
    assert score(checker, expected, [{"문제구간": ["A: 적용 조건 미확인"]}]) == []
    for segments in ([], ["AA: 후보 충돌"], ["A", "A"], ["A", "B"]):
        assert score(checker, expected, [{"문제구간": segments}]) == ["conflict coverage"]


def test_scorer_checks_each_layer_thickness_without_substring_matches(checker):
    expected = {
        "materials": ["강화합판마루", "시멘트모르타르", "경량기포콘크리트", "바닥완충재"],
        "alternative": "기포콘크리트첨가제2",
        "material_thickness": [None, 40, 40, 30],
    }
    materials = [
        "강화합판마루",
        "시멘트 모르타르 40",
        "경량기포콘크리트 또는 기포콘크리트첨가제2 40",
        "바닥완충재 30",
    ]
    assert score(checker, expected, [{"materials": materials}]) == []
    for bad_material in ("시멘트 모르타르", "시멘트 모르타르 140", "시멘트 모르타르 40.5"):
        materials[1] = bad_material
        assert score(checker, expected, [{"materials": materials}]) == ["material 2 thickness: expected 40"]
    materials[1] = "시멘트 모르타르 40"
    materials[0] = "강화합판마루 10"
    assert score(checker, expected, [{"materials": materials}]) == ["material 1 thickness: expected None"]
