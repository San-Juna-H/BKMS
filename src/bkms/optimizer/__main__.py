"""Preview rewrites without opening a database or constructing a model client."""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict
from pathlib import Path

from . import Plan, candidates, col, expr, record


def demo_plan():
    """A generic two-filter / nested-Project join, unrelated to drawing page numbers."""
    plan = Plan()
    plan.add("records", "Scan", relation="R", columns=["rid", "text"], unique_keys=[["rid"]])
    config = {
        "fields": ["text", "image"],
        "model": "fixture-only",
        "strategy": "image",
        "media": {"image": {"key": "rid", "text_available": True}},
    }
    plan.add("condition_a", "SemFilter", "records", instruction="조건 A에 해당하는 행을 선택하라.", **config)
    plan.add("condition_b", "SemFilter", "records", instruction="조건 B에 해당하는 행을 선택하라.", **config)
    plan.add("requirements", "Scan", relation="L", columns=["code", "label"])
    schema = {
        "type": "object",
        "properties": {"code": {"type": ["string", "null"]}, "value": {"type": "string"}},
        "required": ["code", "value"],
        "additionalProperties": False,
    }
    plan.add(
        "extract",
        "SemExtract",
        "condition_b",
        instruction="입력에서 코드별 값을 추출하라.",
        record_schema=schema,
        key_filterable=["code"],
        **config,
    )
    plan.add(
        "pack",
        "Project",
        "extract",
        fields={"record": record(code=col("code"), value=col("value"), source=col("rid"))},
    )
    plan.add("alias", "Project", "pack", fields={"item": col("record")})
    plan.add(
        "match",
        "LeftJoin",
        "requirements",
        "alias",
        keys=[(expr("remove_hyphens", col("code")), expr("remove_hyphens", col("item.code")))],
        null_safe=False,
    )
    plan.add(
        "summary", "SemAggregate", "match", instruction="연결 결과를 요약하라.", fields=["label", "item"]
    )
    plan.outputs = {"selected": "condition_a", "matched": "match", "summary": "summary"}
    return plan.validate()


def preview(plan, *, max_instruction_chars=None):
    variants = candidates(plan, max_instruction_chars=max_instruction_chars)
    report = {"dry_run_only": True, "model_calls": 0, "cost_estimated": False, "candidates": []}
    for candidate in variants:
        rewritten = candidate.rewrite
        report["candidates"].append(
            {
                "id": candidate.id,
                "rules": asdict(candidate.rules),
                "duplicate_of": candidate.duplicate_of,
                "applied": rewritten.applied,
                "skipped": rewritten.skipped,
                "plan": rewritten.plan.to_dict(),
            }
        )
    lines = [
        "# Optimizer 확인",
        "",
        "- 모델 호출 없이 계획만 매칭·변환했다.",
        "- 모델 응답의 동치성과 실제 토큰 절감은 측정하지 않았다.",
        "- fallback·Cascade 속성은 실행기를 위한 계획 정보이며 이 명령에서 실행하지 않는다.",
        "- 화살표에는 다음 연산자가 읽는 필드만 표시한다. 뒤에서 사용하는 나머지 열은 행에 보존한다.",
        "- 가상 입력은 `image(rid)`처럼 원본 조회 키와 함께 표시한다. 전체 전달 열은 계획 JSON으로 확인한다.",
        "",
        "| 후보 | Cascade | 필터 통합 | 추출 제한 | 적용 수 | 동일 계획 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for candidate in variants:
        r = candidate.rules
        flags = ["ON" if flag else "OFF" for flag in (r.cascade, r.filter_fusion, r.extract_restriction)]
        lines.append(
            f"| {candidate.id} | {' | '.join(flags)} | {len(candidate.rewrite.applied)} | "
            f"{candidate.duplicate_of or '-'} |"
        )
    for label, selected in [("원래 계획", plan), ("세 규칙을 켠 후보 V7", variants[-1].rewrite.plan)]:
        lines.extend(["", f"## {label}", "", "```mermaid", selected.mermaid(), "```"])
    lines.extend(["", "## V7 변환 내역", ""])
    for change in variants[-1].rewrite.applied:
        lines.append(f"- `{change['rule']}`: {', '.join(change['nodes'])} — {change['reason']}")
    for change in variants[-1].rewrite.skipped:
        lines.append(f"- 미적용 `{change['rule']}`: {', '.join(change['nodes'])} — {change['reason']}")
    return report, "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description="모델 호출 없는 DAG Optimizer 확인")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--demo", action="store_true", help="일반화된 합성 계획 사용")
    source.add_argument("--plan", type=Path, help="version=1 계획 JSON")
    parser.add_argument("--out", type=Path, help="계획 JSON과 Mermaid 보고서를 저장할 폴더")
    parser.add_argument("--max-instruction-chars", type=int)
    args = parser.parse_args(argv)
    try:
        plan = demo_plan() if args.demo else Plan.from_dict(json.loads(args.plan.read_text()))
        report, markdown = preview(plan, max_instruction_chars=args.max_instruction_chars)
        if args.out:
            args.out.mkdir(parents=True, exist_ok=True)
            (args.out / "original.json").write_text(
                json.dumps(plan.to_dict(), ensure_ascii=False, indent=2) + "\n"
            )
            (args.out / "candidates.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
            (args.out / "report.md").write_text(markdown)
        summary = {k: v for k, v in report.items() if k != "candidates"}
        summary["candidates"] = [{k: v for k, v in c.items() if k != "plan"} for c in report["candidates"]]
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    except (ValueError, KeyError, TypeError, OSError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
