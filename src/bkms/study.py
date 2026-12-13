"""Prepare, execute, and compare full-document experiments."""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict
from pathlib import Path

from .codex import IMAGE_DETAIL, CodexClient
from .config import DEFAULTS, EXECUTION_OPTIONS, client_config, code_hash, environment
from .core import Context
from .evaluation import assess_answer, page_assessments, result_answer, score_stages
from .executor import execute_plan
from .optimizer import Plan, candidates
from .optimizer.plan import SEMANTIC_OPS
from .optimizer.rules import VARIANTS, batch_request
from .optimizer.token_cost import PROFILES, Assumptions
from .optimizer.token_plan import compare, load_evidence
from .optimizer.use_case import SEMANTIC_NODES, load_workload, read_case, verify
from .prompts import PromptBook
from .semantic import ROUTING_POLICY
from .source import PageSource, load_pages, sha256_file
from .store import Store, clean, digest, dumps, now, step_rows

ORIGINAL_PLANS = ("V0", "V1", "V2", "V3", "V4")


def write_json(path, data):
    path = Path(path)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(json.dumps(clean(data), ensure_ascii=False, indent=2, allow_nan=False) + "\n")
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def baseline_workload(path, case, args):
    """Use a completed current-code V0 for offline estimation only."""
    store = Store.read(path.parent, path.stem)
    run = store.data["run"]
    config = json.loads(run["config_json"])
    if run["status"] != "completed" or run["code_sha256"] != code_hash():
        raise ValueError("Baseline must be completed with the current code")
    if config.get("variant") != "V0" or config.get("task") != "use-case":
        raise ValueError("Baseline must be a full Use Case V0 run")
    if Plan.from_dict(config["plan"]).fingerprint() != case.plan.fingerprint():
        raise ValueError("Baseline plan differs from the current query")
    if config.get("document_sha256") != case.source_hash:
        raise ValueError("Baseline query document changed")
    for key, expected in environment().items():
        if config.get(key) != expected:
            raise ValueError("Baseline execution environment changed")
    for key in EXECUTION_OPTIONS:
        if config.get(key) != getattr(args, key):
            raise ValueError(f"Baseline setting differs: {key}")
    for key in ("database", "pdf"):
        if Path(config[key]).resolve() != getattr(args, key).resolve():
            raise ValueError(f"Baseline source differs: {key}")
    if config.get("pdf_sha256") != sha256_file(args.pdf):
        raise ValueError("Baseline PDF changed")
    if config.get("operators_sha256") != sha256_file(args.operators):
        raise ValueError("Baseline operator prompts changed")
    pages = [json.loads(row["row_json"]) for row in store.data["inputs"]]
    if run["input_sha256"] != digest(pages):
        raise ValueError("Baseline input records changed")
    filters = {node: [row["page_id"] for row in step_rows(store, node)] for node in ("M", "D", "S")}
    extracted = {}
    for node, parent in (("ME", "M"), ("DE", "D")):
        fields = case.plan.nodes[node].params["record_schema"]["properties"]
        extracted[node] = {page_id: [] for page_id in filters[parent]}
        for row in step_rows(store, node):
            extracted[node][row["page_id"]].append({key: row[key] for key in fields})
    step_rows(store, "G")  # A completed baseline must include final page evaluation.
    return store, {
        "source_sha256": case.source_hash,
        "pages": pages,
        "filter_ids": filters,
        "extracted": extracted,
        "expected_rows": step_rows(store, "U"),
    }


def prepare(args):
    """Freeze plans and prompts. Optional estimates never select a plan."""
    directory = Path(args.directory)
    if directory.exists():
        raise ValueError("Study directory already exists; choose a new directory")
    case = read_case(args.document)
    book = PromptBook(args.operators)
    pages = load_pages(args.database)
    if len(pages) != case.page_count or set(pages.page_no) != set(range(1, case.page_count + 1)):
        raise ValueError("A study must cover the full PDF exactly once")
    source = PageSource(args.pdf, pages, args.dpi)
    try:
        if len(source.document) != case.page_count:
            raise ValueError("PDF page count differs from the Use Case")
        fingerprints = {"pdf_sha256": source.sha256, "database_sha256": sha256_file(args.database)}
    finally:
        source.close()
    variants = candidates(case.plan)
    for variant in variants:
        for node in variant.rewrite.plan.nodes.values():
            if node.params.get("batch_size"):
                node, _ = batch_request(node, pages.head(node.params["batch_size"]).to_dict("records"), book)
            if node.op in SEMANTIC_OPS:
                book.render(
                    node,
                    [] if node.params.get("batch_size") else {},
                    mode="text" if node.params.get("strategy") == "cascade" else "image",
                )
    estimates = None
    if args.baseline_run or args.workload:
        from tiktoken import get_encoding

        workload = (
            baseline_workload(args.baseline_run, case, args)[1]
            if args.baseline_run
            else read_json(args.workload)
        )
        replay_case = load_workload(case, workload)
        verify(replay_case)
        evidence, images, _ = load_evidence(replay_case, args.database, args.pdf, args.dpi)
        assumptions = Assumptions(args.reason_tokens, args.reasoning_tokens, args.input_overhead)
        profiles, _ = compare(
            replay_case,
            book,
            evidence,
            images,
            get_encoding(args.encoding),
            assumptions,
            args.uncertainty,
            max_input_chars=args.max_input_chars,
        )
        profile = next(p for p in profiles if p["profile"]["name"] == args.image_profile)
        estimates = {
            "profile": profile["profile"],
            "encoding": args.encoding,
            "assumptions": asdict(assumptions),
            "uncertainty": args.uncertainty,
            "workload_sha256": digest(workload),
            "model_profile_verified": False,
            "candidates": profile["candidates"],
        }
    config = {
        "database": str(Path(args.database).resolve()),
        "pdf": str(Path(args.pdf).resolve()),
        **{name: getattr(args, name) for name in EXECUTION_OPTIONS},
        "task": DEFAULTS["task"],
    }
    # Validate execution budgets without invoking preflight or a model.
    CodexClient(client_config(config), None)
    query_text = Path(args.document).read_text(encoding="utf-8")
    manifest = {
        "version": 2,
        "created_at": now(),
        "config": config,
        "environment": environment(),
        "code_sha256": code_hash(),
        **fingerprints,
        "input_sha256": digest(clean(pages.to_dict("records"))),
        "snapshots": {
            "query.md": digest(query_text),
            "operators.md": digest(book.text),
        },
        "estimates": estimates,
        "plans": {c.id: c.rewrite.plan.to_dict() for c in variants},
        "rules": {c.id: asdict(c.rules) for c in variants},
        "rewrites": {c.id: {"applied": c.rewrite.applied, "skipped": c.rewrite.skipped} for c in variants},
        "ground_truth": case.documented_answer,
        "page_ground_truth": case.page_answers,
    }
    if args.reuse_study:
        manifest["reuse"] = freeze_previous(args.reuse_study, directory, manifest)
    directory.mkdir(parents=True)
    (directory / "query.md").write_text(query_text, encoding="utf-8")
    (directory / "operators.md").write_text(book.text, encoding="utf-8")
    write_json(directory / "selection.json", manifest)
    write_json(
        directory / "state.json",
        {"status": "prepared", "selection_sha256": digest(manifest), "runs": {}, "reviews": {}},
    )
    print(
        dumps(
            {"status": "prepared", "plans": local_plans(manifest), "model_calls": 0, "directory": directory}
        )
    )
    return manifest


def read_study(directory):
    directory = Path(directory)
    manifest, state = read_json(directory / "selection.json"), read_json(directory / "state.json")
    if manifest.get("version") != 2 or state["selection_sha256"] != digest(manifest):
        raise ValueError("Frozen selection was modified")
    return manifest, state


def freeze_previous(source, directory, manifest):
    """Bind the five original results to their raw runs and the current scoring rules."""
    previous, state = read_study(source)
    if state["status"] != "completed" or tuple(previous["plans"]) != ORIGINAL_PLANS or "reuse" in previous:
        raise ValueError("Expected a completed V0–V4 study")
    for key in (
        "config",
        "environment",
        "pdf_sha256",
        "database_sha256",
        "input_sha256",
        "snapshots",
        "ground_truth",
        "page_ground_truth",
    ):
        if digest(previous[key]) != digest(manifest[key]):
            raise ValueError(f"Previous study differs: {key}")
    for key in ("plans", "rules", "rewrites"):
        if digest(previous[key]) != digest({v: manifest[key][v] for v in ORIGINAL_PLANS}):
            raise ValueError(f"Previous study differs: {key}")
    rows = clean(comparison(source))
    if not all(row["complete_usage"] for row in rows) or rows != read_json(source / "comparison.json"):
        raise ValueError("Prior measurements are incomplete or differ from the saved report")
    return {
        "directory": os.path.relpath(source.resolve(), directory.resolve()),
        "selection_sha256": state["selection_sha256"],
        "code_sha256": previous["code_sha256"],
        "cli_version": state["cli_version"],
        "comparison_sha256": digest(rows),
    }


def previous_rows(directory, manifest):
    if "reuse" not in manifest:
        return []
    reuse = manifest["reuse"]
    rows = read_json(directory / reuse["directory"] / "comparison.json")
    if digest(rows) != reuse["comparison_sha256"]:
        raise ValueError("Prior report changed after selection")
    return rows


def local_plans(manifest):
    reused = ORIGINAL_PLANS if "reuse" in manifest else ()
    return [v for v in manifest["plans"] if v not in reused]


def run_study(args):
    directory = Path(args.directory)
    manifest, state = read_study(directory)
    if state["status"] != "prepared":
        raise ValueError("Each study executes once; create a new study to retry")
    if manifest["code_sha256"] != code_hash() or manifest["environment"] != environment():
        raise ValueError("Code or execution environment changed after selection; prepare a new study")
    for filename, expected in manifest["snapshots"].items():
        if digest((directory / filename).read_text(encoding="utf-8")) != expected:
            raise ValueError(f"Prepared snapshot changed: {filename}")
    config = manifest["config"]
    for key in ("pdf", "database"):
        if sha256_file(config[key]) != manifest[f"{key}_sha256"]:
            raise ValueError(f"{key} changed after selection")
    pages = load_pages(config["database"])
    if digest(clean(pages.to_dict("records"))) != manifest["input_sha256"]:
        raise ValueError("Page rows changed after selection")
    plans = {key: Plan.from_dict(plan) for key, plan in manifest["plans"].items()}
    if tuple(plans) != tuple(VARIANTS):
        raise ValueError("Expected the nine fixed plans")
    book = PromptBook(directory / "operators.md")
    cli_version = CodexClient(client_config(config), None).preflight()
    if previous_rows(directory, manifest) and cli_version != manifest["reuse"]["cli_version"]:
        raise ValueError("CLI version differs from previous study")
    source = PageSource(config["pdf"], pages, config["dpi"])
    try:
        # Atomic one-shot marker also prevents concurrent execution of the same study.
        with (directory / ".started").open("x") as marker:
            marker.write(now())
        state.update(status="running", started_at=now(), cli_version=cli_version)
        write_json(directory / "state.json", state)
        for variant in local_plans(manifest):
            rules = VARIANTS[variant]
            # Give each timed run the same cold image cache.
            source.cache.clear()
            store = Store(directory / "runs")
            run_config = {
                **config,
                **manifest["environment"],
                "variant": variant,
                "strategy": rules.strategy,
                "applied": manifest["rewrites"][variant]["applied"],
                "document": str((directory / "query.md").resolve()),
                "document_sha256": sha256_file(directory / "query.md"),
                "operators_sha256": sha256_file(directory / "operators.md"),
                "pdf_sha256": source.sha256,
                "total_pages_in_db": len(pages),
                "routing_policy": ROUTING_POLICY,
                "selection_sha256": state["selection_sha256"],
                "plan": manifest["plans"][variant],
            }
            run_id = store.start_run(run_config, pages, cli_version, code_hash())
            state["runs"][variant] = run_id
            write_json(directory / "state.json", state)
            print(dumps({"variant": variant, "run_id": run_id}), flush=True)
            try:
                client = CodexClient(client_config(config), store, run_id)
                ctx = Context(client, source, store, run_id, run_config["strategy"], prompts=book)
                result = execute_plan(plans[variant], {"pages": pages}, ctx).outputs["result"]
                write_json(directory / f"{variant}-result.json", clean(result.to_dict("records")))
                store.finish_run(run_id)
            except BaseException as exc:
                store.finish_run(run_id, f"{type(exc).__name__}: {exc}")
                if not isinstance(exc, Exception):
                    raise
        completed = all(
            Store.read(directory / "runs", rid).data["run"]["status"] == "completed"
            for rid in state["runs"].values()
        )
        state.update(status="completed" if completed else "failed", finished_at=now())
        write_json(directory / "state.json", state)
    except BaseException as exc:
        if state["status"] == "running":
            state.update(status="failed", error=f"{type(exc).__name__}: {exc}", finished_at=now())
            write_json(directory / "state.json", state)
        raise
    finally:
        source.close()
    report_study(args)
    if state["status"] != "completed":
        raise RuntimeError("Study incomplete; inspect the persisted runs and report")


def comparison(directory):
    manifest, state = read_study(directory)
    directory = Path(directory)
    rows = previous_rows(directory, manifest)

    for variant in local_plans(manifest):
        run_id = state["runs"].get(variant)
        applied = {change["rule"] for change in manifest["rewrites"][variant]["applied"]}
        row = {
            "plan": variant,
            "variant": variant,
            "rules": {rule: rule in applied for rule in manifest["rules"][variant]},
            "status": "not_run",
            "run_id": run_id,
            "stage_accuracy": {},
            "calls": None,
            "elapsed_seconds": None,
            "total_tokens": None,
            "complete_usage": False,
            "review": "미완료" if manifest.get("ground_truth") else "미평가",
            "review_reason": "실행 미완료",
        }
        if run_id:
            store = Store.read(directory / "runs", run_id)
            run = store.data["run"]
            config = json.loads(run["config_json"])
            if (
                config["variant"] != variant
                or config["selection_sha256"] != state["selection_sha256"]
                or config["plan"] != manifest["plans"][variant]
                or run["cli_version"] != state["cli_version"]
                or any(run[k] != manifest[k] for k in ("input_sha256", "code_sha256"))
            ):
                raise ValueError(f"Run does not match the frozen study: {variant}")
            usage = store.usage(run_id)
            row.update(
                status=usage["status"],
                stage_accuracy=score_stages(store, directory / "query.md"),
                calls=usage["calls"],
                elapsed_seconds=usage["elapsed_seconds"],
                total_tokens=usage["total_tokens"] if not usage["unmetered_calls"] else None,
                complete_usage=(
                    usage["status"] == "completed"
                    and usage["calls"] > 0
                    and usage["unmetered_calls"] == 0
                    and usage["total_tokens"] is not None
                ),
            )
            review = state["reviews"].get(variant)
            if usage["status"] == "completed" and manifest.get("ground_truth"):
                answer = result_answer(store)
                row["review"], row["review_reason"] = assess_answer(answer, manifest["ground_truth"])
                if review and review["answer_sha256"] == digest(answer):
                    row["review"] = review["verdict"]
                    row["review_reason"] = review["note"]
                if manifest.get("page_ground_truth"):
                    row["pages"] = page_assessments(store, manifest["page_ground_truth"])
                    if any(p["review"] == "오답" for p in row["pages"].values()):
                        row["review"], row["review_reason"] = "오답", "페이지별 GT 불일치 또는 범위 오류"
        rows.append(row)
    for row in rows:
        row["savings_pct"] = {}
        row["delta_pp"] = {}
        for stage in SEMANTIC_NODES:
            baseline = rows[0]["stage_accuracy"].get(stage, {})
            current = row["stage_accuracy"].get(stage, {})
            row["delta_pp"][stage] = {
                metric: round(current[metric] - baseline[metric], 2)
                if current.get(metric) is not None and baseline.get(metric) is not None
                else None
                for metric in ("precision_pct", "recall_pct", "accuracy_pct")
            }
        for key in ("calls", "total_tokens", "elapsed_seconds"):
            base = rows[0][key]
            comparable = rows[0]["status"] == row["status"] == "completed" and base and row[key] is not None
            row["savings_pct"][key] = round(100 * (1 - row[key] / base), 2) if comparable else None
    return rows


def report_study(args):
    rows = comparison(args.directory)
    by_id = {row["variant"]: row for row in rows}

    def fmt(value):
        return f"{value:,.2f}" if isinstance(value, float) else str(value) if value is not None else "N/A"

    def interaction(metric):
        paired = (by_id[v] for v in ("V1", "V2", "V3", "V4"))
        measurements = [metric(row) if row["status"] == "completed" else None for row in paired]
        if None in measurements:
            return None
        v1, v2, v3, v4 = measurements
        return round((v4 - v2) - (v3 - v1), 2)

    lines = []
    if "V5" in by_id:
        lines += [
            "# 실행 계획",
            "",
            "| 물리적 최적화 / 논리적 최적화 | 없음 | Filter Fusion | Filter–Extract Fusion |",
            "| --- | --- | --- | --- |",
            "| 없음 | V0 | V5 | V6 |",
            "| Batch | V7 | V1 | V2 |",
            "| Cascade | V8 | V3 | V4 |",
            "",
            "- V5–V8은 규칙 하나만 적용한다. 각 규칙의 단독 효과는 V0와 비교한다.",
            "",
        ]
        if "reuse" in read_study(args.directory)[0]:
            lines += ["- V0–V4는 기존 실측값을 유지하고 V5–V8만 추가로 실행한다.", ""]
    lines += [
        "# 단계별 정밀도와 재현율",
        "",
        "- 검수 전 정밀도(%) / 재현율(%)를 표시한다. G는 불일치 검출 기준이다.",
        "",
        "| 실험 | M | D | S | ME | DE | G |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for row in rows:
        scores = row["stage_accuracy"]
        cells = []
        for stage in SEMANTIC_NODES:
            score = scores.get(stage, {})
            cells.append(" / ".join(fmt(score.get(k)) for k in ("precision_pct", "recall_pct")))
        lines.append(f"| {row['variant']} | " + " | ".join(cells) + " |")
    lines += [
        "",
        "# 실행 비용",
        "",
        "- 각 칸은 측정값과 V0 대비 감소율(%)이다. 미완료 실행은 비교에서 제외한다.",
        "",
        "| 실험 | 상태 | 호출 수 | 총 토큰 | 실행시간(초) | 최종 검수 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for row in rows:
        costs = [
            f"{fmt(row[k])} ({fmt(row['savings_pct'][k])})" if row["status"] == "completed" else "N/A"
            for k in ("calls", "total_tokens", "elapsed_seconds")
        ]
        lines.append(f"| {row['variant']} | {row['status']} | " + " | ".join(costs) + f" | {row['review']} |")
    lines += [
        "",
        "# 조합 실험 V1–V4의 상호작용",
        "",
        "- 각 지표에서 $(V4-V2)-(V3-V1)$을 계산한다. 정밀도와 재현율은 %p 단위다.",
        "",
        "| 지표 | M | D | S | ME | DE | G |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for name, metric in (("정밀도", "precision_pct"), ("재현율", "recall_pct")):
        cells = [
            fmt(interaction(lambda r, k=stage, m=metric: r["stage_accuracy"].get(k, {}).get(m)))
            for stage in SEMANTIC_NODES
        ]
        lines.append(f"| {name} | " + " | ".join(cells) + " |")
    calls, tokens, elapsed = [
        fmt(interaction(lambda row, k=key: row[k])) for key in ("calls", "total_tokens", "elapsed_seconds")
    ]
    lines += ["", f"- 호출 수(회) {calls} · 총 토큰 {tokens} · 실행시간(초) {elapsed}"]
    text = "\n".join([*lines, ""])
    if any(row.get("pages") for row in rows):
        page_lines = [
            "",
            "# 쪽별 검수",
            "",
            "| 계획 | PDF 쪽 | 페이지별 검수 | 근거 |",
            "| --- | --- | --- | --- |",
        ]
        for row in rows:
            for page_id, review in row.get("pages", {}).items():
                page_lines.append(f"| {row['plan']} | {page_id} | {review['review']} | {review['reason']} |")
        text += "\n".join(page_lines) + "\n"
    details = Path(args.directory) / "report-details.md"
    if details.is_file():
        text += "\n" + details.read_text(encoding="utf-8").rstrip() + "\n"
    (Path(args.directory) / "report.md").write_text(text, encoding="utf-8")
    write_json(Path(args.directory) / "comparison.json", rows)
    print(text)
    return rows


def review_study(args):
    directory = Path(args.directory)
    manifest, state = read_study(directory)
    variant = args.plan
    if not args.note.strip() or not manifest.get("ground_truth"):
        raise ValueError(
            "Review requires full GT and a note covering verdict, issues, omissions and citations"
        )
    if variant not in state["runs"]:
        raise ValueError("Plan has not run")
    store = Store.read(directory / "runs", state["runs"][variant])
    if store.data["run"]["status"] != "completed":
        raise ValueError("Cannot mark an incomplete run as reviewed")
    answer = result_answer(store)
    automatic, _ = assess_answer(answer, manifest["ground_truth"])
    if manifest.get("page_ground_truth") and any(
        p["review"] == "오답" for p in page_assessments(store, manifest["page_ground_truth"]).values()
    ):
        automatic = "오답"
    if args.verdict not in {"정답", "오답"} or (args.verdict == "정답" and automatic == "오답"):
        raise ValueError("A definite verdict/citation/schema error cannot be marked correct")
    state["reviews"][variant] = {
        "verdict": args.verdict,
        "note": args.note,
        "reviewed_at": now(),
        "answer_sha256": digest(answer),
    }
    write_json(directory / "state.json", state)
    return report_study(args)


def add_parser(sub):
    parser = sub.add_parser("study", help="Prepare, run, report, or review full-document plans")
    actions = parser.add_subparsers(dest="action", required=True)
    prepare_parser = actions.add_parser("prepare", help="Freeze V0 through V8 without model calls")
    prepare_parser.add_argument(
        "--reuse-study", type=Path, help="Reuse a verified V0–V4 study and execute only V5–V8"
    )
    for name in ("document", "operators", "database", "pdf"):
        prepare_parser.add_argument("--" + name, type=Path, default=Path(DEFAULTS[name]))
    inputs = prepare_parser.add_mutually_exclusive_group()
    inputs.add_argument(
        "--workload", type=Path, help="Full-document intermediate outputs for cost estimation"
    )
    inputs.add_argument(
        "--baseline-run", type=Path, help="Completed V0 JSON for optional offline estimation only"
    )
    for name in EXECUTION_OPTIONS:
        default = DEFAULTS[name]
        choices = [IMAGE_DETAIL] if name == "image_detail" else None
        prepare_parser.add_argument(
            "--" + name.replace("_", "-"), type=type(default), default=default, choices=choices
        )
    prepare_parser.add_argument("--encoding", default="o200k_base")
    prepare_parser.add_argument(
        "--image-profile", choices=[p.name for p in PROFILES], default="patch_high2500_1.2"
    )
    prepare_parser.add_argument("--uncertainty", type=float, default=0.25)
    for name, default in (("reason-tokens", 32), ("reasoning-tokens", 0), ("input-overhead", 0)):
        prepare_parser.add_argument("--" + name, type=int, default=default)
    run_parser = actions.add_parser("run", help="Execute each new frozen plan once")
    report_parser = actions.add_parser("report", help="Report stored usage and answer reviews")
    review_parser = actions.add_parser("review", help="Record human review against all GT fields")
    review_parser.add_argument("--plan", choices=list(VARIANTS), required=True)
    review_parser.add_argument("--verdict", choices=["정답", "오답"], required=True)
    review_parser.add_argument("--note", required=True)
    for command in (prepare_parser, run_parser, report_parser, review_parser):
        command.add_argument(
            "--directory", type=Path, required=True, help="Study directory, e.g. experiments/final"
        )


def dispatch(args):
    return {"prepare": prepare, "run": run_study, "report": report_study, "review": review_study}[
        args.action
    ](args)
