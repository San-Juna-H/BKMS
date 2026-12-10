"""Compare the documented Use Case plans without invoking a model or token API."""

from __future__ import annotations

import argparse
import copy
import hashlib
import itertools
import json
import sqlite3
from dataclasses import asdict
from importlib.metadata import version
from pathlib import Path

import pymupdf
from jsonschema import Draft202012Validator

from . import candidates
from .rules import subset_classifier
from .token_cost import (
    COUNTING_SOURCE,
    PROFILES,
    VISION_SOURCE,
    Assumptions,
    PromptBook,
    choose,
    count_call,
    summarize,
    weight,
)
from .use_case import load_workload, read_case, verify


def file_hash(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def load_evidence(case, database, pdf, dpi):
    """Read OCR and pixel dimensions only. Do not render, upload, or infer images."""
    if not 72 <= dpi <= 600:
        raise ValueError("DPI must be between 72 and 600")
    pages, images = {}, {}
    pdf_hash = file_hash(pdf)
    with sqlite3.connect(Path(database).resolve().as_uri() + "?mode=ro", uri=True) as conn:
        conn.row_factory = sqlite3.Row
        for row in case.pages:
            record = conn.execute("SELECT * FROM pages WHERE page_id=?", (row["page_id"],)).fetchone()
            if record is None:
                raise ValueError(f"Missing source page {row['page_id']}")
            record = dict(record)
            if any(record[key] != row[key] for key in case.plan.schemas()["P"]):
                raise ValueError("Source page/OCR differs from supplied workload")
            metadata = json.loads(record["ocr_metadata"] or "{}")
            expected = metadata.get("source_sha256") or metadata.get("fingerprint", {}).get("source_sha256")
            if expected and expected != pdf_hash:
                raise ValueError("OCR and PDF fingerprints differ")
            pages[row["page_id"]] = record
    with pymupdf.open(pdf) as document:
        if len(document) != case.page_count:
            raise ValueError("PDF page count differs from the full-document scope")
        for key, page in pages.items():
            bounds = (document[page["page_no"] - 1].rect * pymupdf.Matrix(dpi / 72, dpi / 72)).irect
            images[key] = {"page_no": page["page_no"], "width": bounds.width, "height": bounds.height}
    return pages, images, {"pdf_sha256": pdf_hash, "database_sha256": file_hash(database)}


def payload_for(node, rows, pages, mode):
    images, payload = [], []
    for row in rows:
        selected = {}
        for name in node.params["fields"]:
            media = node.params.get("media", {}).get(name)
            if media is None:
                selected[name] = row[name]
                continue
            key = row[media["key"]]
            if key is None:  # Aggregate's structured row has no image attachment.
                continue
            page = pages[key]
            identity = {"page_id": key, "page_no": page["page_no"]}
            if mode == "text":
                selected["page_text"] = {
                    **identity,
                    "text": page["page_text"] or "",
                    "ocr_status": page["ocr_status"],
                }
            else:
                if key not in images:
                    images.append(key)
                selected[name] = {**identity, "attachment": images.index(key) + 1}
        payload.append(selected)
    return (payload if node.op == "SemAggregate" else payload[0]), images


def sample_answer(node, row, case, trace, *, full_extraction=False):
    sufficient = {"sufficient": True, "missing": []}
    labels = {case.plan.nodes[key].params["instruction"]: set(ids) for key, ids in case.filter_ids.items()}
    if node.op == "SemFilter":
        answer = {"decision": row["page_id"] in labels[node.params["instruction"]], "reason": ""}
    elif node.op == "SemAggregate":
        answer = {"result": case.documented_answer, "reason": ""}
    elif classifier := node.params.get("classification"):
        fields = classifier["fields"]
        answer = {
            "records": [
                {
                    fields["predicate_id"]: condition["predicate_id"],
                    fields["decision"]: row["page_id"] in labels[condition["instruction"]],
                    fields["reason"]: "",
                    fields["evidence"]: sufficient.copy(),
                }
                for condition in classifier["conditions"]
            ],
            "reason": "",
        }
    else:
        if full_extraction:
            records = case.extracted[node.params["restriction"]["origin"]][row["page_id"]]
        else:
            fields = node.params["record_schema"]["properties"]
            records = [
                {key: item[key] for key in fields}
                for item in trace.rows[node.id]
                if item["page_id"] == row["page_id"]
            ]
        answer = {"records": records, "reason": ""}
    return {"answer": answer, "evidence": sufficient}


def planned_calls(candidate, case, book, pages, max_input_chars=None):
    """Instantiate prompts from supplied operator outputs, with retry probabilities.

    Fused Cascade assumes independent uncertainty per condition and rechecks only
    the uncertain subset in one image call. This is a costing assumption, not an
    empirical measurement of the model's routing behavior; the executor uses this routing.
    """
    plan = candidate.rewrite.plan
    trace, calls = case.run(plan), []

    def add(node, rows, mode, phase, routing, *, full_extraction=False):
        payload, images = payload_for(node, rows, pages, mode)
        sample = sample_answer(node, rows[0] if rows else None, case, trace, full_extraction=full_extraction)
        Draft202012Validator(book.answer_schema(node)).validate(sample["answer"])
        calls.append(
            {
                "node": node.id,
                "operator": node.op,
                "phase": phase,
                "mode": mode,
                "weight": routing,
                "image_ids": images,
                "input_json": payload,
                "prompt": book.render(node, payload),
                "sample_output": sample,
                "output_basis": "Supplied workload and final GT with empty reason placeholders",
            }
        )

    for node_id in plan.order():
        node = plan.nodes[node_id]
        if node.op == "SemAggregate":
            add(node, trace.aggregate_inputs[node_id], "image", "aggregate", {"kind": "always"})
            continue
        if node.op not in {"SemFilter", "SemExtract"}:
            continue
        for row in trace.semantic_inputs[node_id]:
            cascade = node.params.get("strategy") == "cascade"
            restriction = node.params.get("restriction")
            retry = None
            if restriction:
                retry = copy.deepcopy(node)
                retry.params.update(
                    instruction=restriction["fallback"]["instruction"],
                    fields=restriction["fallback"]["fields"],
                )
                payload, _ = payload_for(node, [row], pages, "image")
                over_limit = max_input_chars is not None and len(book.render(node, payload)) > max_input_chars
                if trace.uncertain[restriction["key_relation"]] or over_limit:
                    add(
                        retry,
                        [row],
                        "image",
                        "restriction_fallback",
                        {"kind": "always"},
                        full_extraction=True,
                    )
                    continue
            add(node, [row], "text" if cascade else "image", "initial", {"kind": "always"})
            if cascade:
                count = (
                    len(node.params["classification"]["conditions"]) if "classification" in node.params else 1
                )
                for size in range(1, count + 1):
                    for indices in itertools.combinations(range(count), size):
                        retry = subset_classifier(node, indices) if "classification" in node.params else node
                        add(
                            retry,
                            [row],
                            "image",
                            "cascade_image",
                            {"kind": "uncertain_subset", "size": size, "conditions": count},
                        )
            if restriction:
                known_missing = any(
                    r.get("missing") for r in sample_answer(node, row, case, trace)["answer"]["records"]
                )
                add(
                    retry,
                    [row],
                    "image",
                    "restriction_retry",
                    {"kind": "always" if known_missing else "restriction_retry"},
                    full_extraction=True,
                )
    return calls


def compare(
    case,
    book,
    pages,
    images,
    encoding,
    assumptions,
    uncertainty=0.25,
    restriction_retry=0.0,
    max_input_chars=None,
):
    if max_input_chars is not None and max_input_chars < 1:
        raise ValueError("max_input_chars must be positive")
    calls = {
        candidate.id: planned_calls(candidate, case, book, pages, max_input_chars)
        for candidate in candidates(case.plan)
    }
    results = []
    for profile in PROFILES:
        counts = {
            key: [count_call(call, encoding, images, profile, assumptions) for call in values]
            for key, values in calls.items()
        }

        def estimates(q, retry, costs=counts):
            rows = [{"id": key, **summarize(values, costs[key], q, retry)} for key, values in calls.items()]
            baseline = rows[0]["total"]
            for row in rows:
                row["saving"] = 1 - row["total"] / baseline
                row["input_limit_exceeded"] = sorted(
                    {
                        c["node"]
                        for c in calls[row["id"]]
                        if max_input_chars is not None
                        and len(c["prompt"]) > max_input_chars
                        and weight(c, q, retry) > 0
                    }
                )
                row["feasible"] = not row["input_limit_exceeded"]
            return rows

        main = estimates(uncertainty, restriction_retry)
        sensitivity = []
        for q in (0.0, 0.25, 0.5, 0.75, 1.0):
            for retry in (0.0, 0.1, 0.25):
                rows = estimates(q, retry)
                sensitivity.append(
                    {
                        "uncertainty": q,
                        "restriction_retry": retry,
                        "auto": choose(rows) if any(r["feasible"] for r in rows) else None,
                        "candidates": rows,
                    }
                )
        zero, one = estimates(0, restriction_retry), estimates(1, restriction_retry)
        thresholds = []
        # With a fused node, subset prompt sizes can make cost nonlinear in q.
        for base, cascade in [("V0", "V1"), ("V2", "V4"), ("V3", "V5"), ("V6", "V7")]:
            index = int(cascade[1:])
            target = zero[int(base[1:])]["total"]
            if zero[index]["total"] >= target:
                threshold = None
            elif one[index]["total"] <= target:
                threshold = 1.0
            else:
                low, high = 0.0, 1.0
                for _ in range(45):
                    mid = (low + high) / 2
                    if estimates(mid, restriction_retry)[index]["total"] < target:
                        low = mid
                    else:
                        high = mid
                threshold = (low + high) / 2
            thresholds.append({"base": base, "cascade": cascade, "max_uncertainty_for_saving": threshold})
        results.append(
            {
                "profile": asdict(profile),
                "images": {
                    key: profile.count(value["width"], value["height"]) for key, value in images.items()
                },
                "auto": choose(main),
                "candidates": main,
                "sensitivity": sensitivity,
                "cascade_thresholds": thresholds,
                "per_call_tokens": counts,
            }
        )
    return results, calls


def report_markdown(report):
    cfg = report["assumptions"]
    lines = ["# 계획 기반 토큰 비교", ""]
    for profile in report["profiles"]:
        label = "원본 유지" if profile["profile"]["patch_budget"] is None else "2,500패치 축소"
        best = next(row for row in profile["candidates"] if row["id"] == profile["auto"])
        lines.append(
            f"- **{label} 가정:** {best['id']}가 {best['total']:,.0f}토큰으로 최소이며 V0 대비 {best['saving']:.1%} 적다."
        )
    lines += [
        "",
        "## 비교 조건",
        "",
        f"- 전체 {len(report['pages'])}쪽의 중간 출력으로 행 수를 정하고, Use Case의 최종 GT와 문서 프롬프트를 사용했다.",
        "- 모델 호출·토큰 계산 API 호출은 0회다. OCR은 DB에서 읽고, 이미지 크기는 PDF 페이지 크기와 DPI로 계산했다.",
        f"- {report['dpi']} DPI, 텍스트 인코딩 `{report['encoding']}`. 실제 `gpt-6.1-terra`의 인코딩·이미지 전처리와 같다는 보장은 없다.",
        f"- 조건별 이미지 재판정률 {report['uncertainty']:.0%}, 제한 추출 후 전체 재추출률 {report['restriction_retry']:.0%}를 가정했다.",
        f"- 출력은 GT JSON 크기 + reason마다 {cfg['reason_tokens']}토큰. 호출당 추가 입력 {cfg['input_overhead']}토큰, 추론 출력 {cfg['reasoning_tokens']}토큰을 가정했다.",
        "- 기본값 0인 호출 추가 입력·추론 출력은 실제로 없다는 뜻이 아니라 미계측이다. CLI 시스템 프롬프트·전송 형식·별도 Structured Output 처리 비용은 여기에 포함되지 않는다.",
        "- 통합 Cascade는 조건별 불확실성이 독립적이라고 가정하고, 불확실한 조건만 이미지로 다시 평가한다. 실제 재판정률·정확도를 측정한 결과는 아니다.",
        f"- 이미지 계산에는 [공개 패치 규칙]({VISION_SOURCE})을 사용했다. 아래 두 프로필은 비교 가정이며 현재 모델의 확정 비용표가 아니다.",
        f"- [로컬 토큰 계산의 범위]({COUNTING_SOURCE})에 따라 결과는 계획 추정치로 기록한다. 실행기와 같은 문서 프롬프트를 사용한다.",
        "",
        "| 페이지 | 렌더링 크기 | OCR 문자 | OCR 토큰 |",
        "| --- | --- | --- | --- |",
    ]
    for key, page in report["pages"].items():
        lines.append(
            f"| {key} | {page['width']}×{page['height']} | {page['ocr_chars']:,} | {page['ocr_tokens']:,} |"
        )
    for result in report["profiles"]:
        label = "원본 유지 가정" if result["profile"]["patch_budget"] is None else "2,500패치 축소 가정"
        lines += [
            "",
            f"## {label}",
            "",
            f"- 이 가정에서 AUTO: **{result['auto']}**. 입력·출력 예상 토큰 합이 최소인 후보이며, 동률이면 번호가 작은 후보를 선택한다.",
            f"- 페이지당 이미지 입력: {next(iter(result['images'].values()))['tokens']:,}토큰. 동일 이미지를 다른 호출에서 다시 사용하면 다시 계산한다.",
            "",
            "| 후보 | 규칙 | 텍스트 입력 | 이미지 입력 | 추가 입력 | 출력·추론 | 합계 | V0 대비 절감 |",
            "| --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
        rule_names = ["-", "C", "F", "K", "C+F", "C+K", "F+K", "C+F+K"]
        for row, rules in zip(result["candidates"], rule_names):
            lines.append(
                f"| {row['id']} | {rules} | {row['input_text']:,.0f} | {row['input_image']:,.0f} | {row['input_overhead']:,.0f} | {row['output_visible'] + row['output_reasoning']:,.0f} | {row['total']:,.0f} | {row['saving']:.1%} |"
            )
        lines += [
            "",
            "- C: Cascade, F: 필터 통합, K: 추출 제한. 소수점은 재판정 확률을 반영한 기대값이며 표에서는 반올림한다.",
            "",
            "| 재판정률 | 전체 재추출 0% AUTO | 전체 재추출 10% AUTO | 전체 재추출 25% AUTO |",
            "| --- | --- | --- | --- |",
        ]
        for q in (0.0, 0.25, 0.5, 0.75, 1.0):
            options = [item["auto"] for item in result["sensitivity"] if item["uncertainty"] == q]
            lines.append(f"| {q:.0%} | {' | '.join(options)} |")
        lines.append("")
        for threshold in result["cascade_thresholds"]:
            limit = threshold["max_uncertainty_for_saving"]
            detail = (
                "재판정률 0%에서도 절감 없음" if limit is None else f"재판정률 약 {limit:.1%} 미만에서 절감"
            )
            lines.append(f"- {threshold['base']} → {threshold['cascade']}: {detail}.")
    lines += [
        "",
        "## 해석",
        "",
        "- F는 페이지별 반복 입력·이미지를 줄이지만 통합 조건·스키마·조건별 출력 비용을 추가한다.",
        "- K는 추출 레코드를 제한해 출력 비용을 줄이지만, 키 목록·제한 지시와 재추출 비용이 추가된다.",
        "- C는 OCR 입력과 재판정 비용을 모두 더한다. OCR이 이미지 환산 비용보다 크면 재판정이 없어도 손해일 수 있다.",
        "- 최종 Aggregate 입력은 동일하므로 후보별 비교 비용도 동일하다. 이미지 Aggregate와 DAG 실행은 `bkms.executor`가 담당한다.",
        "- 제공된 중간 출력의 행 수와 구조를 이용한 조건부 비교다. 처음 보는 자료에서 사용할 선택도·출력 크기 추정기는 아직 없다.",
        "",
        "## 재현 자료",
        "",
        "- [설정·데이터 해시·후보별 비용·민감도](comparison.json)",
        "- [조립한 프롬프트·출력 크기 표본·재판정 가중치](calls.json)",
        "- [비교한 DAG](plans.json)",
    ]
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description="모델 호출 없는 Use Case 토큰 계획 비교")
    parser.add_argument("--document", type=Path, default=Path("docs/Use Case.md"))
    parser.add_argument(
        "--workload", type=Path, required=True, help="전체 페이지의 중간 출력과 Aggregate 입력 JSON"
    )
    parser.add_argument("--operators", type=Path, default=Path("docs/Semantic Operators.md"))
    parser.add_argument("--database", type=Path, default=Path("data/draft.sqlite"))
    parser.add_argument("--pdf", type=Path, default=Path("data/sample.pdf"))
    parser.add_argument("--out", type=Path, default=Path("experiments/optimizer_token_plan"))
    parser.add_argument("--dpi", type=int, default=300)
    parser.add_argument("--encoding", default="o200k_base")
    parser.add_argument("--uncertainty", type=float, default=0.25)
    parser.add_argument("--restriction-retry", type=float, default=0.0)
    parser.add_argument("--reason-tokens", type=int, default=32)
    parser.add_argument("--reasoning-tokens", type=int, default=0)
    parser.add_argument("--input-overhead", type=int, default=0)
    args = parser.parse_args(argv)
    from tiktoken import get_encoding

    encoding = get_encoding(args.encoding)
    assumptions = Assumptions(args.reason_tokens, args.reasoning_tokens, args.input_overhead)
    case = load_workload(read_case(args.document), args.workload)
    book = PromptBook(args.operators)
    verify(case)
    pages, images, fingerprints = load_evidence(case, args.database, args.pdf, args.dpi)
    profiles, calls = compare(
        case, book, pages, images, encoding, assumptions, args.uncertainty, args.restriction_retry
    )
    report = {
        "model_calls": 0,
        "token_api_calls": 0,
        "estimate_only": True,
        "target_model": "gpt-6.1-terra",
        "model_profile_verified": False,
        "encoding": args.encoding,
        "tokenizer_version": version("tiktoken"),
        "dpi": args.dpi,
        "uncertainty": args.uncertainty,
        "restriction_retry": args.restriction_retry,
        "assumptions": asdict(assumptions),
        "use_case_sha256": case.source_hash,
        "workload_sha256": file_hash(args.workload),
        "operators_sha256": file_hash(args.operators),
        "implementation_sha256": {
            name: file_hash(Path(__file__).with_name(name))
            for name in ("token_plan.py", "token_cost.py", "plan.py", "rules.py", "use_case.py", "replay.py")
        },
        "sizing_reference": VISION_SOURCE,
        "token_counting_reference": COUNTING_SOURCE,
        **fingerprints,
        "pages": {
            key: {
                **images[key],
                "ocr_chars": len(page["page_text"] or ""),
                "ocr_tokens": len(encoding.encode(page["page_text"] or "", disallowed_special=())),
            }
            for key, page in pages.items()
        },
        "profiles": profiles,
    }
    plans = {c.id: c.rewrite.plan.to_dict() for c in candidates(case.plan)}
    args.out.mkdir(parents=True, exist_ok=True)
    for name, value in [("comparison.json", report), ("calls.json", calls), ("plans.json", plans)]:
        (args.out / name).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
    (args.out / "report.md").write_text(report_markdown(report))
    print(
        json.dumps(
            {
                "model_calls": 0,
                "profiles": [{"name": p["profile"]["name"], "auto": p["auto"]} for p in profiles],
                "report": str(args.out / "report.md"),
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
