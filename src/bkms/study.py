"""Prepare, explicitly execute, and review the documented V0/AUTO comparison."""

from __future__ import annotations

import json
import platform
import shutil
import tempfile
import unicodedata
from dataclasses import asdict
from importlib.metadata import version
from pathlib import Path

from .codex import CodexClient, CodexConfig
from .core import Context
from .executor import execute_plan
from .optimizer import Plan, candidates
from .optimizer.token_cost import PROFILES, Assumptions, choose
from .optimizer.token_plan import compare, load_evidence
from .optimizer.use_case import load_workload, read_case, verify
from .prompts import PromptBook
from .source import PageSource, load_pages, sha256_file
from .store import Store, clean, digest, dumps, now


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


def environment():
    return {
        "platform": platform.platform(),
        "packages": {p: version(p) for p in ("bkms", "pandas", "pymupdf", "jsonschema")},
    }


def step_rows(store, name):
    matches = [step for step in store.data["steps"] if step["name"] == name]
    if len(matches) != 1 or matches[0]["status"] != "completed":
        raise ValueError(f"Expected one completed {name} step")
    return [
        json.loads(row["row_json"])
        for row in sorted(store.data["rows"], key=lambda row: row["row_no"])
        if row["step_id"] == matches[0]["step_id"]
    ]


def baseline_workload(path, case, args):
    """Use a completed current-code V0 as both baseline and cost-estimation input."""
    from .cli import code_hash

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
    for key in (
        "model",
        "reasoning_effort",
        "dpi",
        "workers",
        "timeout",
        "max_calls",
        "max_input_chars",
        "codex",
    ):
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
    """Freeze a choice before execution. No CLI process, rendering, or generation."""
    from tiktoken import get_encoding

    from .cli import code_hash

    directory = Path(args.directory)
    if directory.exists():
        raise ValueError("Study directory already exists; use a new experiment_id")
    case = read_case(args.document)
    baseline = None
    if args.baseline_run:
        baseline, workload = baseline_workload(args.baseline_run, case, args)
        workload_text = json.dumps(workload, ensure_ascii=False, indent=2) + "\n"
    else:
        workload_text = Path(args.workload).read_text(encoding="utf-8")
        workload = json.loads(workload_text)
    case = load_workload(case, workload)
    verify(case)
    pages = load_pages(args.database)
    if len(pages) != case.page_count or set(pages.page_no) != set(range(1, case.page_count + 1)):
        raise ValueError("A study must cover the full PDF exactly once")
    if set(pages.page_id) != {r["page_id"] for r in case.pages}:
        raise ValueError("Workload and database page IDs differ")
    evidence, images, fingerprints = load_evidence(case, args.database, args.pdf, args.dpi)
    book = PromptBook(args.operators)
    assumptions = Assumptions(args.reason_tokens, args.reasoning_tokens, args.input_overhead)
    profiles, _ = compare(
        case,
        book,
        evidence,
        images,
        get_encoding(args.encoding),
        assumptions,
        args.uncertainty,
        args.restriction_retry,
        max_input_chars=args.max_input_chars,
    )
    profile = next(p for p in profiles if p["profile"]["name"] == args.image_profile)
    if not profile["candidates"][0]["feasible"]:
        raise ValueError("V0 exceeds the input limit; the required baseline cannot execute")
    chosen = choose(profile["candidates"])
    variants = candidates(case.plan)
    config = {
        "database": str(Path(args.database).resolve()),
        "pdf": str(Path(args.pdf).resolve()),
        "dpi": args.dpi,
        "model": args.model,
        "reasoning_effort": args.reasoning_effort,
        "codex": args.codex,
        "timeout": args.timeout,
        "max_calls": args.max_calls,
        "max_input_chars": args.max_input_chars,
        "workers": getattr(args, "workers", 4),
        "task": "use-case",
    }
    # Validate execution budgets without invoking preflight or a model.
    CodexClient(client_config(config), None)
    query_text = Path(args.document).read_text(encoding="utf-8")
    manifest = {
        "version": 1,
        "created_at": now(),
        "config": config,
        "environment": environment(),
        "code_sha256": code_hash(),
        **fingerprints,
        "input_sha256": digest(clean(pages.to_dict("records"))),
        "snapshots": {
            "query.md": digest(query_text),
            "operators.md": digest(book.text),
            "workload.json": digest(workload_text),
        },
        "selection": {
            "auto": chosen,
            "profile": profile["profile"],
            "encoding": args.encoding,
            "tokenizer_version": version("tiktoken"),
            "assumptions": asdict(assumptions),
            "uncertainty": args.uncertainty,
            "restriction_retry": args.restriction_retry,
            "model_profile_verified": False,
            "estimates": profile["candidates"],
        },
        "plans": {c.id: c.rewrite.plan.to_dict() for c in variants},
        "rules": {c.id: asdict(c.rules) for c in variants},
        "rewrites": {c.id: {"applied": c.rewrite.applied, "skipped": c.rewrite.skipped} for c in variants},
        "ground_truth": case.documented_answer,
        "page_ground_truth": case.page_answers if case.plan.nodes["G"].op == "SemMap" else {},
    }
    runs = {}
    if baseline is not None:
        run_id = baseline.data["run"]["run_id"]
        manifest["baseline"] = {
            "run_id": run_id,
            "record_sha256": sha256_file(args.baseline_run),
            "selection_after_baseline": True,
        }
        runs["V0"] = run_id
    directory.mkdir(parents=True)
    for filename, text in (
        ("query.md", query_text),
        ("operators.md", book.text),
        ("workload.json", workload_text),
    ):
        (directory / filename).write_text(text, encoding="utf-8")
    write_json(directory / "selection.json", manifest)
    if baseline is not None:
        (directory / "runs").mkdir()
        shutil.copyfile(args.baseline_run, directory / "runs" / args.baseline_run.name)
        write_json(directory / "V0-result.json", step_rows(baseline, "G"))
    write_json(
        directory / "state.json",
        {"status": "prepared", "selection_sha256": digest(manifest), "runs": runs, "reviews": {}},
    )
    print(dumps({"status": "prepared", "auto": chosen, "model_calls": 0, "directory": directory}))
    return manifest


def client_config(config):
    return CodexConfig(
        model=config["model"],
        reasoning_effort=config["reasoning_effort"],
        executable=config["codex"],
        timeout=config["timeout"],
        max_calls=config["max_calls"],
        max_input_chars=config["max_input_chars"],
        workers=config.get("workers", 4),
    )


def read_study(directory):
    directory = Path(directory)
    manifest, state = read_json(directory / "selection.json"), read_json(directory / "state.json")
    if manifest.get("version") != 1 or state["selection_sha256"] != digest(manifest):
        raise ValueError("Frozen selection was modified")
    return manifest, state


def run_study(args):
    from .cli import code_hash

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
    chosen = manifest["selection"]["auto"]
    same_plan = plans["V0"].fingerprint() == plans[chosen].fingerprint()
    book = PromptBook(directory / "operators.md")
    cli_version = CodexClient(client_config(config), None).preflight()
    baseline = manifest.get("baseline")
    if baseline:
        baseline_path = directory / "runs" / f"{baseline['run_id']}.json"
        if (
            state["runs"] != {"V0": baseline["run_id"]}
            or sha256_file(baseline_path) != baseline["record_sha256"]
        ):
            raise ValueError("Prepared baseline changed")
        if Store.read(directory / "runs", baseline["run_id"]).data["run"]["cli_version"] != cli_version:
            raise ValueError("Codex CLI version changed since the baseline")
        if same_plan:
            state["runs"][chosen] = baseline["run_id"]
    source = PageSource(config["pdf"], pages, config["dpi"])
    try:
        # Atomic one-shot marker also prevents concurrent execution of the same study.
        with (directory / ".started").open("x") as marker:
            marker.write(now())
        state.update(status="running", started_at=now(), cli_version=cli_version)
        write_json(directory / "state.json", state)
        variants = (
            (["V0"] if same_plan else ["V0", chosen]) if not baseline else ([] if same_plan else [chosen])
        )
        for variant in variants:
            store = Store(directory / "runs")
            run_config = {
                **config,
                **manifest["environment"],
                "variant": variant,
                "strategy": "cascade" if manifest["rules"][variant]["cascade"] else "image",
                "selection_sha256": state["selection_sha256"],
                "plan": manifest["plans"][variant],
            }
            run_id = store.start_run(run_config, pages, cli_version, code_hash())
            state["runs"][variant] = run_id
            if same_plan:
                state["runs"][chosen] = run_id
            write_json(directory / "state.json", state)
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


def result_answer(store):
    steps = store.data["steps"]
    if not steps or steps[-1]["status"] != "completed":
        return None
    rows = [json.loads(r["row_json"]) for r in store.data["rows"] if r["step_id"] == steps[-1]["step_id"]]
    columns = json.loads(steps[-1]["columns_json"])
    if {"page_id", "판정", "차이·미확인 항목"} <= set(columns):
        # Report compatibility only; the primary SemMap output remains a table of pages.
        verdicts = [r["판정"] for r in rows]
        verdict = (
            "불일치"
            if "불일치" in verdicts
            else "일치"
            if verdicts and all(v == "일치" for v in verdicts)
            else "확인 불가"
        )
        return {"판정": verdict, "차이·미확인 항목": [i for r in rows for i in r["차이·미확인 항목"]]}
    if len(rows) != 1:
        return None
    return {k: v for k, v in rows[0].items() if k != "reason"}


def canonical_answer(answer):
    if not isinstance(answer, dict) or set(answer) != {"판정", "차이·미확인 항목"}:
        return None
    items = answer["차이·미확인 항목"]
    fields = {"detail_page_id", "section_page_id", "segment_no", "issue"}
    if (
        not isinstance(answer["판정"], str)
        or answer["판정"] not in {"일치", "불일치", "확인 불가"}
        or not isinstance(items, list)
        or any(
            not isinstance(item, dict) or set(item) != fields or not isinstance(item["issue"], str)
            for item in items
        )
    ):
        return None
    normalized = [
        {**item, "issue": " ".join(unicodedata.normalize("NFKC", item["issue"]).split())} for item in items
    ]
    return {"판정": answer["판정"], "차이·미확인 항목": sorted(normalized, key=dumps)}


def assess_answer(answer, ground_truth):
    """Check definite errors locally; differing prose requires a semantic human review."""
    expected = canonical_answer(ground_truth)
    if expected is None:
        return "미평가", "전체 GT 없음"
    if answer is None:
        return "미완료", "최종 답변 없음"
    actual = canonical_answer(answer)
    if actual is None or actual["판정"] != expected["판정"]:
        return "오답", "결과 형식 또는 전체 판정 불일치"

    def citations(result):
        return {
            dumps([item[k] for k in ("detail_page_id", "section_page_id", "segment_no")])
            for item in result["차이·미확인 항목"]
        }

    if citations(actual) != citations(expected):
        return "오답", "차이·미확인 항목의 출처·구간 누락 또는 추가"
    if actual == expected:
        return "정답", "판정·항목·출처·설명 전체 일치"
    return "검수 대기", "항목 설명 또는 묶음 방식이 달라 전체 GT와 의미 대조 필요"


def page_assessments(store, ground_truth):
    """Check every expected page, including matching pages with no issue citations."""
    steps = sorted(store.data["steps"], key=lambda s: s["step_id"])
    rows = [
        json.loads(r["row_json"])
        for r in store.data["rows"]
        if steps and r["step_id"] == steps[-1]["step_id"]
    ]
    expected = {int(k): v for k, v in ground_truth.items()}
    actual = {}
    for row in rows:
        actual.setdefault(row.get("page_id"), []).append(row)
    results = {}
    for page_id in sorted(set(expected) | set(actual)):
        matches = actual.get(page_id, [])
        if page_id not in expected:
            verdict, reason = "오답", "GT 범위 밖 페이지"
        elif not matches:
            verdict, reason = "오답", "GT 페이지 누락"
        elif len(matches) != 1:
            verdict, reason = "오답", "페이지 결과 중복"
        else:
            verdict, reason = assess_answer(
                {k: matches[0].get(k) for k in ("판정", "차이·미확인 항목")}, expected[page_id]
            )
        results[page_id] = {"review": verdict, "reason": reason}
    return results


def comparison(directory):
    manifest, state = read_study(directory)
    directory = Path(directory)
    rows = []
    for label, variant in (("V0", "V0"), ("AUTO", manifest["selection"]["auto"])):
        run_id = state["runs"].get(variant)
        applied = {change["rule"] for change in manifest["rewrites"][variant]["applied"]}
        row = {
            "plan": label,
            "variant": variant,
            "rules": {rule: rule in applied for rule in manifest["rules"][variant]},
            "status": "not_run",
            "total_tokens": None,
            "complete_usage": False,
            "saving": None,
            "review": "미완료" if manifest.get("ground_truth") else "미평가",
            "review_reason": "실행 미완료",
        }
        if run_id:
            store = Store.read(directory / "runs", run_id)
            usage = store.usage(run_id)
            row.update(
                status=usage["status"],
                total_tokens=usage["total_tokens"],
                complete_usage=(
                    usage["status"] == "completed"
                    and usage["calls"] > 0
                    and usage["unmetered_calls"] == 0
                    and usage["total_tokens"] is not None
                ),
            )
            review = state["reviews"].get(variant)
            if usage["status"] == "completed" and manifest.get("ground_truth"):
                row["review"], row["review_reason"] = assess_answer(
                    result_answer(store), manifest["ground_truth"]
                )
                if review and review["answer_sha256"] == digest(result_answer(store)):
                    row["review"] = review["verdict"]
                    row["review_reason"] = review["note"]
                if manifest.get("page_ground_truth"):
                    row["pages"] = page_assessments(store, manifest["page_ground_truth"])
                    if any(p["review"] == "오답" for p in row["pages"].values()):
                        row["review"], row["review_reason"] = "오답", "페이지별 GT 불일치 또는 범위 오류"
        rows.append(row)
    if all(row["complete_usage"] for row in rows) and rows[0]["total_tokens"] > 0:
        rows[1]["saving"] = 1 - rows[1]["total_tokens"] / rows[0]["total_tokens"]
    return rows


def report_study(args):
    rows = comparison(args.directory)
    lines = ["| 계획 | 적용 규칙 | 총 토큰 | V0 대비 절감률 | 답변 검수 |", "| --- | --- | --- | --- | --- |"]
    rule_names = {"cascade": "Cascade", "filter_fusion": "필터 통합", "extract_restriction": "추출 제한"}
    for row in rows:
        rules = ", ".join(name for key, name in rule_names.items() if row["rules"][key]) or "없음"
        total = f"{row['total_tokens']:,}" if row["total_tokens"] is not None else "N/A"
        if not row["complete_usage"]:
            total += f" ({row['status']}, 미완료/부분 사용량)"
        saving = f"{row['saving']:.1%}" if row["saving"] is not None else "N/A"
        lines.append(f"| {row['plan']} ({row['variant']}) | {rules} | {total} | {saving} | {row['review']} |")
    saving = rows[1]["saving"]
    conclusion = (
        "토큰 절감률은 N/A다."
        if saving is None
        else f"최적화 후 총 토큰은 {abs(saving):.1%} {'감소' if saving >= 0 else '증가'}했다."
    )
    conclusion += f" 답변 검수: V0 {rows[0]['review']}, AUTO {rows[1]['review']}."
    text = "\n".join([*lines, "", conclusion, ""])
    if any(row.get("pages") for row in rows):
        page_lines = ["", "| 계획 | PDF 쪽 | 페이지별 검수 | 근거 |", "| --- | --- | --- | --- |"]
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
    variant = "V0" if args.plan == "V0" else manifest["selection"]["auto"]
    if not args.note.strip() or not manifest.get("ground_truth"):
        raise ValueError(
            "Review requires full GT and a note covering verdict, issues, omissions and citations"
        )
    if variant not in state["runs"]:
        raise ValueError("Plan has not run")
    store = Store.read(directory / "runs", state["runs"][variant])
    if store.data["run"]["status"] != "completed":
        raise ValueError("Cannot mark an incomplete run as reviewed")
    automatic, _ = assess_answer(result_answer(store), manifest["ground_truth"])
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
        "answer_sha256": digest(result_answer(store)),
    }
    write_json(directory / "state.json", state)
    return report_study(args)


def add_parser(sub):
    parser = sub.add_parser("study", help="Prepare, run, report, or review the full-document V0/AUTO study")
    actions = parser.add_subparsers(dest="action", required=True)
    prepare_parser = actions.add_parser("prepare", help="Freeze AUTO without model calls; no experiment runs")
    for name, default in (
        ("document", "docs/Use Case.md"),
        ("operators", "docs/Semantic Operators.md"),
        ("database", "data/draft.sqlite"),
        ("pdf", "data/sample.pdf"),
    ):
        prepare_parser.add_argument("--" + name, type=Path, default=Path(default))
    inputs = prepare_parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument(
        "--workload", type=Path, help="Full-document intermediate outputs for cost estimation"
    )
    inputs.add_argument(
        "--baseline-run", type=Path, help="Completed current-code V0 JSON; run only AUTO next"
    )
    prepare_parser.add_argument("--model", default="gpt-6.1-terra")
    prepare_parser.add_argument("--reasoning-effort", default="low")
    prepare_parser.add_argument("--codex", default="codex")
    prepare_parser.add_argument("--dpi", type=int, default=300)
    prepare_parser.add_argument("--timeout", type=float, default=180)
    prepare_parser.add_argument("--max-calls", type=int, default=5000)
    prepare_parser.add_argument("--max-input-chars", type=int, default=300000)
    prepare_parser.add_argument("--workers", type=int, default=4)
    prepare_parser.add_argument("--encoding", default="o200k_base")
    prepare_parser.add_argument("--image-profile", choices=[p.name for p in PROFILES], required=True)
    prepare_parser.add_argument("--uncertainty", type=float, default=0.25)
    prepare_parser.add_argument("--restriction-retry", type=float, default=0)
    for name, default in (("reason-tokens", 32), ("reasoning-tokens", 0), ("input-overhead", 0)):
        prepare_parser.add_argument("--" + name, type=int, default=default)
    run_parser = actions.add_parser("run", help="Execute the frozen V0 and AUTO plans once")
    report_parser = actions.add_parser("report", help="Report stored usage and answer reviews")
    review_parser = actions.add_parser("review", help="Record human review against all GT fields")
    review_parser.add_argument("--plan", choices=["V0", "AUTO"], required=True)
    review_parser.add_argument("--verdict", choices=["정답", "오답"], required=True)
    review_parser.add_argument("--note", required=True)
    for command in (prepare_parser, run_parser, report_parser, review_parser):
        command.add_argument(
            "--directory", type=Path, required=True, help="experiments/studies/<experiment_id>"
        )


def dispatch(args):
    return {"prepare": prepare, "run": run_study, "report": report_study, "review": review_study}[
        args.action
    ](args)
