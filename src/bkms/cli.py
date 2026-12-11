from __future__ import annotations

import argparse
import hashlib
import json
import platform
import sys
import tomllib
from dataclasses import asdict
from importlib.metadata import version
from pathlib import Path

from .codex import CodexClient, CodexConfig
from .core import Context
from .executor import execute_plan
from .optimizer import candidates
from .optimizer.use_case import build_plan
from .prompts import PromptBook
from .semantic import ROUTING_POLICY
from .source import PageSource, load_pages
from .store import Store, dumps

DEFAULTS = {
    "database": "data/draft.sqlite",
    "runs_dir": "experiments/runs",
    "pdf": "data/sample.pdf",
    "model": "gpt-6.1-terra",
    "reasoning_effort": "low",
    "strategy": "image",
    "task": "use-case",
    "dpi": 300,
    "timeout": 180,
    "max_calls": 5000,
    "max_input_chars": 300000,
    "workers": 4,
    "codex": "codex",
    "document": "docs/Use Case.md",
    "operators": "docs/Semantic Operators.md",
    "variant": "V0",
}


def parse_pages(value):
    if not value:
        return None
    values = set()
    for part in value.split(","):
        bounds = part.strip().split("-")
        if len(bounds) > 2:
            raise ValueError("Pages must be like 91-94,172")
        start, end = int(bounds[0]), int(bounds[-1])
        if start < 1 or end < start:
            raise ValueError("Invalid 1-based page range")
        values.update(range(start, end + 1))
    return sorted(values)


def code_hash():
    h = hashlib.sha256()
    root = Path(__file__).parent
    for p in sorted(root.rglob("*")):
        if not p.is_file() or p.suffix not in {".py", ".md"}:
            continue
        h.update(str(p.relative_to(root)).encode())
        h.update(p.read_bytes())
    return h.hexdigest()


def run(args):
    config = dict(DEFAULTS)
    loaded = {}
    if args.config:
        loaded = tomllib.loads(Path(args.config).read_text())
        unknown = set(loaded) - (set(DEFAULTS) | {"pages"})
        if unknown:
            raise ValueError(f"Unknown experiment settings: {sorted(unknown)}")
        config.update(loaded)
    for key in (*DEFAULTS, "pages"):
        value = getattr(args, key, None)
        if value is not None:
            config[key] = value
    if config["task"] != "use-case" or config["strategy"] not in {"text", "image", "cascade"}:
        raise ValueError("Invalid task or strategy")
    if config["variant"] not in {f"V{i}" for i in range(8)}:
        raise ValueError("Variant must be V0 through V7")
    book = PromptBook(config["operators"])
    plan = candidates(build_plan(Path(config["document"]).read_text()))[int(config["variant"][1])]
    strategy = "cascade" if plan.rules.cascade else "image"
    if (getattr(args, "strategy", None) is not None or "strategy" in loaded) and config[
        "strategy"
    ] != strategy:
        raise ValueError("Use Case strategy conflicts with the selected variant")
    config.update(
        plan=plan.rewrite.plan.to_dict(),
        applied=plan.rewrite.applied,
        strategy=strategy,
        document_sha256=hashlib.sha256(Path(config["document"]).read_bytes()).hexdigest(),
    )
    config["operators_sha256"] = hashlib.sha256(book.text.encode()).hexdigest()
    for key in ("database", "pdf", "runs_dir"):
        config[key] = str(Path(config[key]).resolve())
    all_pages = load_pages(config["database"])
    selected = parse_pages(config.get("pages"))
    if selected:
        missing = set(selected) - set(all_pages.page_no)
        if missing:
            raise ValueError(f"Unknown page numbers: {sorted(missing)}")
        pages = all_pages[all_pages.page_no.isin(selected)].copy()
    else:
        pages = all_pages
    c = CodexConfig(
        config["model"],
        config["reasoning_effort"],
        config["codex"],
        config["timeout"],
        config["max_calls"],
        config["max_input_chars"],
        config["workers"],
    )
    # No data mutation before preflight and source verification succeed.
    client = CodexClient(c, None)
    cli_version = client.preflight()
    source = PageSource(config["pdf"], pages, config["dpi"])
    store = Store(Path(config["runs_dir"]))
    config.update(
        routing_policy=ROUTING_POLICY,
        pdf_sha256=source.sha256,
        selected_page_nos=pages.page_no.tolist(),
        total_pages_in_db=len(all_pages),
        platform=platform.platform(),
        packages={p: version(p) for p in ("bkms", "pandas", "pymupdf", "jsonschema")},
        cli_config=asdict(c),
    )
    run_id = store.start_run(config, pages, cli_version, code_hash())
    client.store, client.run_id = store, run_id
    print(f"run_id={run_id}", flush=True)
    try:
        ctx = Context(client, source, store, run_id, config["strategy"], prompts=book)
        result = execute_plan(plan.rewrite.plan, {"pages": pages}, ctx).outputs["result"]
        store.finish_run(run_id)
        print(dumps({"run_id": run_id, "output": result.to_dict("records"), "usage": store.usage(run_id)}))
    except BaseException as exc:
        store.finish_run(run_id, f"{type(exc).__name__}: {exc}")
        print(dumps({"run_id": run_id, "usage": store.usage(run_id), "error": str(exc)}), file=sys.stderr)
        raise
    finally:
        source.close()


def report(args):
    directory = Path(args.runs_dir or DEFAULTS["runs_dir"])
    if args.run_id:
        stores = [Store.read(directory, args.run_id)]
    else:
        stores = [Store.read(directory, p.stem) for p in directory.glob("*.json")]
        stores.sort(key=lambda s: s.data["run"]["started_at"], reverse=True)
        stores = stores[:30]
    print(dumps([s.usage(s.data["run"]["run_id"]) for s in stores]))
    if args.run_id:
        store = stores[0]
        steps = sorted(store.records("steps"), key=lambda r: r["step_id"])
        print(dumps({"steps": steps}))
        last = steps[-1]["step_id"] if steps else None
        rows = sorted(store.records("rows"), key=lambda r: r["row_no"])
        print(dumps({"last_step_rows": [json.loads(r["row_json"]) for r in rows if r["step_id"] == last]}))


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="BKMS: page queries with fresh Codex CLI sessions and JSON run records"
    )
    sub = parser.add_subparsers(dest="command", required=True)
    runner = sub.add_parser("run")
    runner.add_argument("--config", help="TOML file; paths are relative to the current working directory")
    for key in ("database", "runs_dir", "pdf", "model", "codex", "document", "operators"):
        runner.add_argument("--" + key.replace("_", "-"))
    runner.add_argument("--reasoning-effort", choices=["none", "minimal", "low", "medium", "high", "xhigh"])
    runner.add_argument(
        "--strategy",
        choices=["text", "image", "cascade"],
        help="Page filtering strategy only; visual extraction/join always uses images",
    )
    runner.add_argument("--task", choices=["use-case"])
    runner.add_argument(
        "--variant",
        choices=[f"V{i}" for i in range(8)],
        help="Use Case DAG variant (default V0); its rules determine filtering strategy",
    )
    runner.add_argument("--pages", help="1-based PDF page numbers, e.g. 91-94,172 (omitted = all DB pages)")
    for key in ("dpi", "max_calls", "max_input_chars"):
        runner.add_argument("--" + key.replace("_", "-"), type=int)
    runner.add_argument("--workers", type=int, help="Concurrent independent model calls (default 4)")
    runner.add_argument("--timeout", type=float)
    reporter = sub.add_parser("report")
    reporter.add_argument("--runs-dir")
    reporter.add_argument("--run-id")
    from .study import add_parser, dispatch

    add_parser(sub)
    args = parser.parse_args(argv)
    try:
        {"run": run, "report": report, "study": dispatch}[args.command](args)
    except KeyboardInterrupt:
        raise SystemExit(130)
    except Exception as exc:  # noqa: BLE001 -- CLI boundary; run() has already persisted failure details.
        parser.exit(1, f"{type(exc).__name__}: {exc}\n")


if __name__ == "__main__":
    main()
