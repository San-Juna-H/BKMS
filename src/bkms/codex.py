"""Fresh, ephemeral Codex exec for every request, with measured CLI token usage."""

from __future__ import annotations

import hashlib
import json
import os
import signal
import subprocess
import tempfile
import time
import uuid
from concurrent.futures import CancelledError
from dataclasses import dataclass
from pathlib import Path
from threading import RLock

from jsonschema import Draft202012Validator

from .store import dumps, now

# Tested with codex-cli 0.159.2. Unknown/removed options must fail, never silently relax isolation.
DISABLED_FEATURES = (
    "memories",
    "external_agent_memory_import",
    "apps",
    "plugins",
    "hooks",
    "shell_tool",
    "shell_snapshot",
    "multi_agent",
    "multi_agent_v2",
    "browser_use",
    "browser_use_external",
    "computer_use",
    "in_app_browser",
    "image_generation",
    "view_image",
    "code_mode_host",
    "code_mode",
    "skill_search",
    "skill_mcp_dependency_install",
    "workspace_dependencies",
    "goals",
    "sleep_tool",
    "tool_suggest",
    "remote_plugin",
    "chronicle",
)
ISOLATION_CONFIG = (
    "memories.use_memories=false",
    "memories.generate_memories=false",
    "project_doc_max_bytes=0",
    "skills.bundled.enabled=false",
    "skills.include_instructions=false",
    'web_search="disabled"',
    'history.persistence="none"',
    "suppress_unstable_features_warning=true",
)
DISABLED_HOST_NOTICE = (
    "Code Mode is unavailable because code-mode host is disabled. Code mode will fail closed; "
    "enable `features.code_mode_host` and install `codex-code-mode-host`."
)


@dataclass(frozen=True)
class CodexConfig:
    model: str = "gpt-6.1-terra"
    reasoning_effort: str = "low"
    executable: str = "codex"
    timeout: float = 180
    max_calls: int = 100
    max_input_chars: int = 300_000
    workers: int = 4


def read_events(stdout, *, strict=True):
    events = []
    for line in stdout.splitlines():
        if line.strip():
            try:
                event = json.loads(line)
                if not isinstance(event, dict):
                    raise TypeError("Codex event must be a JSON object")
                events.append(event)
            except (TypeError, ValueError):
                if strict:
                    raise
    return events


def metering(events):
    turns = [e.get("usage") for e in events if e.get("type") == "turn.completed"]
    fields = ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens")
    result = {k: None for k in fields}
    for field in fields:
        values = [u.get(field) if isinstance(u, dict) else None for u in turns]
        if values and all(isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in values):
            result[field] = sum(values)
    # Exactly one model turn is expected; failed/aborted requests may have unknown usage.
    result["usage_complete"] = int(len(turns) == 1 and all(result[k] is not None for k in fields[:3]))
    return result


class PromptLimitError(ValueError):
    """A request exceeds the input limit before any model call is made."""


class CodexClient:
    def __init__(self, config: CodexConfig, store, run_id=None):
        if not config.model or config.reasoning_effort not in {
            "none",
            "minimal",
            "low",
            "medium",
            "high",
            "xhigh",
        }:
            raise ValueError("Explicit model and a supported reasoning effort are required")
        if config.max_calls < 1 or config.timeout <= 0 or config.max_input_chars < 1:
            raise ValueError("Call, timeout, and input limits must be positive")
        if type(config.workers) is not int or config.workers < 1:
            raise ValueError("workers must be a positive integer")
        self.config, self.store, self.run_id = config, store, run_id
        self.calls = 0
        self._lock = RLock()
        self._processes = set()
        self._cancelled = False

    def abort(self):
        """Stop in-flight CLI process groups and prevent any further launches."""
        with self._lock:
            self._cancelled = True
            for process in self._processes:
                self._kill(process)

    @staticmethod
    def _kill(process):
        if process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def preflight(self):
        version = subprocess.run(
            [self.config.executable, "--version"], capture_output=True, text=True, check=True, timeout=15
        ).stdout.strip()
        help_text = subprocess.run(
            [self.config.executable, "exec", "--help"], capture_output=True, text=True, check=True, timeout=15
        ).stdout
        for flag in ("--ephemeral", "--ignore-user-config", "--ignore-rules", "--output-schema", "--json"):
            if flag not in help_text:
                raise RuntimeError(f"{version} lacks {flag}; update Codex CLI")
        return version

    def command(self, work, schema, output, images):
        c = self.config
        cmd = [
            c.executable,
            "--no-daemon",
            "--ask-for-approval",
            "never",
            "exec",
            "--ignore-user-config",
            "--ignore-rules",
            "--strict-config",
            "--ephemeral",
            "--json",
            "--skip-git-repo-check",
            "--sandbox",
            "read-only",
            "--color",
            "never",
            "--cd",
            str(work),
            "--model",
            c.model,
            "--output-schema",
            str(schema),
            "--output-last-message",
            str(output),
        ]
        for feature in DISABLED_FEATURES:
            cmd += ["--disable", feature]
        cmd += ["--enable", "skip_host_skill_discovery"]
        for setting in (*ISOLATION_CONFIG, f"model_reasoning_effort={json.dumps(c.reasoning_effort)}"):
            cmd += ["-c", setting]
        for path in images:
            cmd += ["--image", str(path)]
        return [*cmd, "-"]

    def complete(self, *, prompt, schema, images, step_id, logical_id, mode, input_record):
        Draft202012Validator.check_schema(schema)
        if len(prompt) > self.config.max_input_chars:
            raise PromptLimitError("Prompt exceeds max_input_chars; no silent truncation is allowed")
        with self._lock:
            if self._cancelled:
                raise CancelledError("Execution was cancelled")
            if self.calls >= self.config.max_calls:
                raise RuntimeError(f"Call budget exhausted ({self.config.max_calls}); run is incomplete")
            self.calls += 1
        call_id, started = uuid.uuid4().hex, time.perf_counter()
        image_meta = [
            {"sha256": hashlib.sha256(Path(p).read_bytes()).hexdigest(), "bytes": Path(p).stat().st_size}
            for p in images
        ]
        with tempfile.TemporaryDirectory(prefix="bkms-call-") as tmp:
            root = Path(tmp)
            work = root / "empty"
            work.mkdir()
            schema_path, output_path = root / "schema.json", root / "answer.json"
            schema_path.write_text(dumps(schema))
            command = self.command(work, schema_path, output_path, images)
            self.store.insert(
                "calls",
                {
                    "call_id": call_id,
                    "run_id": self.run_id,
                    "step_id": step_id,
                    "logical_id": logical_id,
                    "mode": mode,
                    "model": self.config.model,
                    "reasoning_effort": self.config.reasoning_effort,
                    "started_at": now(),
                    "status": "running",
                    "input_json": dumps(input_record),
                    "prompt": prompt,
                    "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
                    "schema_json": dumps(schema),
                    "images_json": dumps(image_meta),
                    "command_json": dumps(command),
                },
            )
            events, stdout, stderr, response = [], "", "", None
            process = None
            try:
                # Do not inherit parent thread/session routing. Authentication stays in the user's CLI home.
                env = {
                    k: v
                    for k, v in os.environ.items()
                    if k
                    not in {
                        "CODEX_THREAD_ID",
                        "CODEX_INTERNAL_ORIGINATOR_OVERRIDE",
                        "CODEX_APP_SERVER_URL",
                        "CODEX_SESSION_ID",
                        "CODEX_PARENT_THREAD_ID",
                    }
                }
                with self._lock:
                    if self._cancelled:
                        raise CancelledError("Execution was cancelled before launch")
                    process = subprocess.Popen(
                        command,
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        cwd=work,
                        env=env,
                        start_new_session=True,
                    )
                    self._processes.add(process)
                try:
                    stdout, stderr = process.communicate(prompt, timeout=self.config.timeout)
                except (subprocess.TimeoutExpired, KeyboardInterrupt):
                    self._kill(process)
                    stdout, stderr = process.communicate()
                    events = read_events(stdout, strict=False)
                    raise
                events = read_events(stdout)
                if process.returncode:
                    raise RuntimeError(f"Codex exited {process.returncode}: {stderr[-1800:]}")
                # Tool use invalidates a closed-input experiment, even if a valid answer follows.
                forbidden = [
                    e
                    for e in events
                    if e.get("item", {}).get("type")
                    not in {
                        None,
                        "agent_message",
                        "reasoning",
                    }
                    and not (
                        e.get("item", {}).get("type") == "error"
                        and e["item"].get("message") == DISABLED_HOST_NOTICE
                    )
                ]
                if forbidden:
                    raise RuntimeError("Unexpected tool/action event: experiment isolation was violated")
                if any(e.get("type") in {"error", "turn.failed"} for e in events):
                    raise RuntimeError("Codex reported an error/failed turn; see stored events")
                if not metering(events)["usage_complete"]:
                    raise RuntimeError(
                        "Missing single-turn token usage; refusing an unmetered successful run"
                    )
                threads = [e["thread_id"] for e in events if e.get("type") == "thread.started"]
                if len(threads) != 1:
                    raise RuntimeError("Expected exactly one fresh thread")
                response = json.loads(output_path.read_text())
                Draft202012Validator(schema).validate(response)
            except BaseException as exc:
                events = read_events(stdout, strict=False)
                self._finish(
                    call_id, started, events, stdout, stderr, response, f"{type(exc).__name__}: {exc}"
                )
                raise
            finally:
                with self._lock:
                    self._processes.discard(process)
            self._finish(call_id, started, events, stdout, stderr, response)
        return response

    def _finish(self, call_id, started, events, stdout, stderr, response, error=None):
        thread = next((e.get("thread_id") for e in events if e.get("type") == "thread.started"), None)
        with self._lock:
            reused = error is None and self.store.has_thread(thread)
            if reused:
                error = "A thread was reused across independent calls"
            self.store.update(
                "calls",
                "call_id",
                call_id,
                status="failed" if error else "completed",
                seconds=time.perf_counter() - started,
                response_json=dumps(response) if response is not None else None,
                events_json=dumps(events),
                raw_stdout=stdout,
                stderr=stderr,
                error=error,
                thread_id=thread,
                **metering(events),
            )
            if reused:
                raise RuntimeError(error)
