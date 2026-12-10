"""Pattern-based rewrites only: no model, source, database, or execution client."""

from __future__ import annotations

import copy
import json
from collections import defaultdict
from dataclasses import dataclass, field

from .plan import Node, Plan, col, encode, expr, key_expression, literal, through_project


@dataclass(frozen=True)
class Rules:
    cascade: bool = True
    filter_fusion: bool = True
    extract_restriction: bool = True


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
        "각 조건의 판정, 근거, sufficient와 missing을 기록하라. "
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
        eligible = node.op == "SemFilter" or (node.op == "SemExtract" and p.get("classification"))
        if not eligible:
            continue
        media = [p.get("media", {})[f] for f in p["fields"] if f in p.get("media", {})]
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
                "uncertain": "not sufficient or nonempty missing",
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
        evidence = _object(
            {"sufficient": {"type": "boolean"}, "missing": {"type": "array", "items": {"type": "string"}}}
        )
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


def _restriction_match(plan, join):
    if join.params.get("null_safe"):
        return None, "Null-safe equality is not supported by the non-null key restriction"
    if len(join.params["keys"]) != 1:
        return None, "Only single-key equality joins are supported"
    left_expr, right_expr = join.params["keys"][0]
    if not key_expression(left_expr) or not key_expression(right_expr):
        return None, "Join keys must use explicit supported deterministic normalizers"
    current = join.inputs[1]
    expected_consumer = join.id
    path = []
    while True:
        if plan.consumers(current) != {expected_consumer}:
            return None, "Right extraction or projection has another consumer requiring the full result"
        node = plan.nodes[current]
        path.append(current)
        if node.op != "Project":
            break
        try:
            right_expr = through_project(right_expr, node.params["fields"])
        except (KeyError, ValueError):
            return None, "Cannot resolve the join key through Project"
        expected_consumer, current = current, node.inputs[0]
    if node.op != "SemExtract" or node.params.get("restriction"):
        return None, "Right input is not an unrestricted SemExtract through row-preserving Projects"
    if not key_expression(right_expr):
        return None, "Projected join key is not a supported field normalization"
    fields = {path[0] for path in right_expr.refs()}
    extracted = set(node.params["record_schema"].get("properties", {}))
    permitted = set(node.params.get("key_filterable", []))
    if len(fields) != 1 or not fields <= extracted or not fields <= permitted:
        return None, "Extraction must explicitly permit independent restriction by this output field"
    left = join.inputs[0]
    if left == current or current in plan.ancestors(left):
        return None, "Left keys depend on the right extraction; rewriting would create a cycle"
    return (node, left_expr, right_expr, path), None


def _extract_restriction(result):
    plan = result.plan
    joins = [n for n in plan.nodes.values() if n.op in {"Join", "LeftJoin"}]
    for join in joins:
        match, reason = _restriction_match(plan, join)
        if match is None:
            result.report("extract_restriction", [join.id], reason)
            continue
        extraction, left_expr, right_expr, path = match
        original_columns = plan.schemas()[extraction.id]
        key_name = plan.fresh_column("_join_key")
        allowed = plan.fresh_column("_allowed_keys")
        key_project = _new(plan, f"{join.id}_key", "Project", join.inputs[0], fields={key_name: left_expr})
        key_select = _new(
            plan, f"{join.id}_nonnull", "Select", key_project, predicate=expr("not_null", col(key_name))
        )
        distinct = _new(plan, f"{join.id}_distinct", "Distinct", key_select, keys=[key_name])
        aggregate = _new(
            plan, f"{join.id}_key_array", "Aggregate", distinct, collect=col(key_name), **{"as": allowed}
        )
        cross = _new(plan, f"{extraction.id}_with_keys", "CrossJoin", extraction.inputs[0], aggregate)
        params = copy.deepcopy(extraction.params)
        params["fields"] = [*params["fields"], allowed]
        params["instruction"] += (
            f"\n출력 레코드에서 {right_expr.describe()} 값이 입력 필드 {allowed} 배열에 포함되는 대상만 "
            "추출하라. 원래 출력 필드와 값의 표현 방식은 유지하라."
        )
        params["restriction"] = {
            "allowed_field": allowed,
            "key": right_expr,
            "key_relation": aggregate,
            "origin": extraction.id,
            "empty_keys": "empty_relation_without_model_call",
            "fallback": {
                "instruction": extraction.params["instruction"],
                "fields": extraction.params["fields"],
                "when": ["uncertain_keys", "input_limit", "insufficient_extraction_evidence"],
                "max_retries": 1,
            },
        }
        restricted = _new(plan, f"{extraction.id}_restricted", "SemExtract", cross, **params)
        selected = _new(
            plan,
            f"{extraction.id}_allowed",
            "Select",
            restricted,
            predicate=expr("contains", col(allowed), right_expr),
        )
        # Retain the old id and schema, so every original Project and downstream edge stays intact.
        plan.nodes[extraction.id] = Node(
            extraction.id, "Project", (selected,), {"fields": {c: col(c) for c in original_columns}}
        )
        plan.validate()
        result.report(
            "extract_restriction",
            [join.id, *path],
            "Project → Select → Distinct → Aggregate → CrossJoin; restore original extraction schema",
            applied=True,
        )


def optimize(plan: Plan, rules: Rules = Rules(), *, max_instruction_chars: int | None = None) -> Rewrite:
    """Return an independent, validated candidate. No execution or cost claim is made."""
    plan.validate()
    if max_instruction_chars is not None and max_instruction_chars < 1:
        raise ValueError("max_instruction_chars must be positive")
    original_schemas = plan.schemas()
    baseline = {name: original_schemas[node] for name, node in plan.outputs.items()}
    result = Rewrite(plan.clone().prune())
    if rules.filter_fusion:
        _filter_fusion(result, max_instruction_chars)
    if rules.extract_restriction:
        _extract_restriction(result)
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
    """Use the V0–V7 ordering in Experiments.md and identify identical plans."""
    seen, output = {}, []
    switches = [
        Rules(False, False, False),
        Rules(True, False, False),
        Rules(False, True, False),
        Rules(False, False, True),
        Rules(True, True, False),
        Rules(True, False, True),
        Rules(False, True, True),
        Rules(True, True, True),
    ]
    for index, rules in enumerate(switches):
        rewrite = optimize(plan, rules, **options)
        digest = rewrite.plan.fingerprint()
        candidate = Candidate(f"V{index}", rules, rewrite, seen.get(digest))
        seen.setdefault(digest, candidate.id)
        output.append(candidate)
    return output
