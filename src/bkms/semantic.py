"""Filter/Extract/Join/Aggregate with a shared, auditable modality routing policy."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from itertools import batched

import pandas as pd
from jsonschema import Draft202012Validator

from .codex import PromptLimitError
from .core import Op
from .optimizer.plan import Node, input_specs
from .optimizer.rules import BATCH_SIZE, batch_request, subset_classifier
from .prompts import PromptBook, aggregate_columns, aggregate_row, payload_for_rows
from .store import clean, dumps


def obj(properties):
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


STRING = {"type": "string"}
EVIDENCE = obj({"sufficient": {"type": "boolean"}})
ROUTING_POLICY = "all_semantic_operators_v2"


def selected(row, columns, source, page_key, mode, images, *, allow_null_image=False):
    out = {}
    for col in columns:
        if col != "page_image":
            if col not in row:
                raise KeyError(f"Missing input column: {col}")
            out[col] = row[col]
            continue
        if allow_null_image and page_key in row and clean(row[page_key]) is None:
            continue
        page = source.page(row, page_key)
        identity = {"page_id": page["page_id"], "page_no": page["page_no"]}
        if mode == "text":
            out["page_text"] = {**identity, "text": page["page_text"] or "", "ocr_status": page["ocr_status"]}
        else:
            path = source.image(row, page_key)
            if path not in images:
                images.append(path)
            out[col] = {**identity, "attachment": images.index(path) + 1}
    return clean(out)


def uncertain(evidence):
    return not evidence["sufficient"]


def join_pairs(left, right):
    return ({"left": a, "right": b} for a in left for b in right)


def parts_for(node, rows):
    specs = input_specs(node)
    for row in rows:
        for side, fields, media in specs:
            yield (row[side] if side else row, fields, media.get("page_image", {}).get("key", "page_id"))


def check_extraction(node, answer):
    if node.params.get("filter_extract") and not answer["decision"] and answer["records"]:
        raise ValueError("A rejected input cannot produce extraction records")


@dataclass
class ImageRetry:
    row: dict
    evaluate: Callable[[], tuple[list[dict], bool]]


class SemanticRunner:
    """Shared by direct DataFrame operators and the DAG executor."""

    def __init__(self, ctx):
        self.ctx = ctx
        self.book = ctx.prompts or PromptBook()

    def call(self, node, rows, *, mode=None, logical_id=None, routing=(), validate=None):
        ctx = self.ctx
        p = node.params
        aggregate = node.op == "SemAggregate"
        strategy = p.get("strategy", "image")
        if strategy not in {"image", "text", "batch", "cascade"}:
            raise ValueError(f"Unknown strategy: {strategy}")
        parts = list(parts_for(node, rows))
        visual = any(
            "page_image" in fields and (not aggregate or row[key] is not None) for row, fields, key in parts
        )
        initial = mode or ("image" if visual and strategy in {"image", "batch"} else "text")
        logical_id = logical_id or uuid.uuid4().hex
        input_record = rows if aggregate or p.get("batch_size") else rows[0]
        wrapper = obj({"answer": self.book.answer_schema(node), "evidence": EVIDENCE})

        def invoke(current):
            images = []
            values = [
                selected(row, fields, ctx.source, key, current, images, allow_null_image=aggregate)
                for row, fields, key in parts
            ]
            if node.op == "SemJoin":
                values = [{"left": a, "right": b} for a, b in batched(values, 2)]
            payload = payload_for_rows(node, values)
            prompt = self.book.render(node, payload, mode=current)
            limit = getattr(getattr(ctx.client, "config", None), "max_input_chars", None)
            if limit is not None and len(prompt) > limit:
                raise PromptLimitError("Prompt exceeds max_input_chars; no silent truncation is allowed")
            response = ctx.client.complete(
                prompt=prompt,
                schema=wrapper,
                images=images,
                step_id=ctx.step_id,
                logical_id=logical_id,
                mode=current,
                input_record=input_record,
            )
            Draft202012Validator(wrapper).validate(response)
            if validate:
                validate(response)
            elif p.get("filter_extract"):
                check_extraction(node, response["answer"])
            return response

        response = invoke(initial)
        current = initial
        # Only audit the final response. The raw record retains both model calls.
        if strategy == "cascade" and mode is None and visual and uncertain(response["evidence"]):
            if not aggregate:
                return None
            current = "image"
            routing = (*routing, "insufficient_evidence")
            response = invoke(current)

        def audit(source, reply):
            ctx.store.insert(
                "audits",
                {
                    "run_id": ctx.run_id,
                    "step_id": ctx.step_id,
                    "logical_id": logical_id,
                    "input_json": dumps(source),
                    "answer_json": dumps(reply["answer"]),
                    "reason": reply["answer"]["reason"],
                    "mode": current,
                    "routing_json": dumps(routing),
                    "evidence_json": dumps(reply["evidence"]),
                },
            )

        if p.get("row_batch"):
            # Keep one logical audit per input (including rejected and empty results).
            for item in response["answer"]["items"]:
                audit(rows[item["row_id"] - 1], item)
        else:
            audit(input_record, response)
        return response

    def classify(self, node, row):
        spec = node.params["classification"]
        names = spec["fields"]
        logical_id = uuid.uuid4().hex

        def call(target, mode, routing=()):
            expected = [c["predicate_id"] for c in target.params["classification"]["conditions"]]

            def validate(response):
                actual = [r[names["predicate_id"]] for r in response["answer"]["records"]]
                if sorted(actual) != sorted(expected):
                    raise ValueError("Classification must return each predicate exactly once")

            return self.call(
                target, [row], mode=mode, logical_id=logical_id, routing=routing, validate=validate
            )

        visual = "page_image" in node.params["fields"]
        strategy = node.params.get("strategy", "image")
        mode = "image" if visual and strategy == "image" else "text"
        initial = call(node, mode)
        records = {r[names["predicate_id"]]: r for r in initial["answer"]["records"]}
        conditions = spec["conditions"]
        pending = [
            i for i, c in enumerate(conditions) if uncertain(records[c["predicate_id"]][names["evidence"]])
        ]
        # If the outer evidence is inconsistent, conservatively recheck all conditions.
        if not pending and uncertain(initial["evidence"]):
            pending = list(range(len(conditions)))

        def finish(final):
            ordered = [records[c["predicate_id"]] for c in conditions]
            missing = uncertain(final["evidence"]) or any(uncertain(r[names["evidence"]]) for r in ordered)
            return [{**row, **r} for r in ordered], missing

        def retry():
            final = call(subset_classifier(node, pending), "image", ("uncertain_conditions",))
            records.update({r[names["predicate_id"]]: r for r in final["answer"]["records"]})
            return finish(final)

        if pending and visual and strategy == "cascade":
            return ImageRetry(row, retry)
        return finish(initial)

    def batch(self, node, rows):
        wire, expected = batch_request(node, rows, self.book)
        if not wire.params.get("row_batch"):
            return self.page_batch(node, rows, wire, expected)
        items = {}

        def validate(response):
            for item in response["answer"]["items"]:
                key = item["row_id"]
                if key in items:
                    raise ValueError(f"Repeated batch row {key}")
                check_extraction(node, item["answer"])
                items[key] = item
            if items.keys() != set(expected):
                raise ValueError("Expected one result per batch row")

        response = self.call(wire, rows, validate=validate)
        output = []
        missing = uncertain(response["evidence"])
        for key, row in zip(expected, rows, strict=True):
            values, incomplete = self.expand(node, row, items[key])
            output.extend(values)
            missing |= incomplete
        return output, missing

    def page_batch(self, node, rows, wire, expected):
        by_key = {}

        def validate(response):
            for record in response["answer"]["records"]:
                key = record["page_id"], record["predicate_id"]
                if key in by_key:
                    raise ValueError(f"Repeated batch decision {key}")
                by_key[key] = record
            if by_key.keys() != set(expected):
                raise ValueError("Expected one batch decision for every page and predicate")

        response = self.call(wire, rows, mode="image", validate=validate)
        spec = node.params.get("classification")
        page_key = node.params["media"]["page_image"]["key"]
        original = {row[page_key]: row for row in rows}
        output = []
        # The wire order is unconstrained. Restore page order and then condition order.
        for pair in expected:
            record = by_key[pair]
            row = original[pair[0]]
            if spec:
                columns = {field: record[key] for key, field in spec["fields"].items()}
                output.append({**row, **columns})
            elif record["decision"]:
                output.append(row)
        missing = uncertain(response["evidence"]) or any(uncertain(r["evidence"]) for r in by_key.values())
        return output, missing

    @staticmethod
    def expand(node, row, response):
        answer = response["answer"]
        missing = uncertain(response["evidence"])
        if node.op in {"SemFilter", "SemJoin"}:
            return ([row] if answer["decision"] else []), missing
        if node.op == "SemMap":
            output = aggregate_row(node.params.get("result_schema", STRING), answer)
            return [{**row, **output}], missing
        records = answer["records"]
        return [{**row, **r} for r in records], missing or any(bool(r.get("missing")) for r in records)

    def semantic(self, node, rows):
        p = node.params
        if node.op == "SemAggregate":
            response = self.call(node, rows)
            output = aggregate_row(p.get("result_schema", STRING), response["answer"])
            return [output], uncertain(response["evidence"])

        def evaluate(row):
            if p.get("classification"):
                return self.classify(node, row)
            logical_id = uuid.uuid4().hex
            result = self.call(node, [row], logical_id=logical_id)
            if result is not None:
                return self.expand(node, row, result)

            def retry():
                response = self.call(
                    node, [row], mode="image", logical_id=logical_id, routing=("insufficient_evidence",)
                )
                return self.expand(node, row, response)

            return ImageRetry(row, retry)

        def prepare(group):
            # PyMuPDF must render on the caller's thread. Only attach selected images.
            if p.get("strategy") != "text":
                for row, fields, key in parts_for(node, group):
                    if "page_image" in fields:
                        self.ctx.source.image(row, key)

        if p.get("batch_size"):
            groups = batched(rows, p["batch_size"])
            results = self.ctx.map(lambda group: self.batch(node, list(group)), groups, prepare)
        elif p.get("strategy") == "cascade":
            # Do not rasterize every page before the OCR pass. Only pending rows
            # need main-thread rendering, even with multiple inference workers.
            results = self.ctx.map(evaluate, rows)
            pending = [i for i, result in enumerate(results) if isinstance(result, ImageRetry)]
            if pending:
                retries = self.ctx.map(
                    lambda i: results[i].evaluate(), pending, lambda i: prepare([results[i].row])
                )
                for i, value in zip(pending, retries, strict=True):
                    results[i] = value
        else:
            results = self.ctx.map(evaluate, rows, lambda row: prepare([row]))
        return [row for output, _ in results for row in output], any(missing for _, missing in results)


def run_rows(op, ctx, rows, **params):
    strategy = ctx.strategy
    if strategy == "cascade" and "page_image" not in (
        op.inputs["left"] + op.inputs["right"] if isinstance(op, SemJoin) else op.inputs
    ):
        strategy = "text"
    if strategy == "batch":
        if isinstance(op, SemAggregate):
            strategy = "image"
        else:
            params.update(batch_size=BATCH_SIZE, row_batch=True)
    if isinstance(op, SemJoin):
        media = {side: {"page_image": {"key": getattr(op, side + "_page_key")}} for side in ("left", "right")}
    else:
        media = {"page_image": {"key": op.page_key}}
    node = Node(
        op.name,
        type(op).__name__,
        params=dict(strategy=strategy, instruction=op.instruction, fields=op.inputs, media=media, **params),
    )
    return SemanticRunner(ctx).semantic(node, rows)[0]


@dataclass
class SemFilter(Op):
    instruction: str
    inputs: list[str]
    name: str = "SemFilter"
    page_key: str = "page_id"

    def run(self, df, ctx):
        kept = run_rows(self, ctx, clean(df.to_dict("records")))
        return pd.DataFrame(kept, columns=df.columns)


@dataclass
class SemExtract(Op):
    instruction: str
    record_schema: dict
    inputs: list[str]
    name: str = "SemExtract"
    page_key: str = "page_id"

    def run(self, df, ctx):
        fields = list(self.record_schema["properties"])
        overlap = set(fields) & set(df.columns)
        if overlap:
            raise ValueError(f"Extract would overwrite input columns: {sorted(overlap)}")
        rows = run_rows(self, ctx, clean(df.to_dict("records")), record_schema=self.record_schema)
        return pd.DataFrame(rows, columns=[*df.columns, *fields])


@dataclass
class SemJoin(Op):
    right: pd.DataFrame
    instruction: str
    inputs: dict[str, list[str]]
    name: str = "SemJoin"
    left_page_key: str = "page_id"
    right_page_key: str = "page_id"

    def run(self, df, ctx):
        shared = set(df.columns) & set(self.right.columns)
        columns = [k + "_left" if k in shared else k for k in df.columns] + [
            k + "_right" if k in shared else k for k in self.right.columns
        ]
        if len(set(columns)) != len(columns):
            raise ValueError("Join suffixes collide with existing column names; rename inputs first")
        pairs = join_pairs(clean(df.to_dict("records")), clean(self.right.to_dict("records")))
        kept = run_rows(self, ctx, pairs)
        return pd.DataFrame([[*r["left"].values(), *r["right"].values()] for r in kept], columns=columns)


@dataclass
class SemMap(Op):
    instruction: str
    inputs: list[str]
    result_schema: dict = None
    name: str = "SemMap"
    page_key: str = "page_id"

    def run(self, df, ctx):
        schema = STRING if self.result_schema is None else self.result_schema
        fields = aggregate_columns(schema)
        if set(fields) & set(df.columns):
            raise ValueError("Map would overwrite input columns")
        rows = run_rows(self, ctx, clean(df.to_dict("records")), result_schema=schema)
        return pd.DataFrame(rows, columns=[*df.columns, *fields], dtype=object)


@dataclass
class SemAggregate(Op):
    instruction: str
    inputs: list[str]
    result_schema: dict = None
    name: str = "SemAggregate"
    page_key: str = "page_id"

    def run(self, df, ctx):
        schema = STRING if self.result_schema is None else self.result_schema
        rows = run_rows(self, ctx, clean(df.to_dict("records")), result_schema=schema)
        return pd.DataFrame(rows, dtype=object)
