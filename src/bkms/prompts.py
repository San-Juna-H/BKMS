"""Shared documented prompts for execution and local cost estimates."""

import json
import re
from pathlib import Path


def dumps(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def payload_for_rows(node, values):
    """The estimator and the executor must assign the same batch-local row IDs."""
    if node.params.get("row_batch"):
        return [{"row_id": i, "input": value} for i, value in enumerate(values, 1)]
    if node.op == "SemAggregate" or node.params.get("batch_size"):
        return values
    return values[0]


def aggregate_is_flat(schema):
    """Flatten closed object results only when the evidence column cannot collide."""
    return (
        isinstance(schema, dict)
        and schema.get("type") == "object"
        and schema.get("additionalProperties") is False
        and "reason" not in schema.get("properties", {})
    )


def aggregate_columns(schema):
    if aggregate_is_flat(schema):
        return (*schema.get("properties", {}), "reason")
    return ("result", "reason")


def aggregate_row(schema, answer):
    columns = aggregate_columns(schema)
    if not aggregate_is_flat(schema):
        return {"result": answer["result"], "reason": answer["reason"]}
    return {
        **{key: answer["result"].get(key) for key in columns if key != "reason"},
        "reason": answer["reason"],
    }


class PromptBook:
    """Read current operator prompts and answer-schema templates from Markdown."""

    def __init__(self, path=None):
        path = Path(path) if path is not None else Path("docs/Semantic Operators.md")
        self.text = path.read_text(encoding="utf-8")
        self.template = self.block("## 전체 Prompt")
        self.common = self.block("## 공통 Prompt")

    def block(self, heading, text=None):
        source = self.text if text is None else text
        marker = heading + "\n"
        if source.count(marker) != 1:
            raise ValueError(f"Expected one prompt heading: {heading}")
        section = source.split(marker, 1)[1]
        # Stop at the next heading outside a fenced code block.
        match = re.search(r"```(?:text|json)\s*\n(.*?)```", section, re.DOTALL)
        if match is None:
            raise ValueError(f"Missing prompt block: {heading}")
        return match[1].rstrip()

    def operator_section(self, name):
        marker = f"# {name}\n"
        if self.text.count(marker) != 1:
            raise ValueError(f"Unknown semantic operator: {name}")
        return self.text.split(marker, 1)[1].split("\n# Sem", 1)[0]

    def answer_schema(self, node):
        if "answer_schema" in node.params:
            return node.params["answer_schema"]
        schema = self.block("## 출력 Schema Prompt", self.operator_section(node.op))
        for key in ("record_schema", "result_schema"):
            if "{" + key + "}" in schema:
                schema = schema.replace("{" + key + "}", dumps(node.params.get(key, {"type": "string"})))
        result = json.loads(schema)
        if node.params.get("filter_extract"):
            result["properties"] = {"decision": {"type": "boolean"}, **result["properties"]}
            result["required"].insert(0, "decision")
        return result

    def render(self, node, payload, *, mode=None):
        p = node.params
        if p.get("batch_size") and not p.get("row_batch"):
            operator = self.block("### Batch 판정 Prompt")
        elif p.get("classification"):
            operator = self.block("### 통합 분류 Prompt")
        else:
            operator = self.block("## Operator Prompt", self.operator_section(node.op))
            if p.get("filter_extract"):
                operator += "\n" + self.block("### Filter–Extract Fusion 추가 지시문")
            if p.get("row_batch"):
                operator = self.block("### 행 단위 Batch Prompt") + "\n" + operator
        if mode == "text" and p.get("strategy") == "cascade":
            operator += "\n" + self.block("### Cascade OCR Prompt")
        return self.template.format(
            common_prompt=self.common,
            operator_prompt=operator,
            answer_schema=json.dumps(self.answer_schema(node), ensure_ascii=False, indent=2),
            instruction=node.params["instruction"],
            input_json=dumps(payload),
        )
