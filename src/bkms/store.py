"""Execution records stored as one JSON file per run."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import tempfile
import uuid
from datetime import UTC, datetime
from functools import wraps
from pathlib import Path
from threading import RLock

import pandas as pd


def clean(value):
    if isinstance(value, dict):
        return {str(k): clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [clean(v) for v in value]
    if value is None or value is pd.NA or value is pd.NaT:
        return None
    if hasattr(value, "item"):
        return clean(value.item())
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, Path):
        return str(value)
    return value


def dumps(value):
    return json.dumps(clean(value), ensure_ascii=False, sort_keys=True, allow_nan=False)


def digest(value):
    return hashlib.sha256(dumps(value).encode()).hexdigest()


def now():
    return datetime.now(UTC).isoformat()


def run_path(directory, run_id):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", run_id):
        raise ValueError("Invalid run_id")
    return Path(directory) / f"{run_id}.json"


def locked(method):
    @wraps(method)
    def call(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)

    return call


class Store:
    def __init__(self, directory: Path):
        self._lock = RLock()
        self.directory = Path(directory)
        self.data = {
            "format_version": 1,
            "run": None,
            **{name: [] for name in ("inputs", "steps", "rows", "calls", "audits")},
        }

    @classmethod
    def read(cls, directory, run_id):
        store = cls(directory)
        path = run_path(directory, run_id)
        if not path.is_file():
            raise ValueError(f"Unknown run: {run_id}")
        store.data = json.loads(path.read_text(encoding="utf-8"))
        if store.data.get("format_version") != 1 or store.data["run"]["run_id"] != run_id:
            raise ValueError(f"Invalid run file: {path}")
        return store

    @locked
    def save(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        destination = run_path(self.directory, self.data["run"]["run_id"])
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.directory, prefix=".run-", suffix=".tmp", delete=False
            ) as stream:
                temporary = Path(stream.name)
                stream.write(dumps(self.data) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(destination)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def records(self, collection):
        if collection == "runs":
            return [self.data["run"]] if self.data["run"] is not None else []
        return self.data[collection]

    @locked
    def insert(self, collection, values):
        records = self.records(collection)
        row = clean(values)
        key = {"steps": "step_id", "audits": "audit_id"}.get(collection)
        if key:
            row[key] = max((r[key] for r in records), default=0) + 1
        if collection == "calls":
            row = {"usage_complete": 0, **row}
        records.append(row)
        self.save()
        return row.get(key) if key else None

    @locked
    def update(self, collection, key, value, **fields):
        row = next((r for r in self.records(collection) if r[key] == value), None)
        if row is None:
            raise ValueError(f"Unknown {key}: {value}")
        row.update(clean(fields))
        self.save()

    @locked
    def start_run(self, config, pages, cli_version, code_sha256):
        if self.data["run"] is not None:
            raise ValueError("Use a new Store for each run")
        run_id = uuid.uuid4().hex
        records = clean(pages.to_dict("records"))
        self.data["run"] = {
            "run_id": run_id,
            "started_at": now(),
            "finished_at": None,
            "status": "running",
            "model": config["model"],
            "reasoning_effort": config["reasoning_effort"],
            "strategy": config["strategy"],
            "task": config["task"],
            "config_json": dumps(config),
            "input_sha256": digest(records),
            "code_sha256": code_sha256,
            "cli_version": cli_version,
            "error": None,
        }
        self.data["inputs"] = [
            {"run_id": run_id, "page_id": r["page_id"], "row_json": dumps(r)} for r in records
        ]
        self.save()
        return run_id

    def finish_run(self, run_id, error=None):
        self.update(
            "runs",
            "run_id",
            run_id,
            finished_at=now(),
            status="failed" if error else "completed",
            error=error,
        )

    def start_step(self, run_id, name, n_in):
        return self.insert(
            "steps",
            {
                "run_id": run_id,
                "name": name,
                "n_in": n_in,
                "status": "running",
                "n_out": None,
                "seconds": None,
                "columns_json": None,
                "error": None,
            },
        )

    @locked
    def finish_step(self, step_id, df, seconds, error=None):
        self.data["rows"].extend(
            {"step_id": step_id, "row_no": n, "row_json": dumps(row)}
            for n, row in enumerate(df.to_dict("records"))
        )
        self.update(
            "steps",
            "step_id",
            step_id,
            status="failed" if error else "completed",
            n_out=len(df),
            seconds=seconds,
            columns_json=dumps(list(df.columns)),
            error=error,
        )

    @locked
    def audits(self, step_id):
        return [r for r in self.data["audits"] if r["step_id"] == step_id]

    @locked
    def has_thread(self, thread_id):
        if any(c.get("thread_id") == thread_id for c in self.data["calls"]):
            return True
        for path in self.directory.glob("*.json"):
            if path.stem == self.data["run"]["run_id"]:
                continue
            previous = self.read(self.directory, path.stem)
            if any(c.get("thread_id") == thread_id for c in previous.data["calls"]):
                return True
        return False

    @locked
    def usage(self, run_id):
        run = self.data["run"]
        if run is None or run["run_id"] != run_id:
            raise ValueError(f"Unknown run: {run_id}")
        calls = self.data["calls"]

        def known_sum(values):
            known = [v for v in values if v is not None]
            return sum(known) if known else None

        result = {
            k: run[k]
            for k in ("run_id", "started_at", "status", "model", "reasoning_effort", "strategy", "task")
        }
        result.update(
            calls=len(calls),
            failed_calls=sum(c["status"] == "failed" for c in calls),
            image_calls=sum(c["mode"] == "image" for c in calls),
            unmetered_calls=sum(not c.get("usage_complete", 0) for c in calls),
        )
        for key in ("input_tokens", "cached_input_tokens", "output_tokens"):
            result[key] = known_sum(c.get(key) for c in calls)
        result["total_tokens"] = known_sum(
            c["input_tokens"] + c["output_tokens"]
            for c in calls
            if c.get("input_tokens") is not None and c.get("output_tokens") is not None
        )
        result["model_seconds"] = known_sum(c.get("seconds") for c in calls)
        return result
