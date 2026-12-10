"""Ordinary operators: no LLM involved. Semantic operators are in semantic.py."""
from __future__ import annotations

from typing import Callable

import pandas as pd

from .core import Context, Op


class Apply(Op):
    """An ordinary Python step (select rows, sort, dedup, join, ...): DataFrame in, DataFrame out."""

    def __init__(self, fn: Callable[[pd.DataFrame], pd.DataFrame], name: str | None = None):
        self.fn, self.name = fn, name or getattr(fn, "__name__", "Apply")

    def run(self, df, ctx: Context):
        return self.fn(df)
