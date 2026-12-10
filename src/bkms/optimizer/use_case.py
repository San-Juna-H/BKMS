"""Read the full-document query and GT without invoking models or source access.

Relational replay requires a separately supplied full-document workload.
Python declarations are read with ast.literal_eval, never executed.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import re
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from jsonschema import Draft202012Validator

from . import Plan, candidates, col, expr, literal, record
from .__main__ import preview
from .replay import replay

SEMANTIC_NODES = ("M", "D", "S", "ME", "DE", "G")
OPERATORS = ("SemFilter", "SemFilter", "SemFilter", "SemExtract", "SemExtract", "SemAggregate")


def tables(text):
    """Read the simple pipe tables used by this document; reject unknown layouts."""
    result = []
    for block in re.findall(r"(?:^\|.*\|[ \t]*\n?)+", text, re.MULTILINE):
        rows = [[cell.strip() for cell in line.strip().strip("|").split("|")] for line in block.splitlines()]
        if len(rows) < 2 or any(not re.fullmatch(r":?-+:?", c.replace(" ", "")) for c in rows[1]):
            raise ValueError("Unsupported GT table")
        if any(len(row) != len(rows[0]) for row in rows[2:]):
            raise ValueError("GT table column count differs")
        result.append([dict(zip(rows[0], row)) for row in rows[2:]])
    return result


def sections(text):
    matches = list(re.finditer(r"^## (.+)$", text, re.MULTILINE))
    return {
        match[1]: text[match.end() : matches[i + 1].start() if i + 1 < len(matches) else len(text)]
        for i, match in enumerate(matches)
    }


def read_declarations(text):
    blocks = re.findall(r"```python\s*\n(.*?)```", text, re.DOTALL)
    if len(blocks) != len(OPERATORS):
        raise ValueError("Expected exactly six semantic declarations in Use Case")
    declarations = []
    for source, operator in zip(blocks, OPERATORS):
        tree = ast.parse(source)
        if len(tree.body) != 1 or not isinstance(tree.body[0], ast.Expr):
            raise ValueError("Expected a single operator declaration")
        call = tree.body[0].value
        if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name) or call.func.id != operator:
            raise ValueError(f"Expected {operator} declaration")
        names = [keyword.arg for keyword in call.keywords]
        if call.args or None in names or len(names) != len(set(names)):
            raise ValueError("Only unique literal keyword arguments are supported")
        declarations.append({keyword.arg: ast.literal_eval(keyword.value) for keyword in call.keywords})
    return declarations


def build_plan(text):
    declarations = read_declarations(text)
    plan = Plan()
    plan.add(
        "P",
        "Scan",
        relation="pages",
        columns=["page_id", "page_no", "drawing_no", "title", "page_text", "ocr_metadata", "ocr_status"],
        unique_keys=[["page_id"]],
    )
    plan.add("R", "Project", "P", fields={k: col(k) for k in ("page_id", "page_no", "title")})
    for node_id, operator, parent, declaration in zip(
        SEMANTIC_NODES, OPERATORS, ("R", "R", "R", "M", "D", "U"), declarations
    ):
        params = dict(declaration)
        params["fields"] = params.pop("inputs")
        params["media"] = {"page_image": {"key": "page_id", "text_available": True}}
        params["strategy"] = "image"
        if node_id == "DE":
            # Explicit contract from Optimizer rule 3, not inferred from a prompt.
            params["key_filterable"] = ["detail_code"]
        plan.add(node_id, operator, parent, **params)
    base = ["page_id", "page_no", "title"]
    assignment_fields = base + list(declarations[3]["record_schema"]["properties"])
    detail_fields = base + list(declarations[4]["record_schema"]["properties"])
    plan.add(
        "A",
        "Project",
        "ME",
        fields={
            "assignment": record(**{k: col(k) for k in assignment_fields}),
            "page_id": literal(None),
        },
    )
    plan.add("B", "Project", "DE", fields={"detail": record(**{k: col(k) for k in detail_fields})})
    plan.add(
        "J",
        "LeftJoin",
        "A",
        "B",
        keys=[
            (
                expr("remove_hyphens", col("assignment.detail_code")),
                expr("remove_hyphens", col("detail.detail_code")),
            ),
        ],
    )
    # Match the actual left+right schema order; Mermaid labels describe field sets.
    plan.add(
        "I",
        "Project",
        "S",
        fields={
            "assignment": literal(None),
            "page_id": col("page_id"),
            "detail": literal(None),
        },
    )
    plan.add("U", "UnionAll", "J", "I")
    plan.outputs = {"result": "G"}
    plan.validate()
    check_flowchart(text, plan)
    return plan


def check_flowchart(text, plan):
    diagrams = re.findall(r"```mermaid\s*\n(.*?)```", text, re.DOTALL)
    if len(diagrams) != 1:
        raise ValueError("Expected one Use Case flowchart")
    graph = diagrams[0]
    labels = dict(re.findall(r'(\w+)\["([^"]+)"\]', graph))
    actual = {key: re.sub(r"^\d+\. ", "", label).replace(" ", "") for key, label in labels.items()}
    if actual != {key: node.op for key, node in plan.nodes.items()}:
        raise ValueError("Use Case flowchart operators changed; update its explicit DAG adapter")
    edges = re.findall(r'(\w+)(?:\["[^"]+"\])?\s*-->\|"([^"]+)"\|\s*(\w+)', graph)
    expected = {(parent, node.id) for node in plan.nodes.values() for parent in node.inputs}
    if {(a, b) for a, _, b in edges} != expected or len(edges) != len(expected):
        raise ValueError("Use Case flowchart edges changed; update its explicit DAG adapter")
    for parent, label, child in edges:
        columns = [part.strip() for part in label.replace("<br/>", "").split(",")]
        index = plan.nodes[child].inputs.index(parent)
        expected_fields = plan.input_fields(child, index)
        if set(columns) != set(expected_fields) or len(columns) != len(expected_fields):
            raise ValueError(f"Flowchart columns differ on {parent} → {child}")


@dataclass
class Case:
    plan: Plan
    source_hash: str
    page_count: int
    documented_answer: dict
    pages: list[dict] = field(default_factory=list)
    filter_ids: dict[str, list[int]] = field(default_factory=dict)
    extracted: dict[str, dict[int, list[dict]]] = field(default_factory=dict)
    expected_rows: list[dict] | None = None

    def run(self, plan):
        if not self.pages:
            raise ValueError("Relational replay requires a full-document workload")
        by_instruction = {
            self.plan.nodes[node_id].params["instruction"]: set(ids)
            for node_id, ids in self.filter_ids.items()
        }
        return replay(
            plan,
            {"pages": self.pages},
            filter_answer=lambda instruction, row: row["page_id"] in by_instruction[instruction],
            extract_answer=lambda origin, row: self.extracted[origin].get(row["page_id"], []),
        )


def read_case(path):
    """Read the query and final GT; do not infer intermediate operator outputs."""
    text = Path(path).read_text()
    plan = build_plan(text)
    if text.count("# Ground Truth") != 1:
        raise ValueError("Expected one Ground Truth section")
    page_count = re.search(r"입력: PDF 전체 (\d+)쪽", text)
    if page_count is None:
        raise ValueError("Expected the full PDF page count")
    page_count = int(page_count[1])
    gt = sections(text.split("# Ground Truth", 1)[1])
    verdict = re.search(r"전체 판정: \*\*(일치|불일치|확인 불가)\*\*", gt["판정"])
    if verdict is None:
        raise ValueError("Expected the full-document verdict")
    items = tables(gt["차이·미확인 항목"])
    if len(items) != 1:
        raise ValueError("Expected one GT issue table")
    answer = {
        "판정": verdict[1],
        "차이·미확인 항목": [
            {key: value if key == "issue" else json.loads(value) for key, value in row.items()}
            for row in items[0]
        ],
    }
    Draft202012Validator(plan.nodes["G"].params["result_schema"]).validate(answer)
    for item in answer["차이·미확인 항목"]:
        if item["segment_no"] is not None and item["segment_no"] < 1:
            raise ValueError("GT segment numbers start at 1")
    return Case(plan, hashlib.sha256(text.encode()).hexdigest(), page_count, answer)


def load_workload(case, path):
    """Load all page rows, semantic outputs and expected Aggregate input for replay.

    The JSON supplies source_sha256, pages, filter_ids, extracted, expected_rows.
    The final answer remains exclusively defined by the specification.
    """
    data = json.loads(Path(path).read_text())
    if data["source_sha256"] != case.source_hash:
        raise ValueError("Workload was not prepared for the current Use Case")
    pages = data["pages"]
    ids = {row["page_id"] for row in pages}
    if (
        len(pages) != case.page_count
        or len(ids) != len(pages)
        or None in ids
        or {row["page_no"] for row in pages} != set(range(1, case.page_count + 1))
    ):
        raise ValueError("Workload must cover every PDF page exactly once")
    validate_gt_sources(case, ids)
    columns = case.plan.schemas()["P"]
    if any(set(row) != set(columns) for row in pages):
        raise ValueError("Workload page columns differ from Scan")
    pages = [{key: row[key] for key in columns} for row in pages]
    filters = data["filter_ids"]
    if set(filters) != {"M", "D", "S"}:
        raise ValueError("Workload must supply all three filter outputs")
    for selected in filters.values():
        if len(selected) != len(set(selected)) or not set(selected) <= ids:
            raise ValueError("Invalid workload filter page IDs")
    if set(data["extracted"]) != {"ME", "DE"}:
        raise ValueError("Workload must supply both extraction outputs")
    extracted = {
        node_id: {int(key): rows for key, rows in outputs.items()}
        for node_id, outputs in data["extracted"].items()
    }
    for node_id, parent in (("ME", "M"), ("DE", "D")):
        if set(extracted[node_id]) != set(filters[parent]):
            raise ValueError("Workload must supply extraction results for every selected page")
        validator = Draft202012Validator(case.plan.nodes[node_id].params["record_schema"])
        for records in extracted[node_id].values():
            for row in records:
                validator.validate(row)
    if not isinstance(data["expected_rows"], list):
        raise TypeError("Workload must supply the expected Aggregate input")
    return replace(
        case, pages=pages, filter_ids=filters, extracted=extracted, expected_rows=data["expected_rows"]
    )


def validate_gt_sources(case, page_ids):
    for item in case.documented_answer["차이·미확인 항목"]:
        for key in ("detail_page_id", "section_page_id"):
            if item[key] is not None and item[key] not in page_ids:
                raise ValueError("GT citation is not a source page_id in the full document")


def verify(case):
    case.plan.validate()
    baseline = case.run(case.plan) if case.pages else None
    if baseline is not None and baseline.aggregate_inputs["G"] != case.expected_rows:
        raise ValueError("Original query does not produce the supplied Aggregate input")
    output = {
        "source_sha256": case.source_hash,
        "input_page_count": case.page_count,
        "model_calls": 0,
        "semantic_equivalence_measured": False,
        "final_model_answer_verified": False,
        "relational_replay_performed": baseline is not None,
        "documented_answer": case.documented_answer,
        "candidates": [],
    }
    for candidate in candidates(case.plan):
        plan = candidate.rewrite.plan
        plan.validate()
        if plan.nodes["G"] != case.plan.nodes["G"]:
            raise ValueError(f"{candidate.id}: final Aggregate instruction/schema/inputs changed")
        item = {
            "id": candidate.id,
            "rules": asdict(candidate.rules),
            "applied": candidate.rewrite.applied,
            "skipped": candidate.rewrite.skipped,
        }
        if baseline is not None:
            trace = case.run(plan)
            actual = trace.aggregate_inputs["G"]
            if actual != case.expected_rows:
                raise ValueError(f"{candidate.id}: Aggregate input differs from supplied workload")
            for node_id in ("M", "D", "S", "ME", "J", "U"):
                if trace.rows[node_id] != baseline.rows[node_id]:
                    raise ValueError(f"{candidate.id}: rows differ at {node_id}")
            restricted = [n for n in plan.nodes.values() if n.params.get("restriction")]
            allowed = trace.rows[restricted[0].params["restriction"]["key_relation"]] if restricted else None
            item.update(
                filter_pages={k: [row["page_id"] for row in trace.rows[k]] for k in ("M", "D", "S")},
                detail_codes=[row["detail_code"] for row in trace.rows["DE"]],
                allowed_keys=allowed,
                join_rows=len(trace.rows["J"]),
                aggregate_input=actual,
                aggregate_input_equal=True,
                filter_row_evaluations=sum(
                    len(trace.semantic_inputs[n.id])
                    for n in plan.nodes.values()
                    if n.op == "SemFilter" or n.params.get("classification")
                ),
            )
        output["candidates"].append(item)
    return output


def markdown_report(report):
    lines = [
        "# Use Case 계획 검증",
        "",
        f"- 입력 범위: PDF 전체 {report['input_page_count']}쪽.",
        f"- 문서 GT 판정: {report['documented_answer']['판정']}.",
        "- 검증: 선언·Flow Chart·GT 스키마와 후보별 최종 Aggregate 계약.",
        "- 모델 호출은 0회이며 최종 답변의 정확도는 측정하지 않았다.",
        f"- 관계 연산 재생: {'수행' if report['relational_replay_performed'] else '미수행'}.",
        "",
        "| 후보 | 적용 규칙 | 계획 검증 |",
        "| --- | --- | --- |",
    ]
    for item in report["candidates"]:
        names = [
            name
            for key, name in [("cascade", "C"), ("filter_fusion", "F"), ("extract_restriction", "K")]
            if item["rules"][key]
        ]
        lines.append(f"| {item['id']} | {' + '.join(names) or '-'} | 통과 |")
    lines += [
        "",
        "- [전후 DAG](plans.md)",
        "- [후보별 계획과 변환 내역](candidates.json)",
        "- [검증 결과](verification.json)",
    ]
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description="Use Case GT로 Optimizer를 검증한다. 모델 호출 없음.")
    parser.add_argument("--document", type=Path, default=Path("docs/Use Case.md"))
    parser.add_argument("--out", type=Path, default=Path("experiments/optimizer_use_case"))
    parser.add_argument("--workload", type=Path, help="전체 페이지의 중간 출력과 Aggregate 입력 JSON")
    args = parser.parse_args(argv)
    case = read_case(args.document)
    if args.workload:
        case = load_workload(case, args.workload)
    report = verify(case)
    plans, markdown = preview(case.plan)
    args.out.mkdir(parents=True, exist_ok=True)
    for filename, payload in [
        ("original.json", case.plan.to_dict()),
        ("candidates.json", plans),
        ("verification.json", report),
    ]:
        (args.out / filename).write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    (args.out / "plans.md").write_text(markdown)
    (args.out / "report.md").write_text(markdown_report(report))
    print(
        json.dumps(
            {
                "candidates_passed": len(report["candidates"]),
                "model_calls": 0,
                "report": str(args.out / "report.md"),
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
