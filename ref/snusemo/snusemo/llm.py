"""LLM client: the official `openai.OpenAI`, plus what bulk processing needs.

`snusemo.LLM` is a subclass of `openai.OpenAI`. It takes the same arguments, has the same methods
(`client.chat.completions.create` / `.parse`), and returns the same objects. It adds three keyword
arguments and one attribute:

    rpm      requests per minute: requests start at least 60/rpm seconds apart (free-tier quotas)
    cache    path to a SQLite file: identical requests are answered from it (off by default)
    usage    calls, cache hits, failures, and tokens so far

Retries on 429, timeouts, and server errors are the SDK's own (`max_retries`, with backoff).
Any code written for `openai.OpenAI` works with `snusemo.LLM`, and the other way around.
"""
from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from functools import cached_property

import openai
from openai.resources.chat import Chat, Completions
from openai.types.chat import ChatCompletion, ParsedChatCompletion
from pydantic import BaseModel

log = logging.getLogger("snusemo")

GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"
GROQ_BASE_URL = "https://api.groq.com/openai/v1"
OLLAMA_BASE_URL = "http://localhost:11434/v1"


@dataclass
class Usage:
    calls: int = 0           # requests answered by the model
    cache_hits: int = 0      # answered from the cache: no tokens, no quota
    failures: int = 0        # requests that raised (after the SDK's retries)
    prompt_tokens: int = 0
    completion_tokens: int = 0

    def __sub__(self, other: "Usage") -> "Usage":
        a, b = asdict(self), asdict(other)
        return Usage(**{k: a[k] - b[k] for k in a})


class _Completions(Completions):
    def create(self, **kwargs):
        return self._client._call("create", super().create, kwargs)

    def parse(self, **kwargs):
        return self._client._call("parse", super().parse, kwargs)


class _Chat(Chat):
    @cached_property
    def completions(self) -> _Completions:
        return _Completions(self._client)


class LLM(openai.OpenAI):
    """openai.OpenAI with a rate limit, an optional cache, and usage counting."""

    def __init__(self, *, rpm: float | None = None, cache: str | None = None, **kwargs):
        super().__init__(**kwargs)
        self.usage = Usage()
        self._interval = 60.0 / rpm if rpm else 0.0
        self._next_slot = 0.0
        self._lock = threading.Lock()
        self._cache = sqlite3.connect(cache, check_same_thread=False) if cache else None
        if self._cache:
            self._cache.execute("CREATE TABLE IF NOT EXISTS c (k TEXT PRIMARY KEY, v TEXT)")

    @cached_property
    def chat(self) -> _Chat:
        return _Chat(self)

    def _wait_for_slot(self):
        with self._lock:
            now = time.monotonic()
            slot = max(now, self._next_slot)
            self._next_slot = slot + self._interval
        if slot > now:
            time.sleep(slot - now)

    def _count(self, **deltas):
        with self._lock:
            for name, delta in deltas.items():
                setattr(self.usage, name, getattr(self.usage, name) + delta)

    def _call(self, kind, method, kwargs):
        key = self._cache_key(kind, kwargs) if self._cache else None
        if key:
            with self._lock:
                row = self._cache.execute("SELECT v FROM c WHERE k=?", (key,)).fetchone()
            if row:
                self._count(cache_hits=1)
                cls = ParsedChatCompletion[kwargs["response_format"]] if kind == "parse" else ChatCompletion
                data = json.loads(row[0])
                data.pop("service_tier", None)  # e.g. Groq's "on_demand" is not in the SDK's list of values
                return cls.model_validate(data)
        self._wait_for_slot()
        try:
            response = method(**kwargs)
        except Exception:
            self._count(failures=1)
            raise
        u = response.usage
        self._count(calls=1, prompt_tokens=u.prompt_tokens if u else 0,
                    completion_tokens=u.completion_tokens if u else 0)
        if key:
            with self._lock:
                self._cache.execute("INSERT OR REPLACE INTO c VALUES (?,?)",
                                    (key, response.model_dump_json(warnings=False)))
                self._cache.commit()
        return response

    @staticmethod
    def _cache_key(kind, kwargs):
        fmt = kwargs.get("response_format")
        if isinstance(fmt, type) and issubclass(fmt, BaseModel):
            fmt = fmt.model_json_schema()
        raw = json.dumps([kind, {**kwargs, "response_format": fmt}], sort_keys=True, default=str,
                         ensure_ascii=False)
        return hashlib.sha256(raw.encode()).hexdigest()


FATAL = (401, 402, 403, 404)  # bad key, no credit, no permission, unknown model: retrying is pointless


def parallel(fn, items, workers: int = 4) -> list:
    """[fn(x) for x in items], run `workers` at a time, keeping order.

    If fn fails for one item, its result is None and the others are unaffected. Errors that would
    fail for every item (FATAL statuses) are raised instead.
    """
    def one(item):
        try:
            return fn(item)
        except openai.APIStatusError as e:
            if e.status_code in FATAL:
                raise
            log.warning("call failed (%s %s): %s", e.status_code, type(e).__name__, str(e.message)[:500])
            return None
        except Exception as e:
            log.warning("call failed (%s): %s", type(e).__name__, str(e)[:500])
            return None

    with ThreadPoolExecutor(workers) as pool:
        return list(pool.map(one, items))
