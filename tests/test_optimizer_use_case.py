"""Use the current document, not a second hand-written semantic query."""

import copy
import json
from pathlib import Path

import pytest

from bkms.optimizer import Plan, candidates
from bkms.optimizer.use_case import build_plan, load_workload, main, read_case, read_declarations, verify

ROOT = Path(__file__).resolve().parents[1]
DOCUMENT = ROOT / "docs" / "Use Case.md"


@pytest.fixture
def case(optimizer_case):
    return optimizer_case


def test_current_query_all_variants_preserve_supplied_rows(case):
    original = copy.deepcopy(case.plan.to_dict())
    result = verify(case)
    assert result["relational_replay_performed"] is True
    assert result["model_calls"] == 0
    assert result["final_model_answer_verified"] is False
    assert len(result["candidates"]) == 8
    for item in result["candidates"]:
        assert item["filter_pages"] == {"M": [1], "D": [2], "S": [3]}
        assert item["join_rows"] == 1
        assert len(item["aggregate_input"]) == 2
        pair, section = item["aggregate_input"]
        assert pair["assignment"]["detail_code"] == pair["detail"]["detail_code"] == "F-10"
        assert pair["assignment"]["page_id"] == 1
        assert pair["detail"]["page_id"] == 2
        assert pair["detail"]["materials"] == ["재료 A", "재료 B"]
        assert pair["page_id"] is None
        assert section == {"assignment": None, "page_id": 3, "detail": None}
        flags = item["rules"]
        assert item["filter_row_evaluations"] == (3 if flags["filter_fusion"] else 9)
        assert len(item["detail_codes"]) == (1 if flags["extract_restriction"] else 2)
        if flags["extract_restriction"]:
            assert list(item["allowed_keys"][0].values()) == [["F10"]]
        expected_rules = {key for key, enabled in flags.items() if enabled}
        assert {change["rule"] for change in item["applied"]} == expected_rules
    assert case.plan.to_dict() == original


def test_diagram_shows_read_fields_while_rows_keep_later_inputs(case):
    assert case.plan.input_fields("R") == ("page_id", "page_no", "title")
    for node_id in ("M", "D", "S"):
        assert case.plan.input_fields(node_id) == ("title", "page_image(page_id)")
    for node_id in ("ME", "DE"):
        assert case.plan.input_fields(node_id) == ("page_image(page_id)",)
    assert case.plan.input_fields("J", 0) == ("assignment.detail_code",)
    assert case.plan.input_fields("J", 1) == ("detail.detail_code",)
    assert case.plan.input_fields("I") == ("page_id",)
    assert case.plan.input_fields("G") == ("assignment", "detail", "page_image(page_id)")
    for candidate in candidates(case.plan):
        trace = case.run(candidate.rewrite.plan)
        for node_id, page_id in [("ME", 1), ("DE", 2)]:
            original = next(row for row in case.pages if row["page_id"] == page_id)
            assert trace.rows[node_id][0]["title"] == original["title"]
            assert trace.rows[node_id][0]["page_no"] == original["page_no"]
        joined = trace.rows["J"][0]
        assert joined["assignment"]["scope_label"] == "공통"
        assert joined["detail"]["materials"] == ["재료 A", "재료 B"]
        assert joined["page_id"] is None


def test_variant_ids_keep_existing_plan_meanings(case):
    # Candidate IDs remain stable even when the report executes only V0 and AUTO.
    expected = {
        "V0": set(),
        "V1": {"C"},
        "V2": {"F"},
        "V3": {"K"},
        "V4": {"C", "F"},
        "V5": {"C", "K"},
        "V6": {"F", "K"},
        "V7": {"C", "F", "K"},
    }
    for candidate in candidates(case.plan):
        rules = candidate.rules
        actual = {
            code
            for code, flag in [
                ("C", rules.cascade),
                ("F", rules.filter_fusion),
                ("K", rules.extract_restriction),
            ]
            if flag
        }
        assert actual == expected[candidate.id]


@pytest.mark.parametrize(
    "scenario",
    [
        "unmatched",
        "null_key",
        "duplicates",
        "empty_assignments",
        "no_section",
        "conflict",
        "irrelevant",
        "overlap",
    ],
)
def test_query_edge_cases_preserve_rows_and_missing_evidence(case, scenario):
    assignment = case.extracted["ME"][1][0]
    detail = next(row for row in case.extracted["DE"][2] if row["detail_code"] == "F-10")
    if scenario == "unmatched":
        assignment["detail_code"] = "F-404"
    elif scenario == "null_key":
        assignment.update(detail_code=None, missing=["상세기호 판독 불가"])
    elif scenario == "duplicates":
        case.extracted["ME"][1].append(copy.deepcopy(assignment))
        case.extracted["DE"][2].append(copy.deepcopy(detail))
    elif scenario == "empty_assignments":
        case.extracted["ME"][1] = []
    elif scenario == "no_section":
        case.filter_ids["S"] = []
    elif scenario == "conflict":
        case.extracted["DE"][2].append({**detail, "materials": ["다른 재료"]})
    elif scenario == "irrelevant":
        case.pages.append({**case.pages[0], "page_id": 999, "page_no": 999, "title": "무관한 페이지"})
    elif scenario == "overlap":
        case.filter_ids["M"].append(2)
    expected = case.run(case.plan).aggregate_inputs["G"]
    for candidate in candidates(case.plan):
        trace = case.run(candidate.rewrite.plan)
        assert trace.aggregate_inputs["G"] == expected, candidate.id
        if scenario in {"null_key", "empty_assignments"} and candidate.rules.extract_restriction:
            node = next(n for n in candidate.rewrite.plan.nodes.values() if n.params.get("restriction"))
            assert len(trace.semantic_inputs[node.id]) == (1 if scenario == "null_key" else 0)
    if scenario in {"unmatched", "null_key"}:
        assert expected[0]["detail"] is None and len(expected) == 2
        assert expected[0]["assignment"]["missing"] == assignment["missing"]
    elif scenario == "duplicates":
        assert len(expected) == 5  # 2 assignments × 2 matching details + section.
    elif scenario == "conflict":
        assert len(expected) == 3  # Both conflicting candidates reach the final comparison.
    elif scenario == "empty_assignments":
        assert expected == [{"assignment": None, "page_id": 3, "detail": None}]
    elif scenario == "no_section":
        assert len(expected) == 1 and expected[0]["page_id"] is None


def test_doc_changes_are_read_or_rejected_not_silently_ignored():
    text = DOCUMENT.read_text()
    original = build_plan(text).nodes["S"].params["instruction"]
    altered = text.replace(original, "수정된 주단면도 조건.")
    assert build_plan(altered).nodes["S"].params["instruction"] == "수정된 주단면도 조건."
    with pytest.raises(ValueError, match="edges changed"):
        build_plan(text.replace('B -->|"detail.detail_code"| J', 'B -->|"detail.detail_code"| G'))
    with pytest.raises(ValueError, match="columns differ"):
        build_plan(text.replace('B -->|"detail.detail_code"| J', 'B -->|"wrong_column"| J'))
    with pytest.raises(ValueError):
        read_declarations(
            text.replace('inputs=["title", "page_image"]', 'inputs=__import__("os").getcwd()', 1)
        )


def test_corrupted_plan_does_not_pass_fixture_check(case):
    # Same output columns but wrong Join condition must be detected by independent GT.
    from bkms.optimizer import col

    case.plan.nodes["J"].params["keys"] = [(col("assignment.scope_label"), col("detail.detail_code"))]
    with pytest.raises(ValueError, match="Original query"):
        verify(case)


def test_supplied_aggregate_input_is_checked(case):
    case.expected_rows[0]["detail"]["detail_code"] = "F-20"
    with pytest.raises(ValueError, match="Original query"):
        verify(case)


def test_material_order_and_duplicate_source_keys_are_checked(case):
    case.extracted["DE"][2][0]["materials"].reverse()
    with pytest.raises(ValueError, match="Original query"):
        verify(case)
    case.pages.append(copy.deepcopy(case.pages[0]))
    with pytest.raises(ValueError, match="unique key"):
        case.run(case.plan)


def test_document_gt_covers_full_pdf_without_partial_replay():
    case = read_case(DOCUMENT)
    assert case.page_count == 669
    assert case.pages == []
    assert case.documented_answer["판정"] == "불일치"
    issues = case.documented_answer["차이·미확인 항목"]
    assert [(i["detail_page_id"], i["section_page_id"], i["segment_no"]) for i in issues] == [
        (92, 146, 2),
        (92, 148, 2),
        (None, 143, None),
        (None, 145, None),
        (None, 147, None),
        (None, 149, None),
    ]
    report = verify(case)
    assert report["input_page_count"] == 669
    assert report["relational_replay_performed"] is False
    assert len(report["candidates"]) == 8
    with pytest.raises(ValueError, match="full-document workload"):
        case.run(case.plan)


def test_final_gt_is_read_from_current_spec(tmp_path):
    path = tmp_path / "Use Case.md"
    path.write_text(DOCUMENT.read_text().replace("PE 필름이 추가되고", "추가 구성층이 있고"))
    assert "추가 구성층이 있고" in read_case(path).documented_answer["차이·미확인 항목"][0]["issue"]
    path.write_text(DOCUMENT.read_text().replace("| 92 | 146 | 2 |", "| 92 | 670 | 2 |"))
    case = read_case(path)  # page_id is not bounded by the PDF page count.
    from bkms.optimizer.use_case import validate_gt_sources

    with pytest.raises(ValueError, match="source page_id"):
        validate_gt_sources(case, set(range(1, 670)))
    validate_gt_sources(case, set(range(1, 671)))


def test_workload_requires_complete_current_document(tmp_path):
    case = read_case(DOCUMENT)
    payload = {
        "source_sha256": case.source_hash,
        "pages": [
            {**dict.fromkeys(case.plan.schemas()["P"]), "page_id": i, "page_no": i}
            for i in range(1, case.page_count + 1)
        ],
        "filter_ids": {"M": [], "D": [], "S": []},
        "extracted": {"ME": {}, "DE": {}},
        "expected_rows": [],
    }
    path = tmp_path / "workload.json"
    path.write_text(json.dumps(payload))
    loaded = load_workload(case, path)
    assert len(loaded.pages) == 669
    assert loaded.documented_answer == case.documented_answer
    assert verify(loaded)["relational_replay_performed"] is True
    for field, invalid, message in [
        ("pages", payload["pages"][:-1], "every PDF page"),
        ("source_sha256", "stale", "current Use Case"),
        ("filter_ids", {"M": [670], "D": [], "S": []}, "filter page IDs"),
        ("extracted", {"ME": {"91": []}, "DE": {}}, "every selected page"),
    ]:
        path.write_text(json.dumps({**payload, field: invalid}))
        with pytest.raises(ValueError, match=message):
            load_workload(case, path)


def test_use_case_command_never_runs_models_or_sources(monkeypatch, tmp_path, capsys):
    import sqlite3
    import subprocess

    from bkms.codex import CodexClient
    from bkms.semantic import SemAggregate, SemExtract, SemFilter
    from bkms.source import PageSource

    def forbidden(*args, **kwargs):
        raise AssertionError("Offline verification must not access models, PDF, DB, or subprocesses")

    for cls in (CodexClient, PageSource):
        monkeypatch.setattr(cls, "__init__", forbidden)
    for cls in (SemFilter, SemExtract, SemAggregate):
        monkeypatch.setattr(cls, "run", forbidden)
    monkeypatch.setattr(sqlite3, "connect", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    main(["--document", str(DOCUMENT), "--out", str(tmp_path)])
    assert json.loads(capsys.readouterr().out)["candidates_passed"] == 8
    result = json.loads((tmp_path / "verification.json").read_text())
    assert result["model_calls"] == 0
    assert result["input_page_count"] == 669
    assert result["documented_answer"]["판정"] == "불일치"
    assert result["relational_replay_performed"] is False
    for candidate in json.loads((tmp_path / "candidates.json").read_text())["candidates"]:
        Plan.from_dict(candidate["plan"]).validate()
