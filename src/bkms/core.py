"""DataFrame -> DataFrame operators and step traces, adapted from ref/snusemo/core.py."""

from __future__ import annotations

import time
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field

import pandas as pd


class Op:
    name: str | None = None

    @property
    def label(self):
        return self.name or type(self).__name__

    def run(self, df, ctx):
        raise NotImplementedError


@dataclass
class Apply(Op):
    fn: Callable
    name: str = "Apply"

    def run(self, df, ctx):
        return self.fn(df)


@dataclass
class Step:
    step_id: int
    name: str
    n_in: int
    n_out: int
    seconds: float
    output: pd.DataFrame


@dataclass
class Context:
    client: object
    source: object
    store: object
    run_id: str
    strategy: str = "image"
    steps: list[Step] = field(default_factory=list)
    step_id: int | None = None
    prompts: object = None

    def map(self, fn, items, prepare=None):
        """Bound in-flight work, preserve input order, and abort on any failure."""
        workers = getattr(getattr(self.client, "config", None), "workers", 1)
        if workers == 1:
            return [fn(item) for item in items]
        iterator = iter(items)
        pending, results = {}, []
        pool = ThreadPoolExecutor(max_workers=workers)

        def submit():
            try:
                item = next(iterator)
            except StopIteration:
                return
            if prepare is not None:
                prepare(item)  # PDF rendering stays on the caller's thread.
            index = len(results)
            results.append(None)
            pending[pool.submit(fn, item)] = index

        try:
            for _ in range(workers):
                submit()
            while pending:
                done, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in done:
                    results[pending.pop(future)] = future.result()
                for _ in done:
                    submit()
            return results
        except BaseException:
            abort = getattr(self.client, "abort", None)
            if abort is not None:
                abort()
            for future in pending:
                future.cancel()
            raise
        finally:
            pool.shutdown(wait=True, cancel_futures=True)

    def run(self, op, df):
        if any(s.name == op.label for s in self.steps):
            raise ValueError(f"Step names must be unique: {op.label}")
        self.step_id = self.store.start_step(self.run_id, op.label, len(df))
        start = time.perf_counter()
        try:
            out = op.run(df.copy(), self)
            if not isinstance(out, pd.DataFrame) or not out.columns.is_unique:
                raise ValueError("Operator must return a DataFrame with unique columns")
        except BaseException as exc:
            self.store.finish_step(
                self.step_id, pd.DataFrame(), time.perf_counter() - start, f"{type(exc).__name__}: {exc}"
            )
            raise
        elapsed = time.perf_counter() - start
        self.store.finish_step(self.step_id, out, elapsed)
        self.steps.append(Step(self.step_id, op.label, len(df), len(out), elapsed, out))
        return out
