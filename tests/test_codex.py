import json
import subprocess
from pathlib import Path

import pytest

from bkms.codex import CodexClient, CodexConfig, metering
from bkms.semantic import DECISION


def invoke(client, prompt="case=ok"):
    return client.complete(
        prompt=prompt,
        schema=DECISION,
        images=[],
        step_id=None,
        logical_id="request",
        mode="text",
        input_record={"page_id": 10},
    )


def test_fresh_process_isolation_and_exact_usage(store, fake_codex):
    client = CodexClient(CodexConfig(executable=fake_codex, max_calls=2), store, store.test_run)
    assert client.preflight() == "codex-cli fake"
    invoke(client)
    invoke(client)
    calls = store.records("calls")
    commands = [json.loads(c["command_json"]) for c in calls]
    assert calls[0]["thread_id"] != calls[1]["thread_id"]
    workdirs = [cmd[cmd.index("--cd") + 1] for cmd in commands]
    assert workdirs[0] != workdirs[1]
    assert all(not Path(p).exists() for p in workdirs)
    for cmd in commands:
        for flag in ("--no-daemon", "--ephemeral", "--ignore-user-config", "--ignore-rules"):
            assert flag in cmd
        assert "memories.use_memories=false" in cmd
        assert "memories.generate_memories=false" in cmd
        assert "project_doc_max_bytes=0" in cmd
        assert cmd[cmd.index("--model") + 1] == "gpt-6.1-terra"
        assert "resume" not in cmd and "fork" not in cmd
    usage = store.usage(store.test_run)
    assert usage["input_tokens"] == 200
    assert usage["cached_input_tokens"] == 60
    assert usage["total_tokens"] == 240  # cached input is a subset, not extra tokens
    assert usage["unmetered_calls"] == 0
    with pytest.raises(RuntimeError, match="budget exhausted"):
        invoke(client)
    assert store.usage(store.test_run)["calls"] == 2


@pytest.mark.parametrize(
    "case, match",
    [
        ("tool", "isolation"),
        ("bad", "not of type"),
        ("nometer", "token usage"),
        ("exit", "exited 7"),
    ],
)
def test_failed_calls_remain_auditable(case, match, store, fake_codex):
    client = CodexClient(CodexConfig(executable=fake_codex), store, store.test_run)
    with pytest.raises(Exception, match=match):
        invoke(client, f"case={case}")
    row = store.records("calls")[0]
    assert row["status"] == "failed" and row["error"]
    assert row["thread_id"] is not None
    assert row["usage_complete"] == (0 if case in {"exit", "nometer"} else 1)


def test_timeout_stops_process_and_records_partial_events(store, fake_codex):
    client = CodexClient(CodexConfig(executable=fake_codex, timeout=0.2), store, store.test_run)
    with pytest.raises(subprocess.TimeoutExpired):
        invoke(client, "case=timeout")
    row = store.records("calls")[0]
    assert row["status"] == "failed" and row["usage_complete"] == 0
    assert row["input_tokens"] is None
    assert row["thread_id"]


def test_unknown_usage_is_not_zero():
    assert metering([])["input_tokens"] is None
    assert metering([{"type": "turn.completed", "usage": {}}])["usage_complete"] == 0


def test_malformed_stream_keeps_raw_output_and_known_usage(store, fake_codex):
    client = CodexClient(CodexConfig(executable=fake_codex), store, store.test_run)
    with pytest.raises(ValueError):
        invoke(client, "case=malformed")
    row = store.records("calls")[0]
    assert row["status"] == "failed"
    assert "not a JSON event" in row["raw_stdout"]
    assert row["input_tokens"] == 100
