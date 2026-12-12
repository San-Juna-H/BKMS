"""Offline relational replay with supplied semantic answers; never invokes a model.

This checks wiring and bag semantics under fixed answers, not semantic equivalence
of different prompts. Final SemMap/SemAggregate inputs are captured, not answered.
"""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field

from jsonschema import Draft202012Validator


def value(expression, row):
    if expression.op == "field":
        current = row
        for part in expression.value:
            current = current[part] if current is not None else None
        return current
    if expression.op == "literal":
        return copy.deepcopy(expression.value)
    args = [value(arg, row) for arg in expression.args]
    if expression.op == "record":
        return dict(zip(expression.value, args))
    if expression.op == "eq":
        return None not in args and args[0] == args[1]
    if expression.op == "and":
        return all(args)
    if expression.op == "not_null":
        return args[0] is not None
    if expression.op == "contains":
        return args[1] is not None and args[1] in args[0]
    if args[0] is None:
        return None
    if expression.op == "remove_hyphens":
        return args[0].replace("-", "")
    if expression.op in {"lower", "upper", "strip"}:
        return getattr(args[0], expression.op)()
    raise ValueError(f"Unsupported expression: {expression.op}")


def _join(node, relations, schemas):
    left_columns, right_columns = (schemas[i] for i in node.inputs)
    shared = set(left_columns) & set(right_columns)

    def matches(left, right):
        if node.op == "CrossJoin":
            return True
        for a, b in node.params["keys"]:
            av, bv = value(a, left), value(b, right)
            if not node.params.get("null_safe") and (av is None or bv is None):
                return False
            if av != bv:
                return False
        return True

    output = []
    for left in relations[0]:
        right_rows = [right for right in relations[1] if matches(left, right)]
        if node.op == "SemiJoin":
            if right_rows:
                output.append(left)
            continue
        if not right_rows and node.op == "LeftJoin":
            right_rows = [dict.fromkeys(right_columns)]
        for right in right_rows:
            merged = {f"left__{k}" if k in shared else k: v for k, v in left.items()}
            merged.update({f"right__{k}" if k in shared else k: v for k, v in right.items()})
            output.append(merged)
    return output


RELATIONAL_OPS = {
    "Scan",
    "Project",
    "Select",
    "Distinct",
    "Aggregate",
    "Join",
    "LeftJoin",
    "SemiJoin",
    "CrossJoin",
    "UnionAll",
}


def relational_rows(node, incoming, schemas, sources):
    """Ordinary bag operations shared by offline replay and the live executor."""
    p = node.params
    node_id = node.id
    rows = incoming[0] if incoming else []
    if node.op == "Scan":
        output = copy.deepcopy(sources[p["relation"]])
        for key in p.get("unique_keys", []):
            keys = [tuple(row[k] for k in key) for row in output]
            if any(None in k for k in keys) or len(set(keys)) != len(keys):
                raise ValueError(f"Invalid declared unique key at {node_id}")
    elif node.op == "Project":
        output = [{k: value(v, row) for k, v in p["fields"].items()} for row in rows]
    elif node.op == "Select":
        output = [row for row in rows if value(p["predicate"], row)]
    elif node.op == "Distinct":
        seen, output = set(), []
        for row in rows:
            key = json.dumps([row[k] for k in p["keys"]], sort_keys=True)
            if key not in seen:
                seen.add(key)
                output.append(row)
    elif node.op == "Aggregate":
        output = [{p["as"]: [value(p["collect"], row) for row in rows]}]
    elif node.op in {"Join", "LeftJoin", "SemiJoin", "CrossJoin"}:
        output = _join(node, incoming, schemas)
    elif node.op == "UnionAll":
        output = [row for relation in incoming for row in relation]
    else:
        raise ValueError(f"Not a relational operator: {node.op}")
    return output


@dataclass
class Replay:
    rows: dict = field(default_factory=dict)
    semantic_inputs: dict = field(default_factory=dict)
    join_decisions: dict = field(default_factory=dict)
    uncertain: dict = field(default_factory=dict)


def uncertain_null_keys(node, incoming):
    predicate = node.params.get("predicate")
    return (
        node.op == "Select"
        and predicate.op == "not_null"
        and any(value(predicate.args[0], row) is None for row in incoming[0])
    )


def replay(plan, sources, *, filter_answer, extract_answer, join_answer=None):
    """Replay logical operators; semantic callbacks supply fixed, schema-checked GT.

    Classification and conditional extraction reuse individual labels. Batch
    and Cascade affect calls only. This does not measure model accuracy.
    """
    plan.validate()
    result, schemas = Replay(), plan.schemas()
    for node_id in plan.order():
        node = plan.nodes[node_id]
        p = node.params
        incoming = [result.rows[i] for i in node.inputs]
        rows = incoming[0] if incoming else []
        missing = uncertain_null_keys(node, incoming)
        if node.op in RELATIONAL_OPS:
            output = relational_rows(node, incoming, schemas, sources)
        elif node.op in {"SemAggregate", "SemMap"}:
            if any(node_id in other.inputs for other in plan.nodes.values()):
                raise ValueError(
                    "Replay stops before final semantic evaluation; downstream execution is unsupported"
                )
            result.semantic_inputs[node_id] = copy.deepcopy(rows)
            output = []  # No fabricated final answer.
        elif node.op == "SemJoin":
            if join_answer is None:
                raise ValueError("SemJoin replay requires supplied pair decisions")
            output = []
            result.semantic_inputs[node_id] = []
            result.join_decisions[node_id] = {}
            for left in incoming[0]:
                for right in incoming[1]:
                    pair = {"left": left, "right": right}
                    result.semantic_inputs[node_id].append(copy.deepcopy(pair))
                    decision = join_answer(p["instruction"], copy.deepcopy(pair))
                    if type(decision) is not bool:
                        raise ValueError("SemJoin decisions must be boolean")
                    result.join_decisions[node_id][json.dumps(pair, sort_keys=True)] = decision
                    if decision:
                        output.append(
                            dict(zip(schemas[node_id], [*left.values(), *right.values()], strict=True))
                        )
        elif node.op == "SemFilter":
            result.semantic_inputs[node_id] = copy.deepcopy(rows)
            output = [row for row in rows if filter_answer(p["instruction"], copy.deepcopy(row))]
        elif node.op == "SemExtract":
            output = []
            result.semantic_inputs[node_id] = []
            classifier, fused = p.get("classification"), p.get("filter_extract")
            if fused:
                result.rows[fused["origin"]] = []
            validator = Draft202012Validator(p["record_schema"])
            for row in rows:
                result.semantic_inputs[node_id].append(copy.deepcopy(row))
                if fused:
                    if not filter_answer(fused["condition"], copy.deepcopy(row)):
                        continue
                    # Preserve the logical filter result even for empty extractions.
                    result.rows[fused["origin"]].append(copy.deepcopy(row))
                if classifier:
                    f = classifier["fields"]
                    records = [
                        {
                            f["predicate_id"]: condition["predicate_id"],
                            f["decision"]: filter_answer(condition["instruction"], copy.deepcopy(row)),
                            f["reason"]: "Fixed GT label; no model call",
                            f["evidence"]: {"sufficient": True},
                        }
                        for condition in classifier["conditions"]
                    ]
                else:
                    records = extract_answer(node_id, copy.deepcopy(row))
                for item in records:
                    validator.validate(item)
                    missing |= bool(item.get("missing"))
                    output.append({**row, **copy.deepcopy(item)})
        else:
            raise ValueError(f"Unsupported operator: {node.op}")
        if any(set(row) != set(schemas[node_id]) for row in output):
            raise ValueError(f"Replay output schema differs at {node_id}")
        result.rows[node_id] = [{key: copy.deepcopy(row[key]) for key in schemas[node_id]} for row in output]
        result.uncertain[node_id] = missing or any(result.uncertain[parent] for parent in node.inputs)
    return result
