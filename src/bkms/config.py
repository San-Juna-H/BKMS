"""Settings shared by single runs and full-document studies."""

import hashlib
import platform
from importlib.metadata import version
from pathlib import Path

from .codex import IMAGE_DETAIL, CodexConfig

DEFAULTS = {
    "database": "data/draft.sqlite",
    "runs_dir": "experiments/runs",
    "pdf": "data/sample.pdf",
    "model": CodexConfig.model,
    "reasoning_effort": CodexConfig.reasoning_effort,
    "image_detail": IMAGE_DETAIL,
    "strategy": "image",
    "task": "use-case",
    "dpi": 300,
    "timeout": float(CodexConfig.timeout),
    "max_calls": 5000,
    "max_input_chars": CodexConfig.max_input_chars,
    "workers": CodexConfig.workers,
    "codex": CodexConfig.executable,
    "document": "docs/Use Case.md",
    "operators": "docs/Semantic Operators.md",
    "variant": "V0",
}

EXECUTION_OPTIONS = (
    "model",
    "reasoning_effort",
    "image_detail",
    "codex",
    "dpi",
    "timeout",
    "max_calls",
    "max_input_chars",
    "workers",
)


def client_config(config):
    return CodexConfig(
        model=config["model"],
        reasoning_effort=config["reasoning_effort"],
        image_detail=config["image_detail"],
        executable=config["codex"],
        timeout=config["timeout"],
        max_calls=config["max_calls"],
        max_input_chars=config["max_input_chars"],
        workers=config.get("workers", DEFAULTS["workers"]),
    )


def environment():
    return {
        "platform": platform.platform(),
        "packages": {p: version(p) for p in ("bkms", "pandas", "pymupdf", "jsonschema")},
    }


def code_hash():
    h = hashlib.sha256()
    root = Path(__file__).parent
    for p in sorted(root.rglob("*")):
        if not p.is_file() or p.suffix not in {".py", ".md"}:
            continue
        h.update(str(p.relative_to(root)).encode())
        h.update(p.read_bytes())
    return h.hexdigest()
