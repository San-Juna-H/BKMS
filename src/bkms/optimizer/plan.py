"""A serializable logical DAG. Building or inspecting a plan never executes it."""

from __future__ import annotations

import copy
import hashlib
import html
import json
from dataclasses import dataclass, field
from typing import Any

from jsonschema import Draft202012Validator

from ..prompts import aggregate_columns, aggregate_is_flat


@dataclass(frozen=True)
class Expr:
    op: str
    args: tuple[Expr, ...] = ()
    value: Any = None

    def refs(self):
        if self.op == "field":
            return {tuple(self.value)}
        return set().union(*(arg.refs() for arg in self.args))

    def describe(self):
        if self.op == "field":
            return ".".join(self.value)
        if self.op == "literal":
            return json.dumps(self.value, ensure_ascii=False)
        if self.op == "record":
            return "{" + ", ".join(f"{k}: {v.describe()}" for k, v in zip(self.value, self.args)) + "}"
        return f"{self.op}({', '.join(arg.describe() for arg in self.args)})"


def col(*path):
    if len(path) == 1:
        path = tuple(path[0].split("."))
    return Expr("field", value=tuple(path))


def literal(value):
    return Expr("literal", value=value)


def record(**fields):
    return Expr("record", tuple(fields.values()), tuple(fields))


def expr(op, *args):
    return Expr(op, tuple(args))


ARITIES = {
    "eq": 2,
    "and": 2,
    "not_null": 1,
    "contains": 2,
    "lower": 1,
    "upper": 1,
    "strip": 1,
    "remove_hyphens": 1,
}
NORMALIZERS = {"lower", "upper", "strip", "remove_hyphens"}


def check_expr(value, columns):
    if not isinstance(value, Expr):
        raise TypeError("Expected an expression, not executable Python")
    if value.op == "field":
        if not value.value or any(not isinstance(part, str) or not part for part in value.value):
            raise ValueError("Invalid field path")
        if value.value[0] not in columns:
            raise ValueError(f"Unknown field: {value.describe()}")
        if value.args:
            raise ValueError("Field expressions cannot have arguments")
    elif value.op == "literal":
        json.dumps(value.value, allow_nan=False)
        if value.args:
            raise ValueError("Literal expressions cannot have arguments")
    elif value.op == "record":
        if len(value.value) != len(value.args) or len(set(value.value)) != len(value.value):
            raise ValueError("Invalid record fields")
    elif value.op not in ARITIES or len(value.args) != ARITIES[value.op]:
        raise ValueError(f"Unsupported expression: {value.op}")
    for arg in value.args:
        check_expr(arg, columns)


def through_project(value, fields):
    """Substitute a Project, including aliases and nested record construction."""
    if value.op == "field":
        head, *tail = value.value
        result = fields[head]
        for part in tail:
            if result.op == "record":
                result = dict(zip(result.value, result.args))[part]
            elif result.op == "field":
                result = Expr("field", value=(*result.value, part))
            else:
                raise ValueError("Cannot trace a nested field through this expression")
        return result
    return Expr(value.op, tuple(through_project(a, fields) for a in value.args), value.value)


def key_expression(value):
    """The prototype recognizes only explicit, null-preserving unary normalizers."""
    return value.op == "field" or (
        value.op in NORMALIZERS and len(value.args) == 1 and key_expression(value.args[0])
    )


def encode(value):
    if isinstance(value, Expr):
        return {"$expr": value.op, "args": [encode(a) for a in value.args], "value": encode(value.value)}
    if isinstance(value, dict):
        return {k: encode(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [encode(v) for v in value]
    return value


def decode(value):
    if isinstance(value, dict):
        if set(value) == {"$expr", "args", "value"}:
            payload = value["value"]
            if value["$expr"] in {"field", "record"}:
                payload = tuple(payload)
            return Expr(value["$expr"], tuple(decode(a) for a in value["args"]), payload)
        return {k: decode(v) for k, v in value.items()}
    if isinstance(value, list):
        return [decode(v) for v in value]
    return value


@dataclass
class Node:
    id: str
    op: str
    inputs: tuple[str, ...] = ()
    params: dict = field(default_factory=dict)


@dataclass
class Plan:
    nodes: dict[str, Node] = field(default_factory=dict)
    outputs: dict[str, str] = field(default_factory=dict)

    def add(self, node_id, op, *inputs, **params):
        if node_id in self.nodes:
            raise ValueError(f"Duplicate node id: {node_id}")
        self.nodes[node_id] = Node(node_id, op, tuple(inputs), copy.deepcopy(params))
        return node_id

    def fresh(self, stem):
        name, index = stem, 1
        while name in self.nodes:
            name = f"{stem}_{index}"
            index += 1
        return name

    def fresh_column(self, stem):
        used = {c for columns in self.schemas().values() for c in columns}
        name, index = stem, 1
        while name in used:
            name = f"{stem}_{index}"
            index += 1
        return name

    def clone(self):
        return copy.deepcopy(self)

    def order(self):
        done, active, ordered = set(), set(), []

        def visit(node_id):
            if node_id not in self.nodes:
                raise ValueError(f"Missing input node: {node_id}")
            if node_id in active:
                raise ValueError(f"Cycle at {node_id}")
            if node_id in done:
                return
            active.add(node_id)
            for parent in self.nodes[node_id].inputs:
                visit(parent)
            active.remove(node_id)
            done.add(node_id)
            ordered.append(node_id)

        for node_id in self.nodes:
            visit(node_id)
        return ordered

    def consumers(self, node_id):
        result = {n.id for n in self.nodes.values() if node_id in n.inputs}
        result.update(f"output:{name}" for name, value in self.outputs.items() if value == node_id)
        return result

    def ancestors(self, node_id):
        found, pending = set(), list(self.nodes[node_id].inputs)
        while pending:
            parent = pending.pop()
            if parent not in found:
                found.add(parent)
                pending.extend(self.nodes[parent].inputs)
        return found

    def schemas(self):
        schemas = {}
        for node_id in self.order():
            node = self.nodes[node_id]
            p = node.params
            incoming = [schemas[i] for i in node.inputs]
            unary = {"Project", "Select", "Distinct", "Aggregate", "SemFilter", "SemExtract", "SemAggregate"}
            binary = {"Join", "LeftJoin", "SemiJoin", "CrossJoin"}
            expected = 0 if node.op == "Scan" else 1 if node.op in unary else 2 if node.op in binary else None
            if expected is None and node.op != "UnionAll":
                raise ValueError(f"Unknown operator: {node.op}")
            if (expected is not None and len(incoming) != expected) or (
                node.op == "UnionAll" and not incoming
            ):
                raise ValueError(f"Wrong number of inputs for {node.op}")
            if node.op == "Scan":
                columns = tuple(p["columns"])
                for key in p.get("unique_keys", []):
                    if not key or not set(key) <= set(columns) or len(key) != len(set(key)):
                        raise ValueError("Scan unique_keys must name non-null unique column sets")
            elif node.op == "Project":
                columns = tuple(p["fields"])
                for value in p["fields"].values():
                    check_expr(value, incoming[0])
            elif node.op in {"Select", "Distinct"}:
                columns = incoming[0]
                if node.op == "Select":
                    check_expr(p["predicate"], columns)
                elif not set(p["keys"]) <= set(columns):
                    raise ValueError("Unknown Distinct key")
            elif node.op == "Aggregate":
                if p.get("group_by"):
                    raise ValueError("This prototype supports only global array collection")
                check_expr(p["collect"], incoming[0])
                columns = (p["as"],)
            elif node.op in {"SemFilter", "SemExtract", "SemAggregate"}:
                columns = incoming[0]
                if not isinstance(p.get("instruction"), str) or not p.get("fields"):
                    raise ValueError("Semantic nodes require instruction and fields")
                media = p.get("media", {})
                for name in p["fields"]:
                    if name in media:
                        if media[name]["key"] not in columns:
                            raise ValueError("Missing media source key")
                    elif name not in columns:
                        raise ValueError(f"Missing semantic input: {name}")
                if node.op == "SemExtract":
                    schema = p["record_schema"]
                    Draft202012Validator.check_schema(schema)
                    if schema.get("type") != "object":
                        raise ValueError("record_schema must describe an object")
                    columns = (*columns, *schema.get("properties", {}))
                elif node.op == "SemAggregate":
                    schema = p.get("result_schema", {"type": "string"})
                    Draft202012Validator.check_schema(schema)
                    columns = aggregate_columns(schema)
            elif node.op == "UnionAll":
                columns = incoming[0]
                if any(c != columns for c in incoming[1:]):
                    raise ValueError("UnionAll input schemas differ")
            else:
                if node.op != "CrossJoin":
                    if not p.get("keys"):
                        raise ValueError("A join requires explicit equality keys")
                    for left, right in p["keys"]:
                        check_expr(left, incoming[0])
                        check_expr(right, incoming[1])
                columns = incoming[0] if node.op == "SemiJoin" else join_columns(*incoming)
            if len(columns) != len(set(columns)) or any(not isinstance(c, str) or not c for c in columns):
                raise ValueError(f"Invalid or colliding columns at {node_id}")
            schemas[node_id] = tuple(columns)
        return schemas

    def unique_keys(self, node_id):
        node = self.nodes[node_id]
        if node.op == "Scan":
            return [tuple(k) for k in node.params.get("unique_keys", [])]
        if node.op in {"SemFilter", "Select", "Distinct", "SemiJoin"}:
            return self.unique_keys(node.inputs[0])
        if node.op == "Project":
            aliases = {}
            for name, value in node.params["fields"].items():
                if value.op == "field" and len(value.value) == 1:
                    aliases.setdefault(value.value[0], name)
            return [
                tuple(aliases[c] for c in key)
                for key in self.unique_keys(node.inputs[0])
                if all(c in aliases for c in key)
            ]
        return []

    def validate(self):
        if not self.outputs or any(node not in self.nodes for node in self.outputs.values()):
            raise ValueError("Plan must have valid named outputs")
        if any(key != node.id for key, node in self.nodes.items()):
            raise ValueError("Node id does not match its map key")
        self.schemas()
        return self

    def prune(self):
        keep = set(self.outputs.values())
        for node in self.outputs.values():
            keep.update(self.ancestors(node))
        self.nodes = {k: v for k, v in self.nodes.items() if k in keep}
        return self

    def to_dict(self):
        schemas = self.schemas()
        return {
            "version": 1,
            "outputs": self.outputs.copy(),
            "nodes": [
                {
                    "id": n.id,
                    "op": n.op,
                    "inputs": list(n.inputs),
                    "params": encode(n.params),
                    "output_columns": list(schemas[n.id]),
                }
                for n in (self.nodes[i] for i in self.order())
            ],
        }

    @classmethod
    def from_dict(cls, data):
        if data.get("version") != 1:
            raise ValueError("Unsupported plan version")
        plan = cls()
        for node in data["nodes"]:
            params = decode(node["params"])
            columns = node.get("output_columns")
            # JSON objects are unordered. Recover DataFrame column order explicitly,
            # including files written by the canonical/sorted run-record serializer.
            ordered = None
            if columns is not None and node["op"] == "Project":
                ordered = params["fields"]
            elif columns is not None and node["op"] == "SemExtract":
                ordered = params["record_schema"].get("properties", {})
            elif columns is not None and node["op"] == "SemAggregate":
                schema = params.get("result_schema", {})
                if aggregate_is_flat(schema):
                    ordered = schema.get("properties", {})
            if ordered is not None:
                keys = [key for key in columns if key in ordered]
                if set(keys) != set(ordered) or len(columns) != len(set(columns)):
                    raise ValueError("Serialized column order differs from the declared fields")
                values = {key: ordered[key] for key in keys}
                ordered.clear()
                ordered.update(values)
            plan.add(node["id"], node["op"], *node["inputs"], **params)
        plan.outputs = dict(data["outputs"])
        plan.validate()
        schemas = plan.schemas()
        for node in data["nodes"]:
            if "output_columns" in node and tuple(node["output_columns"]) != schemas[node["id"]]:
                raise ValueError(f"Serialized output columns differ at {node['id']}")
        return plan

    def fingerprint(self):
        payload = json.dumps(self.to_dict(), sort_keys=True, ensure_ascii=False, allow_nan=False)
        return hashlib.sha256(payload.encode()).hexdigest()

    def input_fields(self, node_id, input_index=0):
        """Display the fields read by this operator, not the row schema it carries.

        Semantic fields describe model inputs, including virtual media references.
        Predicate operators list their condition fields. Pass-through columns are
        still preserved by schemas()/execution; this method never projects rows.
        """
        node = self.nodes[node_id]
        parent = node.inputs[input_index]
        p = node.params
        if node.op in {"SemFilter", "SemExtract", "SemAggregate"}:
            media = p.get("media", {})
            return tuple(f"{name}({media[name]['key']})" if name in media else name for name in p["fields"])
        if node.op == "Distinct":
            return tuple(p["keys"])
        if node.op in {"CrossJoin", "UnionAll"}:
            return self.schemas()[parent]
        if node.op == "Project":
            expressions = list(p["fields"].values())
        elif node.op == "Select":
            expressions = [p["predicate"]]
        elif node.op == "Aggregate":
            expressions = [p["collect"]]
        elif node.op in {"Join", "LeftJoin", "SemiJoin"}:
            expressions = [pair[input_index] for pair in p["keys"]]
        else:
            raise ValueError(f"Unsupported input field display: {node.op}")
        fields = []

        def visit(value):
            if value.op == "field":
                fields.append(value.describe())
            for arg in value.args:
                visit(arg)

        for value in expressions:
            visit(value)
        return tuple(dict.fromkeys(fields))

    def mermaid(self):
        self.validate()
        ids = {node: f"n{i}" for i, node in enumerate(self.order())}

        def escape(value):
            return html.escape(str(value), quote=True).replace("\n", " ").replace("|", "&#124;")

        lines = ["flowchart TB"]
        for node_id in self.order():
            node = self.nodes[node_id]
            label = f"{escape(node.op)}<br/>{escape(node_id)}"
            lines.append(f'    {ids[node_id]}["{label}"]')
            for index, parent in enumerate(node.inputs):
                columns = ", ".join(escape(c) for c in self.input_fields(node_id, index))
                annotation = f'|"{columns}"|' if columns else ""
                lines.append(f"    {ids[parent]} -->{annotation} {ids[node_id]}")
        return "\n".join(lines)


def join_columns(left, right):
    shared = set(left) & set(right)
    return tuple(
        [f"left__{c}" if c in shared else c for c in left]
        + [f"right__{c}" if c in shared else c for c in right]
    )
