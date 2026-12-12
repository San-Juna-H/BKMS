"""Exercise Codex JSON-RPC without a CLI, credentials or model calls."""

import io
import json
import unittest
from pathlib import Path
from types import SimpleNamespace

from bkms.codex import CodexClient, CodexConfig, metering


def transcript(images, detail="high", effort="low"):
    yield {"id": 1, "result": {}}
    yield {
        "id": 2,
        "result": {
            "thread": {"id": "t", "ephemeral": True},
            "model": "fixture",
            "reasoningEffort": effort,
            "sandbox": {"type": "readOnly"},
            "approvalPolicy": "never",
        },
    }
    yield {"id": 3, "result": {"turn": {"id": "u"}}}
    ids = {"threadId": "t", "turnId": "u"}
    content = [{"type": "localImage", "path": str(p), "detail": detail} for p in images]
    content.append({"type": "text", "text": "test"})
    for item in ({"type": "userMessage", "content": content}, {"type": "agentMessage", "text": "{}"}):
        yield {"method": "item/completed", "params": {**ids, "item": item}}
    for tokens in (3, 10):
        total = {
            "inputTokens": tokens,
            "cachedInputTokens": 1,
            "outputTokens": 2,
            "reasoningOutputTokens": 1,
        }
        yield {"method": "thread/tokenUsage/updated", "params": {**ids, "tokenUsage": {"total": total}}}
    yield {
        "method": "turn/completed",
        "params": {"threadId": "t", "turn": {"id": "u", "status": "completed"}},
    }


class ExplicitSettingsTest(unittest.TestCase):
    def turn(self, count, **overrides):
        client = CodexClient(CodexConfig(model="fixture", reasoning_effort="low", image_detail="high"), None)
        paths = [Path(f"page-{i}.png").resolve() for i in range(count)]
        lines = "".join(json.dumps(m) + "\n" for m in transcript(paths, **overrides))
        process = SimpleNamespace(stdin=io.StringIO(), stdout=io.StringIO(lines))
        events = []
        schema = {"type": "object"}
        result = client._turn(process, Path.cwd(), "test", schema, paths, events, [])
        self.assertEqual(result, {})
        self.assertEqual(metering(events)["input_tokens"], 10)
        self.assertIn("features.unified_image_budget=false", client.command())
        requests = [json.loads(line) for line in process.stdin.getvalue().splitlines()]
        (turn,) = [r["params"] for r in requests if r["method"] == "turn/start"]
        self.assertEqual(turn["effort"], "low")
        self.assertEqual(turn["outputSchema"], schema)
        self.assertEqual(
            turn["input"],
            [{"type": "localImage", "path": str(p), "detail": "high"} for p in paths]
            + [{"type": "text", "text": "test"}],
        )

    def test_text_single_image_and_batch(self):
        for count in (0, 1, 5):
            with self.subTest(count=count):
                self.turn(count)

    def test_reject_unexpected_settings(self):
        with self.assertRaises(ValueError):
            CodexClient(CodexConfig(image_detail="auto"), None)
        with self.assertRaisesRegex(RuntimeError, "detail"):
            self.turn(1, detail=None)
        with self.assertRaisesRegex(RuntimeError, "thread settings"):
            self.turn(1, effort="medium")
