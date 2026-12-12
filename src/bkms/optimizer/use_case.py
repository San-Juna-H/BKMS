"""Read the full-document query and GT without invoking models or source access.

Relational replay requires a separately supplied full-document workload.
Python declarations are read with ast.literal_eval, never executed.
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from jsonschema import Draft202012Validator

from . import Plan, candidates, col, expr, record
from .replay import replay

SEMANTIC_NODES = ("M", "D", "S", "ME", "DE", "G")
OPERATORS = ("SemFilter", "SemFilter", "SemFilter", "SemExtract", "SemExtract", "SemMap")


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
        plan.add(node_id, operator, parent, **params)
    base = ["page_id", "page_no", "title"]
    assignment_fields = base + list(declarations[3]["record_schema"]["properties"])
    detail_fields = base + list(declarations[4]["record_schema"]["properties"])
    plan.add(
        "A",
        "Project",
        "ME",
        fields={"assignment": record(**{k: col(k) for k in assignment_fields})},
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
    plan.add(
        "C",
        "Aggregate",
        "J",
        collect=record(assignment=col("assignment"), detail=col("detail")),
        **{"as": "candidates"},
    )
    plan.add("I", "Project", "S", fields={k: col(k) for k in base})
    plan.add("U", "CrossJoin", "I", "C")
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
    page_answers: dict[int, dict] = field(default_factory=dict)
    stage_tables: dict[str, list[dict]] = field(default_factory=dict)

    def page_answer(self, page_id):
        if page_id in self.page_answers:
            return self.page_answers[page_id]
        items = [i for i in self.documented_answer["차이·미확인 항목"] if i["section_page_id"] == page_id]
        return {"판정": self.documented_answer["판정"] if items else "확인 불가", "차이·미확인 항목": items}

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


def _read_operator_gt(plan, gt):
    """Read the six output tables without using GT as the execution workload."""
    schemas = plan.schemas()
    outputs = {}
    for node, body in zip(SEMANTIC_NODES, gt.values(), strict=True):
        (rows,) = tables(body)
        if rows and tuple(rows[0]) != schemas[node]:
            raise ValueError(f"Unexpected GT columns for {node}")
        for row in rows:
            for key in ("page_id", "page_no", "materials", "missing", "차이·미확인 항목"):
                if key in row:
                    row[key] = json.loads(row[key])
            for key in ("scope_label", "detail_code"):
                if row.get(key) == "null":
                    row[key] = None
        outputs[node] = rows

    for node, parent in (("ME", "M"), ("DE", "D")):
        selected = {r["page_id"] for r in outputs[parent]}
        schema = plan.nodes[node].params["record_schema"]
        validator = Draft202012Validator(schema)
        for row in outputs[node]:
            if row["page_id"] not in selected:
                raise ValueError(f"Unexpected GT page for {node}")
            validator.validate({key: row[key] for key in schema["properties"]})

    validator = Draft202012Validator(plan.nodes["G"].params["result_schema"])
    answers = {}
    for row in outputs["G"]:
        page_id = row["page_id"]
        if page_id in answers:
            raise ValueError(f"Duplicate SemMap GT for page {page_id}")
        answer = {"판정": row["판정"], "차이·미확인 항목": row["차이·미확인 항목"]}
        validator.validate(answer)
        for item in answer["차이·미확인 항목"]:
            if item["section_page_id"] != page_id:
                raise ValueError(f"GT issue belongs to another section on page {page_id}")
            if item["segment_no"] is not None and item["segment_no"] < 1:
                raise ValueError("GT segment numbers start at 1")
        answers[page_id] = answer
    if sorted(answers) != sorted(row["page_id"] for row in outputs["S"]):
        raise ValueError("Expected one SemMap GT row per selected section")

    return summarize_answers(outputs["G"]), answers, outputs


def summarize_answers(rows):
    """Summarize page verdicts for review without changing the SemMap table."""
    verdicts = {a["판정"] for a in rows}
    verdict = "불일치" if "불일치" in verdicts else "일치" if verdicts == {"일치"} else "확인 불가"
    issues = [item for a in rows for item in a["차이·미확인 항목"]]
    return {"판정": verdict, "차이·미확인 항목": issues}


def read_case(path):
    """Read the query and documented GT separately from model execution data."""
    text = Path(path).read_text()
    plan = build_plan(text)
    if text.count("# Ground Truth") != 1:
        raise ValueError("Expected one Ground Truth section")
    page_count = re.search(r"입력: PDF 전체 (\d+)쪽", text)
    if page_count is None:
        raise ValueError("Expected the full PDF page count")
    page_count = int(page_count[1])
    gt = sections(text.split("# Ground Truth", 1)[1])
    if len(gt) != len(SEMANTIC_NODES):
        raise ValueError("Expected one Ground Truth table per semantic operator")
    answer, page_answers, outputs = _read_operator_gt(plan, gt)
    return Case(
        plan,
        hashlib.sha256(text.encode()).hexdigest(),
        page_count,
        answer,
        page_answers=page_answers,
        stage_tables=outputs,
    )


def load_workload(case, source):
    """Load all page rows, semantic outputs and expected final semantic input for replay.

    The JSON supplies source_sha256, pages, filter_ids, extracted, expected_rows.
    The final answer remains exclusively defined by the specification.
    """
    data = source if isinstance(source, dict) else json.loads(Path(source).read_text())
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
        raise TypeError("Workload must supply the expected final semantic input")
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
    if baseline is not None and baseline.semantic_inputs["G"] != case.expected_rows:
        raise ValueError("Original query does not produce the supplied final input")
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

    # Physical routing can change, while the final logical operation must not.
    def logical_map(plan):
        node = plan.nodes["G"]
        physical = {"strategy", "batch_size", "routing", "row_batch"}
        return node.op, node.inputs, {k: v for k, v in node.params.items() if k not in physical}

    for candidate in candidates(case.plan):
        plan = candidate.rewrite.plan
        plan.validate()
        if logical_map(plan) != logical_map(case.plan):
            raise ValueError(f"{candidate.id}: final comparison instruction/schema/inputs changed")
        item = {
            "id": candidate.id,
            "rules": asdict(candidate.rules),
            "applied": candidate.rewrite.applied,
            "skipped": candidate.rewrite.skipped,
        }
        if baseline is not None:
            trace = case.run(plan)
            actual = trace.semantic_inputs["G"]
            if actual != case.expected_rows:
                raise ValueError(f"{candidate.id}: Final semantic input differs from supplied workload")
            for node_id in ("M", "D", "S", "ME", "DE", "J", "U"):
                if trace.rows[node_id] != baseline.rows[node_id]:
                    raise ValueError(f"{candidate.id}: rows differ at {node_id}")
            item.update(
                filter_pages={k: [row["page_id"] for row in trace.rows[k]] for k in ("M", "D", "S")},
                detail_codes=[row["detail_code"] for row in trace.rows["DE"]],
                join_rows=len(trace.rows["J"]),
                final_input=actual,
                final_input_equal=True,
                filter_row_evaluations=sum(
                    len(trace.semantic_inputs[n.id])
                    for n in plan.nodes.values()
                    if n.op == "SemFilter" or n.params.get("classification") or n.params.get("filter_extract")
                ),
            )
        output["candidates"].append(item)
    return output
