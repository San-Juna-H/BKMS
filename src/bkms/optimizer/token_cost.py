"""Local token accounting for explicit prompts and image-sizing assumptions.

No generation or token-count API is called. These profiles are illustrative
patch rules, not an asserted mapping for the project's gpt-6.1-terra model.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from ..prompts import PromptBook, dumps  # noqa: F401 -- public compatibility exports

VISION_SOURCE = "https://developers.openai.com/api/docs/guides/images-vision"
COUNTING_SOURCE = "https://developers.openai.com/api/docs/guides/token-counting"


@dataclass(frozen=True)
class ImageProfile:
    name: str
    patch_budget: int | None
    multiplier: float = 1.2
    max_side: int = 65535

    def count(self, width, height):
        if min(width, height) <= 0 or not all(isinstance(n, int) for n in (width, height)):
            raise ValueError("Positive integer image dimensions required")
        if not math.isfinite(self.multiplier) or self.multiplier <= 0:
            raise ValueError("Positive finite image multiplier required")
        if self.max_side < 1 or (self.patch_budget is not None and self.patch_budget < 1):
            raise ValueError("Positive image limits required")
        scale = min(1, self.max_side / max(width, height))
        w, h = max(1, round(width * scale)), max(1, round(height * scale))
        budget = self.patch_budget
        if budget and math.ceil(w / 32) * math.ceil(h / 32) > budget:
            shrink = math.sqrt(budget * 1024 / (w * h))
            grid_w, grid_h = w * shrink / 32, h * shrink / 32
            align = min(math.floor(v) / v for v in (grid_w, grid_h) if v >= 1)
            resized_w, resized_h = (
                max(1, math.floor(w * shrink * align)),
                max(1, math.floor(h * shrink * align)),
            )
            # Very thin images may hit the minimum one-pixel dimension.
            if math.ceil(resized_w / 32) * math.ceil(resized_h / 32) > budget:
                low, high = 0.0, shrink * align
                for _ in range(64):
                    mid = (low + high) / 2
                    a, b = max(1, math.floor(w * mid)), max(1, math.floor(h * mid))
                    if math.ceil(a / 32) * math.ceil(b / 32) <= budget:
                        low = mid
                    else:
                        high = mid
                resized_w, resized_h = max(1, math.floor(w * low)), max(1, math.floor(h * low))
            w, h = resized_w, resized_h
        patches = math.ceil(w / 32) * math.ceil(h / 32)
        if patches > 30_000:
            raise ValueError("Image exceeds the profile's 30,000-patch limit")
        return {"width": w, "height": h, "patches": patches, "tokens": math.ceil(patches * self.multiplier)}


PROFILES = (
    ImageProfile("patch_original_1.2", None),
    ImageProfile("patch_high2500_1.2", 2500),
)


@dataclass(frozen=True)
class Assumptions:
    reason_tokens: int = 32
    reasoning_tokens: int = 0
    input_overhead: int = 0

    def __post_init__(self):
        if any(
            not isinstance(n, int) or n < 0
            for n in (self.reason_tokens, self.reasoning_tokens, self.input_overhead)
        ):
            raise ValueError("Token allowances must be nonnegative integers")


def reason_slots(value):
    if isinstance(value, dict):
        return sum((key == "reason") + reason_slots(item) for key, item in value.items())
    if isinstance(value, list):
        return sum(reason_slots(item) for item in value)
    return 0


def count_call(call, encoding, images, profile, assumptions):
    """Full-prompt tokenization avoids adding separately tokenized fragments."""
    text = len(encoding.encode(call["prompt"], disallowed_special=()))
    visual = sum(
        profile.count(images[key]["width"], images[key]["height"])["tokens"] for key in call["image_ids"]
    )
    output = len(encoding.encode(dumps(call["sample_output"]), disallowed_special=()))
    output += assumptions.reason_tokens * reason_slots(call["sample_output"])
    return {
        "input_text": text,
        "input_image": visual,
        "input_overhead": assumptions.input_overhead,
        "output_visible": output,
        "output_reasoning": assumptions.reasoning_tokens,
        "total": text + visual + assumptions.input_overhead + output + assumptions.reasoning_tokens,
    }


def weight(call, uncertainty, restriction_retry):
    if not all(math.isfinite(p) and 0 <= p <= 1 for p in (uncertainty, restriction_retry)):
        raise ValueError("Rates must lie in [0, 1]")
    routing = call["weight"]
    if routing["kind"] == "uncertain_subset":
        k, n = routing["size"], routing["conditions"]
        return uncertainty**k * (1 - uncertainty) ** (n - k)
    if routing["kind"] == "restriction_retry":
        return restriction_retry
    if routing["kind"] == "always":
        return 1.0
    raise ValueError(f"Unknown weight kind: {routing['kind']}")


def summarize(calls, counts, uncertainty, restriction_retry):
    weights = [weight(call, uncertainty, restriction_retry) for call in calls]
    totals = (
        {key: sum(w * cost[key] for w, cost in zip(weights, counts)) for key in counts[0]} if counts else {}
    )
    totals["calls"] = sum(weights)
    totals["image_calls"] = sum(w for w, call in zip(weights, calls) if call["image_ids"])
    return totals


def choose(estimates):
    for item in estimates:
        if not math.isfinite(item["total"]) or item["total"] < 0:
            raise ValueError("Expected token totals must be finite and nonnegative")
    feasible = [item for item in estimates if item.get("feasible", True)]
    if not feasible:
        raise ValueError("No executable candidate fits the input limit")
    return min(feasible, key=lambda item: (item["total"], int(item["id"][1:])))["id"]
