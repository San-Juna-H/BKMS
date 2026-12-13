"""Pattern-based rewrites only: no model, source, database, or execution client."""

from __future__ import annotations

import copy
import json
from collections import defaultdict
from dataclasses import dataclass, field

from .plan import SEMANTIC_OPS, Node, Plan, col, encode, expr, input_specs, literal


@dataclass(frozen=True)
class Rules:
    cascade: bool = False
    filter_fusion: bool = False
    filter_extract_fusion: bool = False
    batch: bool = False

    @property
    def strategy(self):
        return "batch" if self.batch else "cascade" if self.cascade else "image"


VARIANTS = {
    "V0": Rules(),
    "V1": Rules(batch=True, filter_fusion=True),
    "V2": Rules(batch=True, filter_extract_fusion=True),
    "V3": Rules(cascade=True, filter_fusion=True),
    "V4": Rules(cascade=True, filter_extract_fusion=True),
    "V5": Rules(filter_fusion=True),
    "V6": Rules(filter_extract_fusion=True),
    "V7": Rules(batch=True),
    "V8": Rules(cascade=True),
}


@dataclass
class Rewrite:
    plan: Plan
    applied: list[dict] = field(default_factory=list)
    skipped: list[dict] = field(default_factory=list)

    def report(self, rule, nodes, reason, *, applied=False):
        target = self.applied if applied else self.skipped
        target.append({"rule": rule, "nodes": list(nodes), "reason": reason})


def _new(plan, stem, op, *inputs, **params):
    node_id = plan.fresh(stem)
    return plan.add(node_id, op, *inputs, **params)


def _object(properties):
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


def classification_instruction(conditions, names):
    """Shared by the rewrite and offline estimates of subset image rechecks."""
    return (
        "각 조건을 독립적으로 판정하고 false도 포함해 조건마다 records에 정확히 한 건을 반환하라.\n"
        f"레코드 필드는 {json.dumps(names, ensure_ascii=False)} 대응을 사용하라.\n"
        "각 조건의 판정, 근거, sufficient를 기록하라. "
        "바깥 reason은 요약하고, 하나라도 불충분하면 바깥 evidence.sufficient=false로 답하라.\n"
        "조건 목록: " + json.dumps(conditions, ensure_ascii=False)
    )


def subset_classifier(node, indices):
    node = copy.deepcopy(node)
    spec = node.params["classification"]
    conditions = [spec["conditions"][index] for index in indices]
    spec.update(conditions=conditions, min_records=len(indices), max_records=len(indices))
    ids = [condition["predicate_id"] for condition in conditions]
    node.params["record_schema"]["properties"][spec["fields"]["predicate_id"]]["enum"] = ids
    records = node.params["answer_schema"]["properties"]["records"]
    records.update(items=node.params["record_schema"], minItems=len(indices), maxItems=len(indices))
    node.params["instruction"] = classification_instruction(conditions, spec["fields"])
    return node


def _cascade(result):
    for node in result.plan.nodes.values():
        p = node.params
        if node.op not in SEMANTIC_OPS:
            continue
        media = [sources[f] for _, fields, sources in input_specs(node) for f in fields if f in sources]
        if p.get("strategy", "image") != "image":
            reason = "Only an image strategy is eligible; preserve explicit existing strategies"
        elif not media or not all(m.get("text_available") for m in media):
            reason = "No declared text alternative for every visual input"
        else:
            p["strategy"] = "cascade"
            p["routing"] = {
                "first": "text",
                "fallback": "image",
                "max_image_attempts": 1,
                "uncertain": "not sufficient",
                "forward_previous_answer": False,
            }
            result.report(
                "cascade",
                [node.id],
                "Changed execution properties; same logical inputs/outputs",
                applied=True,
            )
            continue
        result.report("cascade", [node.id], reason)


def _filter_fusion(result, max_instruction_chars):
    plan = result.plan
    groups = defaultdict(list)
    for node in plan.nodes.values():
        if node.op == "SemFilter":
            signature = {k: v for k, v in node.params.items() if k != "instruction"}
            key = (node.inputs, json.dumps(encode(signature), sort_keys=True, ensure_ascii=False))
            groups[key].append(node)
    for filters in groups.values():
        ids = [n.id for n in filters]
        if len(filters) < 2:
            result.report("filter_fusion", ids, "Fewer than two filters with identical inputs and settings")
            continue
        parent = filters[0].inputs[0]
        keys = plan.unique_keys(parent)
        if not keys:
            result.report("filter_fusion", ids, "Input has no declared non-null unique row key")
            continue
        row_key = keys[0]
        columns = plan.schemas()[parent]
        used = set(columns)
        names = {}
        for base in ("predicate_id", "decision", "reason", "evidence"):
            name = base
            while name in used:
                name = "_" + name
            names[base] = name
            used.add(name)
        conditions = [
            {"predicate_id": f"p{i}", "instruction": n.params["instruction"]}
            for i, n in enumerate(filters, 1)
        ]
        instruction = classification_instruction(conditions, names)
        if max_instruction_chars is not None and len(instruction) > max_instruction_chars:
            result.report(
                "filter_fusion", ids, "Generated instruction exceeds the configured character limit"
            )
            continue
        evidence = _object({"sufficient": {"type": "boolean"}})
        schema = _object(
            {
                names["predicate_id"]: {"type": "string", "enum": [c["predicate_id"] for c in conditions]},
                names["decision"]: {"type": "boolean"},
                names["reason"]: {"type": "string"},
                names["evidence"]: evidence,
            }
        )
        params = copy.deepcopy(filters[0].params)
        params.update(
            instruction=instruction,
            record_schema=schema,
            answer_schema=_object(
                {
                    "records": {
                        "type": "array",
                        "items": schema,
                        "minItems": len(filters),
                        "maxItems": len(filters),
                    },
                    "reason": {"type": "string"},
                }
            ),
            classification={
                "conditions": conditions,
                "fields": names,
                "row_key": row_key,
                "origins": ids,
                "min_records": len(filters),
                "max_records": len(filters),
                "require_each_predicate_once": True,
            },
        )
        classifier = _new(plan, f"{parent}_classification", "SemExtract", parent, **params)
        for node, condition in zip(filters, conditions):
            predicate = expr(
                "and",
                expr("eq", col(names["predicate_id"]), literal(condition["predicate_id"])),
                expr("eq", col(names["decision"]), literal(True)),
            )
            selected = _new(plan, f"{node.id}_decision", "Select", classifier, predicate=predicate)
            plan.nodes[node.id] = Node(
                node.id,
                "SemiJoin",
                (parent, selected),
                {"keys": [(col(k), col(k)) for k in row_key], "null_safe": False},
            )
        plan.validate()
        result.report(
            "filter_fusion",
            ids,
            "Shared SemExtract + Select + SemiJoin on the original row key",
            applied=True,
        )


def _filter_extract_fusion(result, max_instruction_chars):
    """Only fuse an eligible single-consumer filter feeding an ordinary extraction."""
    plan = result.plan
    for extract in list(plan.nodes.values()):
        p = extract.params
        if extract.op != "SemExtract" or p.get("classification") or p.get("filter_extract"):
            continue
        parent = plan.nodes[extract.inputs[0]]
        if parent.op != "SemFilter":
            continue
        f = parent.params
        pair = [parent.id, extract.id]
        if plan.consumers(parent.id) != {extract.id}:
            result.report("filter_extract_fusion", pair, "Filter output is also consumed elsewhere")
            continue
        if (
            f.get("strategy", "image") != "image"
            or p.get("strategy", "image") != "image"
            or any(f.get(k) != p.get(k) for k in ("media", "model", "reasoning_effort", "image_detail"))
            or not set(f.get("media", {})).intersection(f["fields"], p["fields"])
        ):
            result.report(
                "filter_extract_fusion", pair, "Both operators must read the same image and settings"
            )
            continue
        instruction = f"필터 조건\n{f['instruction']}\n\n통과한 경우의 추출 지시\n{p['instruction']}"
        if max_instruction_chars is not None and len(instruction) > max_instruction_chars:
            result.report("filter_extract_fusion", pair, "Combined instruction exceeds the configured limit")
            continue
        extract.inputs = parent.inputs
        p.update(
            fields=list(dict.fromkeys([*f["fields"], *p["fields"]])),
            instruction=instruction,
            filter_extract={"origin": parent.id, "condition": f["instruction"]},
        )
        result.report(
            "filter_extract_fusion",
            pair,
            "Conditional extraction with a separate filter decision",
            applied=True,
        )
    plan.prune().validate()


BATCH_SIZE = 5


def _batch(result):
    plan = result.plan
    for node in plan.nodes.values():
        p = node.params
        if node.op not in SEMANTIC_OPS:
            continue
        if node.op == "SemAggregate":
            result.report("batch", [node.id], "One global aggregate already receives the entire input")
            continue
        if p.get("strategy", "image") != "image":
            result.report("batch", [node.id], "Preserve explicit existing strategy")
            continue
        # Keep the compact (page, condition) format for filters on unique pages.
        # Other operators may have multiple inputs for a single page or no page key.
        key = p.get("media", {}).get("page_image", {}).get("key")
        if (node.op == "SemFilter" or p.get("classification")) and (
            "page_image" not in p["fields"] or (key,) not in plan.unique_keys(node.inputs[0])
        ):
            if p.get("classification"):
                result.report("batch", [node.id], "Classifier needs a unique page key")
                continue
            p["row_batch"] = True
        p.update(strategy="batch", batch_size=BATCH_SIZE)
        result.report("batch", [node.id], "Group independent inputs, preserving their order", applied=True)


def row_batch(node):
    p = node.params
    return bool(
        p.get("batch_size")
        and (
            p.get("row_batch")
            or (node.op == "SemFilter" and "page_image" not in p["fields"])
            or (node.op in {"SemMap", "SemExtract", "SemJoin"} and not p.get("classification"))
        )
    )


def batch_request(node, rows, book=None):
    """Build the wire schema for the actual batch, including a short final batch."""
    p = node.params
    count = len(rows)
    if not 0 < count <= p["batch_size"]:
        raise ValueError("Batch size out of range")
    if row_batch(node):
        if book is None:
            from ..prompts import PromptBook

            book = PromptBook()
        ids = list(range(1, count + 1))
        item = _object(
            {
                "row_id": {"type": "integer", "enum": ids},
                "answer": book.answer_schema(node),
                "evidence": _object({"sufficient": {"type": "boolean"}}),
            }
        )
        wire = copy.deepcopy(node)
        wire.params.update(
            row_batch=True,
            answer_schema=_object(
                {
                    "items": {"type": "array", "items": item, "minItems": count, "maxItems": count},
                    "reason": {"type": "string"},
                }
            ),
        )
        return wire, ids
    key = p["media"]["page_image"]["key"]
    ids = [r[key] for r in rows]
    if not 0 < len(ids) <= p["batch_size"] or len(set(ids)) != len(ids):
        raise ValueError("Expected a nonempty batch with unique page IDs within the configured size")
    spec = p.get("classification")
    conditions = spec["conditions"] if spec else [{"predicate_id": node.id, "instruction": p["instruction"]}]
    predicates = [c["predicate_id"] for c in conditions]
    n = len(ids) * len(predicates)
    item = _object(
        {
            "page_id": {"type": "integer", "enum": ids},
            "predicate_id": {"type": "string", "enum": predicates},
            "decision": {"type": "boolean"},
            "reason": {"type": "string"},
            "evidence": _object({"sufficient": {"type": "boolean"}}),
        }
    )
    request = copy.deepcopy(node)
    request.params.update(
        instruction=json.dumps(conditions, ensure_ascii=False),
        answer_schema=_object(
            {
                "records": {"type": "array", "items": item, "minItems": n, "maxItems": n},
                "reason": {"type": "string"},
            }
        ),
    )
    return request, [(i, pred) for i in ids for pred in predicates]


def optimize(plan: Plan, rules: Rules = Rules(), *, max_instruction_chars: int | None = None) -> Rewrite:
    """Return an independent, validated candidate. No execution or cost claim is made."""
    plan.validate()
    if max_instruction_chars is not None and max_instruction_chars < 1:
        raise ValueError("max_instruction_chars must be positive")
    original_schemas = plan.schemas()
    baseline = {name: original_schemas[node] for name, node in plan.outputs.items()}
    if rules.batch and rules.cascade:
        raise ValueError("Batch and Cascade cannot be combined")
    if rules.filter_fusion and rules.filter_extract_fusion:
        raise ValueError("Choose one logical fusion")
    result = Rewrite(plan.clone().prune())
    if rules.filter_fusion:
        _filter_fusion(result, max_instruction_chars)
    if rules.filter_extract_fusion:
        _filter_extract_fusion(result, max_instruction_chars)
    if rules.batch:
        _batch(result)
    if rules.cascade:
        _cascade(result)
    result.plan.prune().validate()
    schemas = result.plan.schemas()
    if baseline != {name: schemas[node] for name, node in result.plan.outputs.items()}:
        raise ValueError("Rewrite changed the observable output schema")
    # These rules change decisions/row counts, not the existing nodes' columns.
    # A model's selected fields must never become an implicit early Project.
    for node_id, columns in original_schemas.items():
        if node_id in schemas and schemas[node_id] != columns:
            raise ValueError(f"Rewrite changed carried columns at {node_id}")
    return result


@dataclass
class Candidate:
    id: str
    rules: Rules
    rewrite: Rewrite
    duplicate_of: str | None = None


def candidates(plan, **options):
    """Baseline, paired optimizations, then each rule in isolation."""
    seen, output = {}, []
    for name, rules in VARIANTS.items():
        rewrite = optimize(plan, rules, **options)
        digest = rewrite.plan.fingerprint()
        output.append(Candidate(name, rules, rewrite, seen.get(digest)))
        seen.setdefault(digest, name)
    return output
