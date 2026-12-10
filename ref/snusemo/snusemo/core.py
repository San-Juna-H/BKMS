"""Context, operators, and the pipeline runner. A table is a pandas DataFrame."""
from __future__ import annotations

import time
from dataclasses import dataclass, field, replace
from string import Formatter
from typing import Any

import pandas as pd


@dataclass
class Context:
    """What operators may use.

    client   an OpenAI-compatible client (snusemo.LLM, or plain openai.OpenAI)
    model    the model name passed to every LLM call
    workers  how many LLM calls an operator may run at once
    params   extra arguments for every LLM call, e.g. {"temperature": 0}
    """
    client: Any = None
    model: str = ""
    workers: int = 4
    params: dict = field(default_factory=lambda: {"temperature": 0})


def columns_in(instruction: str) -> list[str]:
    """The columns an instruction refers to: "{title} is about {topic}" -> ["title", "topic"]."""
    names = [name for _, name, _, _ in Formatter().parse(instruction) if name]
    return list(dict.fromkeys(names))


class Op:
    """A pipeline step: DataFrame in, DataFrame out."""
    name: str | None = None

    def run(self, df: pd.DataFrame, ctx: Context) -> pd.DataFrame:
        raise NotImplementedError

    @property
    def label(self) -> str:
        return self.name or type(self).__name__


@dataclass
class Step:
    name: str
    n_in: int
    n_out: int
    seconds: float
    usage: Any
    output: pd.DataFrame


@dataclass
class Result:
    steps: list[Step]

    @property
    def output(self) -> pd.DataFrame:
        return self.steps[-1].output

    @property
    def seconds(self) -> float:
        return sum(s.seconds for s in self.steps)

    def summary(self) -> pd.DataFrame:
        """One row per step: rows in and out, time, and LLM cost."""
        return pd.DataFrame([{
            "step": s.name, "in": s.n_in, "out": s.n_out, "sec": round(s.seconds, 2),
            "calls": s.usage.calls if s.usage else 0,
            "cache_hits": s.usage.cache_hits if s.usage else 0,
            "failures": s.usage.failures if s.usage else 0,
            "tokens": (s.usage.prompt_tokens + s.usage.completion_tokens) if s.usage else 0,
        } for s in self.steps])


class Pipeline:
    def __init__(self, ops: list[Op]):
        self.ops = ops

    def run(self, df: pd.DataFrame, ctx: Context) -> Result:
        """Run each op on the previous op's output, recording a trace of every step."""
        steps = []
        counter = getattr(ctx.client, "usage", None)  # plain openai.OpenAI has none
        for op in self.ops:
            before = replace(counter) if counter else None
            start = time.perf_counter()
            out = op.run(df, ctx)
            elapsed = time.perf_counter() - start
            usage = counter - before if counter else None
            steps.append(Step(op.label, len(df), len(out), elapsed, usage, out))
            df = out
        return Result(steps)
