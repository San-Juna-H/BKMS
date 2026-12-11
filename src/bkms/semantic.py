"""Filter/Extract/Join/Aggregate with a shared, auditable modality routing policy."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from types import SimpleNamespace

import pandas as pd
from jsonschema import Draft202012Validator

from .codex import PromptLimitError
from .core import Op
from .prompts import PromptBook, aggregate_columns, aggregate_row
from .store import clean, dumps


def obj(properties):
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


def array(items):
    return {"type": "array", "items": items}


def nullable(kind):
    return {"type": [kind, "null"]}


STRING = {"type": "string"}
DECISION = obj({"decision": {"type": "boolean"}, "reason": STRING})
EVIDENCE = obj({"sufficient": {"type": "boolean"}})
ROUTING_POLICY = "documented_operators_v3"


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


def filter_route_reasons(evidence):
    """Only uncertain text filtering needs a second, visual judgment."""
    return ["insufficient_evidence"] if not evidence["sufficient"] else []


def prepare_images(ctx, parts, *, text_only=False):
    """Warm image paths before worker threads; workers only read the cached files."""
    if not text_only:
        for row, fields, key in parts:
            if "page_image" in fields:
                ctx.source.image(row, key)


def request(
    ctx,
    kind,
    instruction,
    schema,
    input_parts,
    input_record,
    *,
    aggregate=False,
    mode_override=None,
    logical_id=None,
    return_response=False,
    routing=(),
    validate_response=None,
):
    if ctx.strategy not in {"text", "image", "cascade"}:
        raise ValueError(f"Unknown strategy: {ctx.strategy}")
    logical_id = logical_id or uuid.uuid4().hex
    visual = any("page_image" in cols for _, cols, _ in input_parts)
    # Strategy controls filtering only. Visual extraction/join starts with the image;
    # joins/aggregation of already extracted records need no original OCR or image.
    mode = "image" if visual and (kind != "filter" or ctx.strategy == "image") else "text"
    mode = mode_override or mode
    wrapper = obj({"answer": schema, "evidence": EVIDENCE})

    book = ctx.prompts or PromptBook()
    node = SimpleNamespace(
        op={
            "filter": "SemFilter",
            "extract": "SemExtract",
            "join": "SemJoin",
            "map": "SemMap",
            "aggregate": "SemAggregate",
        }[kind],
        params={"instruction": instruction, "answer_schema": schema},
    )

    def call(current_mode):
        images = []
        parts = [
            selected(row, cols, ctx.source, key, current_mode, images, allow_null_image=aggregate)
            for row, cols, key in input_parts
        ]
        payload = (
            parts if aggregate else ({"left": parts[0], "right": parts[1]} if kind == "join" else parts[0])
        )
        prompt = book.render(node, payload)
        limit = getattr(getattr(ctx.client, "config", None), "max_input_chars", None)
        if limit is not None and len(prompt) > limit:
            raise PromptLimitError("Prompt exceeds max_input_chars; no silent truncation is allowed")
        response = ctx.client.complete(
            prompt=prompt,
            schema=wrapper,
            images=images,
            step_id=ctx.step_id,
            logical_id=logical_id,
            mode=current_mode,
            input_record=input_record,
        )
        Draft202012Validator(wrapper).validate(response)
        if validate_response is not None:
            validate_response(response)
        return response

    response = call(mode)
    reasons = filter_route_reasons(response["evidence"]) if kind == "filter" and mode == "text" else []
    if (
        kind == "filter"
        and mode == "text"
        and ctx.strategy == "cascade"
        and visual
        and reasons
        and mode_override is None
    ):
        # A new independent call: do not feed the first answer back to the image model.
        response = call("image")
        mode = "image"
    ctx.store.insert(
        "audits",
        {
            "run_id": ctx.run_id,
            "step_id": ctx.step_id,
            "logical_id": logical_id,
            "input_json": dumps(input_record),
            "answer_json": dumps(response["answer"]),
            "reason": response["answer"]["reason"],
            "mode": mode,
            "routing_json": dumps([*routing, *reasons]),
            "evidence_json": dumps(response["evidence"]),
        },
    )
    return response if return_response else response["answer"]


@dataclass
class SemFilter(Op):
    instruction: str
    inputs: list[str]
    name: str = "SemFilter"
    page_key: str = "page_id"

    def run(self, df, ctx):
        def judge(row):
            answer = request(
                ctx,
                "filter",
                self.instruction,
                DECISION,
                [(row, self.inputs, self.page_key)],
                row,
            )
            return row if answer["decision"] else None

        results = ctx.map(
            judge,
            clean(df.to_dict("records")),
            lambda row: prepare_images(
                ctx, [(row, self.inputs, self.page_key)], text_only=ctx.strategy == "text"
            ),
        )
        kept = [row for row in results if row is not None]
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
        schema = obj({"records": array(self.record_schema), "reason": STRING})

        def extract(row):
            answer = request(
                ctx,
                "extract",
                self.instruction,
                schema,
                [(row, self.inputs, self.page_key)],
                row,
            )
            return [{**row, **r} for r in answer["records"]]

        results = ctx.map(
            extract,
            clean(df.to_dict("records")),
            lambda row: prepare_images(ctx, [(row, self.inputs, self.page_key)]),
        )
        output = [row for records in results for row in records]
        return pd.DataFrame(output, columns=[*df.columns, *fields])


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
        left_names = {c: c + "_left" if c in shared else c for c in df.columns}
        right_names = {c: c + "_right" if c in shared else c for c in self.right.columns}
        columns = [*left_names.values(), *right_names.values()]
        if len(set(columns)) != len(columns):
            raise ValueError("Join suffixes collide with existing column names; rename inputs first")

        def parts(pair):
            left, right = pair
            return [
                (left, self.inputs["left"], self.left_page_key),
                (right, self.inputs["right"], self.right_page_key),
            ]

        def join(pair):
            left, right = pair
            answer = request(
                ctx, "join", self.instruction, DECISION, parts(pair), {"left": left, "right": right}
            )
            if answer["decision"]:
                return {
                    **{left_names[k]: v for k, v in left.items()},
                    **{right_names[k]: v for k, v in right.items()},
                }
            return None

        right_rows = clean(self.right.to_dict("records"))
        pairs = ((left, right) for left in clean(df.to_dict("records")) for right in right_rows)
        results = ctx.map(join, pairs, lambda pair: prepare_images(ctx, parts(pair)))
        rows = [row for row in results if row is not None]
        return pd.DataFrame(rows, columns=columns)


@dataclass
class SemMap(Op):
    """Evaluate each row independently, preserving every row and appending its result."""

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

        def evaluate(row):
            answer = request(
                ctx,
                "map",
                self.instruction,
                obj({"result": schema, "reason": STRING}),
                [(row, self.inputs, self.page_key)],
                row,
            )
            return {**row, **aggregate_row(schema, answer)}

        rows = ctx.map(
            evaluate,
            clean(df.to_dict("records")),
            lambda row: prepare_images(ctx, [(row, self.inputs, self.page_key)]),
        )
        return pd.DataFrame(rows, columns=[*df.columns, *fields], dtype=object)


@dataclass
class SemAggregate(Op):
    instruction: str
    inputs: list[str]
    result_schema: dict = None
    name: str = "SemAggregate"
    page_key: str = "page_id"

    def run(self, df, ctx):
        result_schema = STRING if self.result_schema is None else self.result_schema
        rows = clean(df.to_dict("records"))
        answer = request(
            ctx,
            "aggregate",
            self.instruction,
            obj({"result": result_schema, "reason": STRING}),
            [(row, self.inputs, self.page_key) for row in rows],
            rows,
            aggregate=True,
        )
        return pd.DataFrame([aggregate_row(result_schema, answer)], dtype=object)
