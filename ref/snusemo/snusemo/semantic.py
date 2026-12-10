"""Semantic operators: relational operators whose predicate or function is a natural-language instruction.

As in LOTUS, an instruction names the columns it reads in braces: "{content} mentions Africa".
Each operator follows the same recipe: build prompts from rows, call the LLM with the standard
OpenAI API (`ctx.client.chat.completions.parse`), and turn the answers back into a DataFrame.
Copy one and change it to make your own.
"""
from __future__ import annotations

import json

import pandas as pd
from pydantic import BaseModel

from .core import Context, Op, columns_in
from .llm import parallel


def check_columns(instruction: str, df: pd.DataFrame) -> list[str]:
    columns = columns_in(instruction)
    if not columns:
        raise ValueError(f"the instruction names no column in braces, e.g. '{{content}}': {instruction!r}")
    missing = [c for c in columns if c not in df.columns]
    if missing:
        raise KeyError(f"columns {missing} are not in the table; it has {list(df.columns)}")
    return columns


def plain(instruction: str) -> str:
    """'{content} mentions Africa' -> 'content mentions Africa'"""
    return instruction.format(**{c: c for c in columns_in(instruction)})


def render(row: pd.Series, columns: list[str]) -> str:
    return "\n".join(f"{c}: {row[c]}" for c in columns)


# ---------------------------------------------------------------- sem_filter
class Verdict(BaseModel):
    keep: bool


# The reply format is stated even though `response_format` also sends it: some providers
# (e.g. Groq with Qwen) do not enforce the schema and otherwise often reply in another shape.
FILTER_SYSTEM = ("You judge whether a record satisfies a condition. Use only the record. "
                 'Reply with JSON only: {"keep": true} or {"keep": false}.')


def filter_messages(condition: str, row: pd.Series) -> list[dict]:
    record = render(row, columns_in(condition))
    return [{"role": "system", "content": FILTER_SYSTEM},
            {"role": "user", "content": f"Condition: {plain(condition)}\n\nRecord:\n{record}"}]


class SemFilter(Op):
    """Keep the rows that satisfy a natural-language condition. One LLM call per row."""

    def __init__(self, condition: str):
        self.condition = condition

    def run(self, df, ctx: Context):
        check_columns(self.condition, df)

        def judge(row):
            response = ctx.client.chat.completions.parse(
                model=ctx.model, messages=filter_messages(self.condition, row),
                response_format=Verdict, **ctx.params)
            return response.choices[0].message.parsed

        verdicts = parallel(judge, [row for _, row in df.iterrows()], ctx.workers)
        # A failed call gives None. We drop those rows; the trace counts the failures.
        return df[[v is not None and v.keep for v in verdicts]]


# ---------------------------------------------------------------- sem_agg
AGG_SYSTEM = ("You combine many records into one answer. "
              "Use only the records, and cite each record by its id.")


def agg_messages(instruction: str, df: pd.DataFrame, schema: type[BaseModel] | None = None) -> list[dict]:
    columns = columns_in(instruction)
    body = "\n\n".join(f"[id: {i}]\n{render(row, columns)}" for i, row in df.iterrows())
    system = AGG_SYSTEM
    if schema is not None:  # some providers do not enforce the schema, so we also state it
        system += f" Reply with JSON only, matching this JSON schema: {json.dumps(schema.model_json_schema())}"
    return [{"role": "system", "content": system},
            {"role": "user", "content": f"{plain(instruction)}\n\nRecords:\n{body}"}]


class SemAgg(Op):
    """Combine all rows into a one-row table. One LLM call in total.

    The row has `answer` (text, or an instance of `schema` if given) and `sources`
    (the index values of the input rows, which are the ids the LLM was asked to cite).
    """

    def __init__(self, instruction: str, schema: type[BaseModel] | None = None):
        self.instruction, self.schema = instruction, schema

    def run(self, df, ctx: Context):
        check_columns(self.instruction, df)
        messages = agg_messages(self.instruction, df, self.schema)
        if self.schema is None:
            response = ctx.client.chat.completions.create(model=ctx.model, messages=messages, **ctx.params)
            answer = response.choices[0].message.content
        else:
            response = ctx.client.chat.completions.parse(model=ctx.model, messages=messages,
                                                         response_format=self.schema, **ctx.params)
            answer = response.choices[0].message.parsed
        return pd.DataFrame([{"answer": answer, "sources": list(df.index)}])
