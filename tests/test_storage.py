import hashlib
import json
import sqlite3
from argparse import Namespace

import pandas as pd
import pymupdf
import pytest

from bkms.cli import report, run
from bkms.preprocessing.store import open_database
from bkms.store import Store


def test_json_records_survive_reload_and_keep_partial_usage(store):
    run_id = store.test_run
    step_id = store.start_step(run_id, "result", 1)
    store.finish_step(step_id, pd.DataFrame([{"value": pd.NA}]), 0.2)
    for call_id, status, inputs, outputs in [("1", "completed", 100, 20), ("2", "failed", None, None)]:
        store.insert(
            "calls",
            {
                "call_id": call_id,
                "mode": "text",
                "status": status,
                "input_tokens": inputs,
                "output_tokens": outputs,
                "usage_complete": int(inputs is not None),
            },
        )
    store.finish_run(run_id, "second call failed")
    loaded = Store.read(store.directory, run_id)
    assert loaded.data["run"]["status"] == "failed"
    assert json.loads(loaded.records("rows")[0]["row_json"]) == {"value": None}
    assert loaded.usage(run_id)["total_tokens"] == 120
    assert loaded.usage(run_id)["unmetered_calls"] == 1
    assert loaded.usage(run_id)["cached_input_tokens"] is None
    assert not list(store.directory.glob("*.tmp"))
    with pytest.raises(ValueError, match="Invalid run_id"):
        Store.read(store.directory, "../outside")


def test_thread_reuse_is_detected_across_run_files(store, pages):
    store.insert("calls", {"call_id": "call", "thread_id": "same-thread"})
    other = Store(store.directory)
    other.start_run(
        {"model": "test", "reasoning_effort": "low", "strategy": "text", "task": "test"},
        pages,
        "fake",
        "code",
    )
    assert other.has_thread("same-thread")
    assert not other.has_thread("new-thread")


def test_run_and_report_leave_page_database_unchanged(tmp_path, fake_codex, capsys):
    database, pdf = tmp_path / "pages.sqlite", tmp_path / "sample.pdf"
    document = pymupdf.open()
    document.new_page()
    document.save(pdf)
    document.close()
    conn = open_database(database, pdf, 1)
    conn.close()
    original = hashlib.sha256(database.read_bytes()).hexdigest()
    directory = tmp_path / "runs"
    # The documented DAG with no candidates still filters three times and aggregates once.
    run(
        Namespace(
            config=None,
            database=str(database),
            pdf=str(pdf),
            runs_dir=str(directory),
            codex=fake_codex,
            task="use-case",
            variant="V0",
            pages="1",
            dpi=72,
        )
    )
    lines = capsys.readouterr().out.splitlines()
    run_id = lines[0].split("=", 1)[1]
    assert json.loads(lines[-1])["usage"]["calls"] == 4
    assert json.loads(lines[-1])["output"][0]["판정"] == "확인 불가"
    report(Namespace(runs_dir=directory, run_id=run_id))
    assert json.loads(capsys.readouterr().out.splitlines()[0])[0]["calls"] == 4
    assert hashlib.sha256(database.read_bytes()).hexdigest() == original
    with sqlite3.connect(database) as conn:
        assert conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view')").fetchall() == [
            ("pages",)
        ]
