"""Shared documented prompts for execution and local cost estimates."""

import json
import re
from pathlib import Path


def dumps(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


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
        return json.loads(schema)

    def render(self, node, payload):
        return self.template.format(
            common_prompt=self.common,
            operator_prompt=self.block("## Operator Prompt", self.operator_section(node.op)),
            answer_schema=json.dumps(self.answer_schema(node), ensure_ascii=False, indent=2),
            instruction=node.params["instruction"],
            input_json=dumps(payload),
        )
