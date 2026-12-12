"""Compare completed logical stages with the six Use Case tables, without model calls."""

from __future__ import annotations

import hashlib
import json
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

from .optimizer.use_case import read_case, summarize_answers
from .store import dumps, step_rows


def _key(stage, row):
    # Only generated fields count. Preserve material order and repeated records.
    if stage == "G":
        values = (row["판정"], sorted(row["차이·미확인 항목"], key=dumps), row["reason"])
    else:
        field = "scope_label" if stage == "ME" else "materials"
        values = (row["detail_code"], row[field], sorted(row["missing"]))
    return "".join(unicodedata.normalize("NFKC", dumps(values)).split())


def _group(stage, rows):
    grouped = defaultdict(Counter)
    for row in rows:
        grouped[row["page_id"]][_key(stage, row)] += 1
    return grouped


def _accuracy(pages, wrong):
    correct = len(pages) - len(wrong)
    return {
        "correct_pages": correct,
        "total_pages": len(pages),
        "accuracy_pct": round(100 * correct / len(pages), 2),
        "mismatch_page_ids": sorted(wrong),
    }


def _precision_recall(hits, predicted, expected, target):
    return {
        "true_positives": hits,
        "false_positives": predicted - hits,
        "false_negatives": expected - hits,
        "precision_total": predicted,
        "precision_pct": round(100 * hits / predicted, 2) if predicted else None,
        "recall_target": target,
        "recall_hits": hits,
        "recall_total": expected,
        "recall_pct": round(100 * hits / expected, 2) if expected else None,
    }


def _mismatch_metrics(expected, rows, selected):
    # Finding a discrepancy and explaining it correctly are separate measures.
    positives = {r["page_id"] for r in expected if r["판정"] == "불일치"}
    verdicts = defaultdict(list)
    for row in rows:
        verdicts[row["page_id"]].append(row["판정"])
    hits = sum(verdicts[p] == ["불일치"] for p in positives & selected)
    predicted = sum(r["판정"] == "불일치" for r in rows)
    return _precision_recall(hits, predicted, len(positives), "불일치")


def _fused_filter(store, pages, stage, extract):
    # An empty extraction alone says nothing about the filter decision.
    steps = [s for s in store.records("steps") if s["name"] == extract]
    if len(steps) != 1 or steps[0]["status"] != "completed":
        raise ValueError(f"Expected one completed extraction for {stage}/{extract}")
    decisions = {}
    for audit in store.audits(steps[0]["step_id"]):
        page = json.loads(audit["input_json"])["page_id"]
        answer = json.loads(audit["answer_json"])
        decision = answer.get("decision")
        if page in decisions or type(decision) is not bool or (not decision and answer["records"]):
            raise ValueError(f"Invalid fused {stage}/{extract} decision")
        decisions[page] = decision
    if decisions.keys() != pages:
        raise ValueError(f"Expected one fused {stage}/{extract} decision per page")
    return {page for page, passed in decisions.items() if passed}


def score_stages(store, document):
    """Compute exact matches first. Review alternate wording against the drawings."""
    run = store.data["run"]
    if run["status"] != "completed":
        return {"status": "incomplete"}
    config = json.loads(run["config_json"])
    path = Path(document)
    if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != config.get("document_sha256"):
        return {"status": "document_mismatch"}
    case = read_case(path)
    pages = {r["page_id"] for r in store.records("inputs")}
    if not (len(pages) == len(store.records("inputs")) == config.get("total_pages_in_db") == case.page_count):
        return {"status": "incomplete_input"}
    gt = case.stage_tables
    if not gt:
        return {"status": "missing_stage_tables"}
    # Follow the executed rewrite, including runs in which only some pairs were fused.
    fused = {
        spec["origin"]: node["id"]
        for node in config.get("plan", {}).get("nodes", [])
        if (spec := node["params"].get("filter_extract"))
    }
    if "plan" not in config:
        # Older traces only record the steps. A fused filter has no separate step.
        names = {s["name"] for s in store.records("steps")}
        fused = {
            n.inputs[0]: n.id
            for n in case.plan.nodes.values()
            if n.op == "SemExtract"
            and n.inputs[0] not in names
            and case.plan.nodes[n.inputs[0]].op == "SemFilter"
            and case.plan.consumers(n.inputs[0]) == {n.id}
        }
    expected, selected = {}, {}
    scores = {"status": "before_review"}
    for stage in ("M", "D", "S"):
        truth = expected[stage] = {r["page_id"] for r in gt[stage]}
        if stage in fused:
            actual = _fused_filter(store, pages, stage, fused[stage])
        else:
            rows = step_rows(store, stage)
            actual = {r["page_id"] for r in rows}
            if len(rows) != len(actual):
                raise ValueError(f"Repeated page in filter {stage}")
        if not (truth | actual) <= pages:
            raise ValueError(f"Unknown page in filter {stage}")
        selected[stage] = actual
        hits = len(truth & actual)
        scores[stage] = {
            **_accuracy(pages, truth ^ actual),
            **_precision_recall(hits, len(actual), len(truth), "positive_pages"),
        }

    for stage, parent in (("ME", "M"), ("DE", "D"), ("G", "S")):
        target = expected[parent]
        truth = _group(stage, gt[stage])
        rows = step_rows(store, stage)
        actual = _group(stage, rows)
        skipped = target - selected[parent]
        wrong = skipped | {p for p in target if truth[p] != actual[p]}
        matched = sum((truth[p] & actual[p]).total() for p in target - skipped)
        metrics = (
            _mismatch_metrics(gt[stage], rows, selected[parent])
            if stage == "G"
            else _precision_recall(matched, len(rows), len(gt[stage]), "records")
        )
        scores[stage] = {
            **_accuracy(target, wrong),
            **metrics,
            "skipped_page_ids": sorted(skipped),
            "extra_page_ids": sorted(actual.keys() - target),
            "matched_rows": matched,
            "missing_rows": len(gt[stage]) - matched,
            "extra_rows": len(rows) - matched,
        }
    return scores


def result_answer(store):
    return summarize_answers(step_rows(store, "G"))


def canonical_answer(answer):
    if not isinstance(answer, dict) or set(answer) != {"판정", "차이·미확인 항목"}:
        return None
    items = answer["차이·미확인 항목"]
    fields = {"detail_page_id", "section_page_id", "segment_no", "issue"}
    if (
        not isinstance(answer["판정"], str)
        or answer["판정"] not in {"일치", "불일치", "확인 불가"}
        or not isinstance(items, list)
        or any(
            not isinstance(item, dict) or set(item) != fields or not isinstance(item["issue"], str)
            for item in items
        )
    ):
        return None
    normalized = [
        {**item, "issue": " ".join(unicodedata.normalize("NFKC", item["issue"]).split())} for item in items
    ]
    return {"판정": answer["판정"], "차이·미확인 항목": sorted(normalized, key=dumps)}


def assess_answer(answer, ground_truth):
    """Check definite errors locally; differing prose requires a semantic human review."""
    expected = canonical_answer(ground_truth)
    if expected is None:
        return "미평가", "전체 GT 없음"
    if answer is None:
        return "미완료", "최종 답변 없음"
    actual = canonical_answer(answer)
    if actual is None or actual["판정"] != expected["판정"]:
        return "오답", "결과 형식 또는 전체 판정 불일치"

    def citations(result):
        return {
            dumps([item[k] for k in ("detail_page_id", "section_page_id", "segment_no")])
            for item in result["차이·미확인 항목"]
        }

    if citations(actual) != citations(expected):
        return "오답", "차이·미확인 항목의 출처·구간 누락 또는 추가"
    if actual == expected:
        return "정답", "판정·항목·출처·설명 전체 일치"
    return "검수 대기", "항목 설명 또는 묶음 방식이 달라 전체 GT와 의미 대조 필요"


def page_assessments(store, ground_truth):
    """Check every expected page, including matching pages with no issue citations."""
    rows = step_rows(store, "G")
    expected = {int(k): v for k, v in ground_truth.items()}
    actual = {}
    for row in rows:
        actual.setdefault(row.get("page_id"), []).append(row)
    results = {}
    for page_id in sorted(set(expected) | set(actual)):
        matches = actual.get(page_id, [])
        if page_id not in expected:
            verdict, reason = "오답", "GT 범위 밖 페이지"
        elif not matches:
            verdict, reason = "오답", "GT 페이지 누락"
        elif len(matches) != 1:
            verdict, reason = "오답", "페이지 결과 중복"
        else:
            verdict, reason = assess_answer(
                {k: matches[0].get(k) for k in ("판정", "차이·미확인 항목")}, expected[page_id]
            )
        results[page_id] = {"review": verdict, "reason": reason}
    return results
