"""Fresh, ephemeral Codex app-server thread for every request, with measured CLI token usage."""

from __future__ import annotations

import hashlib
import json
import os
import signal
import subprocess
import tempfile
import time
import uuid
from concurrent.futures import CancelledError, ThreadPoolExecutor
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
    "features.unified_image_budget=false",
    "memories.use_memories=false",
    "memories.generate_memories=false",
    "project_doc_max_bytes=0",
    "skills.bundled.enabled=false",
    "skills.include_instructions=false",
    'web_search="disabled"',
    'history.persistence="none"',
    "suppress_unstable_features_warning=true",
)
IMAGE_DETAIL = "high"


@dataclass(frozen=True)
class CodexConfig:
    model: str = "gpt-6.1-terra"
    reasoning_effort: str = "low"
    executable: str = "codex"
    timeout: float = 180
    max_calls: int = 100
    max_input_chars: int = 300_000
    workers: int = 4
    image_detail: str = IMAGE_DETAIL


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
        if config.image_detail != IMAGE_DETAIL:
            raise ValueError(f"Experiment images require detail={IMAGE_DETAIL}")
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
        exe = self.config.executable
        version = subprocess.run(
            [exe, "--version"], capture_output=True, text=True, check=True, timeout=15
        ).stdout.strip()
        # Validate the installed protocol without opening a thread or contacting the model.
        with tempfile.TemporaryDirectory(prefix="bkms-protocol-") as directory:
            subprocess.run(
                [exe, "app-server", "generate-json-schema", "--out", directory],
                capture_output=True,
                text=True,
                check=True,
                timeout=15,
            )
            spec = json.loads((Path(directory) / "v2/TurnStartParams.json").read_text())
            definitions = spec["definitions"]
            if self.config.image_detail not in definitions["ImageDetail"]["enum"]:
                raise RuntimeError(f"{version} lacks the requested image detail")
            local = next(
                t for t in definitions["UserInput"]["oneOf"] if t.get("title") == "LocalImageUserInput"
            )
            if (
                "detail" not in local["properties"]
                or not {"effort", "outputSchema"} <= spec["properties"].keys()
            ):
                raise RuntimeError(f"{version} lacks required turn settings")
        return version

    def command(self):
        cmd = [self.config.executable, "--no-daemon", "app-server", "--stdio", "--strict-config"]
        for feature in DISABLED_FEATURES:
            cmd += ["--disable", feature]
        cmd += ["--enable", "skip_host_skill_discovery"]
        for setting in (
            *ISOLATION_CONFIG,
            f"model_reasoning_effort={json.dumps(self.config.reasoning_effort)}",
        ):
            cmd += ["-c", setting]
        return cmd

    def _turn(self, process, work, prompt, schema, images, events, raw):
        """Run one ephemeral JSON-RPC turn, with explicit detail on every attachment."""

        def send(method, params, request_id=None):
            message = {"method": method, "params": params}
            if request_id is not None:
                message["id"] = request_id
            process.stdin.write(dumps(message) + "\n")
            process.stdin.flush()

        send("initialize", {"clientInfo": {"name": "bkms", "version": "0.1.0"}}, 1)
        inputs = [
            {"type": "localImage", "path": str(Path(p).resolve()), "detail": self.config.image_detail}
            for p in images
        ]
        inputs.append({"type": "text", "text": prompt})
        thread_id = turn_id = message = usage = None
        confirmed = False
        for line in process.stdout:
            event = json.loads(line)
            method, params = event.get("method", ""), event.get("params", {})
            # Exclude unrelated account and machine notifications from experiment artifacts.
            if method.startswith(("account/", "remoteControl/")):
                continue
            raw.append(line)
            if "error" in event or method == "error":
                raise RuntimeError(f"Codex request failed: {event.get('error', params)}")
            if "id" in event and method:
                raise RuntimeError(f"Unexpected Codex server request: {method}")
            if event.get("id") == 1:
                send("initialized", {})
                send(
                    "thread/start",
                    {
                        "model": self.config.model,
                        "ephemeral": True,
                        "cwd": str(work),
                        "sandbox": "read-only",
                        "approvalPolicy": "never",
                    },
                    2,
                )
            elif event.get("id") == 2:
                result = event["result"]
                if (
                    thread_id is not None
                    or not result["thread"]["ephemeral"]
                    or result["model"] != self.config.model
                    or result["reasoningEffort"] != self.config.reasoning_effort
                    or result["sandbox"]["type"] != "readOnly"
                    or result["approvalPolicy"] != "never"
                    or result.get("instructionSources")
                ):
                    raise RuntimeError("Codex thread settings differ from the experiment")
                thread_id = result["thread"]["id"]
                events.append({"type": "thread.started", "thread_id": thread_id})
                send(
                    "turn/start",
                    {
                        "threadId": thread_id,
                        "input": inputs,
                        "model": self.config.model,
                        "effort": self.config.reasoning_effort,
                        "outputSchema": schema,
                    },
                    3,
                )
            elif event.get("id") == 3:
                turn_id = event["result"]["turn"]["id"]
            elif method in ("item/started", "item/completed", "turn/completed", "thread/tokenUsage/updated"):
                if params["threadId"] != thread_id or params.get("turnId", turn_id) != turn_id:
                    raise RuntimeError("Unexpected Codex thread or turn")
                if method.startswith("item/"):
                    item = params["item"]
                    kind = item["type"]
                    if kind not in {"userMessage", "agentMessage", "reasoning"}:
                        raise RuntimeError(f"Unexpected tool/action: {kind}")
                    if kind == "userMessage":
                        received = [v for v in item["content"] if v["type"] != "text"]
                        if received != inputs[:-1]:
                            raise RuntimeError("Codex changed the requested image attachments or detail")
                        confirmed = True
                    elif method == "item/completed" and kind == "agentMessage":
                        message = item["text"]
                elif method == "thread/tokenUsage/updated":
                    # Updates are cumulative for this fresh thread. Never add snapshots together.
                    usage = params["tokenUsage"]["total"]
                else:
                    turn = params["turn"]
                    if turn["id"] != turn_id or turn["status"] != "completed" or turn.get("error"):
                        raise RuntimeError(f"Codex turn failed: {turn.get('error')}")
                    if not confirmed or not message:
                        raise RuntimeError("Missing input confirmation or final message")
                    if not usage:
                        raise RuntimeError("Missing single-turn token usage")
                    events.append(
                        {
                            "type": "turn.completed",
                            "usage": {
                                "input_tokens": usage["inputTokens"],
                                "cached_input_tokens": usage["cachedInputTokens"],
                                "output_tokens": usage["outputTokens"],
                                "reasoning_output_tokens": usage["reasoningOutputTokens"],
                            },
                        }
                    )
                    return json.loads(message)
        raise RuntimeError("Codex exited without completing the turn")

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
            {
                "sha256": hashlib.sha256(Path(p).read_bytes()).hexdigest(),
                "bytes": Path(p).stat().st_size,
                "detail": self.config.image_detail,
            }
            for p in images
        ]
        with tempfile.TemporaryDirectory(prefix="bkms-call-") as tmp:
            root = Path(tmp)
            work = root / "empty"
            work.mkdir()
            command = self.command()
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
                    "image_detail": self.config.image_detail if images else None,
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
            events, raw, response = [], [], None
            stderr_path = root / "stderr"
            try:
                # app-server lacks exec's --ignore-user-config. Use a private home with
                # only the CLI login linked; never copy credentials into run records.
                home = root / "codex"
                home.mkdir(mode=0o700)
                login = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve() / "auth.json"
                if login.is_file():
                    (home / "auth.json").symlink_to(login)
                env = dict(os.environ, CODEX_HOME=str(home))
                for key in (
                    "CODEX_THREAD_ID",
                    "CODEX_INTERNAL_ORIGINATOR_OVERRIDE",
                    "CODEX_APP_SERVER_URL",
                    "CODEX_SESSION_ID",
                    "CODEX_PARENT_THREAD_ID",
                ):
                    env.pop(key, None)
                with self._lock, stderr_path.open("w") as err:
                    if self._cancelled:
                        raise CancelledError("Execution was cancelled before launch")
                    process = subprocess.Popen(
                        command,
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                        stderr=err,
                        text=True,
                        cwd=work,
                        env=env,
                        start_new_session=True,
                    )
                    self._processes.add(process)
                try:
                    with ThreadPoolExecutor(max_workers=1) as reader:
                        future = reader.submit(self._turn, process, work, prompt, schema, images, events, raw)
                        try:
                            response = future.result(timeout=self.config.timeout)
                            process.stdin.close()
                            process.wait(timeout=5)
                        except TimeoutError as exc:
                            self._kill(process)
                            raise subprocess.TimeoutExpired(command, self.config.timeout) from exc
                        except BaseException:
                            self._kill(process)
                            raise
                finally:
                    self._kill(process)
                    process.wait()
                    process.stdout.close()
                    if not process.stdin.closed:
                        process.stdin.close()
                    with self._lock:
                        self._processes.discard(process)
                if process.returncode:
                    raise RuntimeError(
                        f"Codex exited {process.returncode}: {stderr_path.read_text()[-1800:]}"
                    )
                if not metering(events)["usage_complete"]:
                    raise RuntimeError("Invalid single-turn token usage")
                Draft202012Validator(schema).validate(response)
            except BaseException as exc:
                if not stderr_path.exists():
                    stderr_path.touch()
                self._finish(
                    call_id,
                    started,
                    events,
                    "".join(raw),
                    stderr_path.read_text(),
                    response,
                    f"{type(exc).__name__}: {exc}",
                )
                raise
            self._finish(call_id, started, events, "".join(raw), stderr_path.read_text(), response)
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
