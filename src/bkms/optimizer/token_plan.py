"""Compare the documented Use Case plans without invoking a model or token API."""

from __future__ import annotations

import copy
import itertools
import json
import sqlite3
from dataclasses import asdict
from pathlib import Path

import pymupdf
from jsonschema import Draft202012Validator

from ..prompts import payload_for_rows
from ..source import sha256_file
from . import candidates
from .plan import SEMANTIC_OPS, input_specs
from .rules import batch_request, subset_classifier
from .token_cost import (
    PROFILES,
    count_call,
    summarize,
    weight,
)


def load_evidence(case, database, pdf, dpi):
    """Read OCR and pixel dimensions only. Do not render, upload, or infer images."""
    if not 72 <= dpi <= 600:
        raise ValueError("DPI must be between 72 and 600")
    pages, images = {}, {}
    pdf_hash = sha256_file(pdf)
    with sqlite3.connect(Path(database).resolve().as_uri() + "?mode=ro", uri=True) as conn:
        conn.row_factory = sqlite3.Row
        for row in case.pages:
            record = conn.execute("SELECT * FROM pages WHERE page_id=?", (row["page_id"],)).fetchone()
            if record is None:
                raise ValueError(f"Missing source page {row['page_id']}")
            record = dict(record)
            if any(record[key] != row[key] for key in case.plan.schemas()["P"]):
                raise ValueError("Source page/OCR differs from supplied workload")
            metadata = json.loads(record["ocr_metadata"] or "{}")
            expected = metadata.get("source_sha256") or metadata.get("fingerprint", {}).get("source_sha256")
            if expected and expected != pdf_hash:
                raise ValueError("OCR and PDF fingerprints differ")
            pages[row["page_id"]] = record
    with pymupdf.open(pdf) as document:
        if len(document) != case.page_count:
            raise ValueError("PDF page count differs from the full-document scope")
        for key, page in pages.items():
            bounds = (document[page["page_no"] - 1].rect * pymupdf.Matrix(dpi / 72, dpi / 72)).irect
            images[key] = {"page_no": page["page_no"], "width": bounds.width, "height": bounds.height}
    return pages, images, {"pdf_sha256": pdf_hash, "database_sha256": sha256_file(database)}


def payload_for(node, rows, pages, mode):
    images, payload = [], []
    specs = input_specs(node)
    for row in rows:
        values = {}
        for side, fields, media in specs:
            source = row[side] if side else row
            selected = {}
            for name in fields:
                if name not in media:
                    selected[name] = source[name]
                    continue
                key = source[media[name]["key"]]
                if key is None:
                    continue
                page = pages[key]
                identity = {"page_id": key, "page_no": page["page_no"]}
                if mode == "text":
                    selected["page_text"] = {
                        **identity,
                        "text": page["page_text"] or "",
                        "ocr_status": page["ocr_status"],
                    }
                else:
                    if key not in images:
                        images.append(key)
                    selected[name] = {**identity, "attachment": images.index(key) + 1}
            values[side] = selected
        payload.append(values if node.op == "SemJoin" else values[None])
    return payload_for_rows(node, payload), images


def sample_answer(node, row, case, trace):
    sufficient = {"sufficient": True}
    labels = {case.plan.nodes[key].params["instruction"]: set(ids) for key, ids in case.filter_ids.items()}
    if node.params.get("row_batch"):
        single = copy.deepcopy(node)
        for field in ("row_batch", "batch_size", "answer_schema"):
            single.params.pop(field, None)
        answer = {
            "items": [
                {"row_id": i, **sample_answer(single, source, case, trace)} for i, source in enumerate(row, 1)
            ],
            "reason": "",
        }
    elif node.params.get("batch_size"):
        conditions = json.loads(node.params["instruction"])
        answer = {
            "records": [
                {
                    "page_id": r["page_id"],
                    "predicate_id": c["predicate_id"],
                    "decision": r["page_id"] in labels[c["instruction"]],
                    "reason": "",
                    "evidence": sufficient.copy(),
                }
                for r in row
                for c in conditions
            ],
            "reason": "",
        }
    elif node.op == "SemFilter":
        answer = {"decision": row["page_id"] in labels[node.params["instruction"]], "reason": ""}
    elif node.op == "SemJoin":
        answer = {"decision": trace.join_decisions[node.id][json.dumps(row, sort_keys=True)], "reason": ""}
    elif node.op == "SemAggregate":
        answer = {"result": case.documented_answer, "reason": ""}
    elif node.op == "SemMap":
        answer = {"result": case.page_answer(row["page_id"]), "reason": ""}
    elif classifier := node.params.get("classification"):
        fields = classifier["fields"]
        answer = {
            "records": [
                {
                    fields["predicate_id"]: condition["predicate_id"],
                    fields["decision"]: row["page_id"] in labels[condition["instruction"]],
                    fields["reason"]: "",
                    fields["evidence"]: sufficient.copy(),
                }
                for condition in classifier["conditions"]
            ],
            "reason": "",
        }
    else:
        fields = node.params["record_schema"]["properties"]
        records = [
            {key: item[key] for key in fields}
            for item in trace.rows[node.id]
            if item["page_id"] == row["page_id"]
        ]
        answer = {"records": records, "reason": ""}
        if fused := node.params.get("filter_extract"):
            answer["decision"] = row["page_id"] in labels[fused["condition"]]
    return {"answer": answer, "evidence": sufficient}


def planned_calls(candidate, case, book, pages):
    """Instantiate prompts from supplied operator outputs, with retry probabilities.

    Fused Cascade assumes independent uncertainty per condition and rechecks only
    the uncertain subset in one image call. This is a costing assumption, not an
    empirical measurement of the model's routing behavior; the executor uses this routing.
    """
    plan = candidate.rewrite.plan
    trace, calls = case.run(plan), []

    def add(node, rows, mode, phase, routing):
        payload, images = payload_for(node, rows, pages, mode)
        sample = sample_answer(
            node, rows if node.params.get("batch_size") else (rows[0] if rows else None), case, trace
        )
        Draft202012Validator(book.answer_schema(node)).validate(sample["answer"])
        calls.append(
            {
                "node": node.id,
                "operator": node.op,
                "phase": phase,
                "mode": mode,
                "weight": routing,
                "image_ids": images,
                "input_json": payload,
                "prompt": book.render(node, payload, mode=mode),
                "sample_output": sample,
                "output_basis": "Supplied workload and final GT with empty reason placeholders",
            }
        )

    for node_id in plan.order():
        node = plan.nodes[node_id]
        if node.op not in SEMANTIC_OPS:
            continue
        inputs = trace.semantic_inputs[node_id]
        if size := node.params.get("batch_size"):
            for group in itertools.batched(inputs, size):
                wire, _ = batch_request(node, group, book)
                visual = any("page_image" in fields for _, fields, _ in input_specs(node))
                add(wire, group, "image" if visual else "text", "batch", {"kind": "always"})
            continue
        groups = [inputs] if node.op == "SemAggregate" else ([row] for row in inputs)
        for group in groups:
            visual = any(
                "page_image" in fields
                and (row[side] if side else row)[media["page_image"]["key"]] is not None
                for row in group
                for side, fields, media in input_specs(node)
            )
            strategy = node.params.get("strategy", "image")
            mode = "image" if visual and strategy == "image" else "text"
            add(node, group, mode, "initial", {"kind": "always"})
            if strategy != "cascade" or not visual:
                continue
            classifier = node.params.get("classification")
            count = len(classifier["conditions"]) if classifier else 1
            for size in range(1, count + 1):
                for indices in itertools.combinations(range(count), size):
                    retry = subset_classifier(node, indices) if classifier else node
                    add(
                        retry,
                        group,
                        "image",
                        "cascade_image",
                        {"kind": "uncertain_subset", "size": size, "conditions": count},
                    )
    return calls


def compare(
    case,
    book,
    pages,
    images,
    encoding,
    assumptions,
    uncertainty=0.25,
    max_input_chars=None,
):
    if max_input_chars is not None and max_input_chars < 1:
        raise ValueError("max_input_chars must be positive")
    calls = {candidate.id: planned_calls(candidate, case, book, pages) for candidate in candidates(case.plan)}
    results = []
    for profile in PROFILES:
        counts = {
            key: [count_call(call, encoding, images, profile, assumptions) for call in values]
            for key, values in calls.items()
        }

        estimates = []
        for key, values in calls.items():
            totals = summarize(values, counts[key], uncertainty)
            over_limit = sorted(
                {
                    call["node"]
                    for call in values
                    if max_input_chars is not None
                    and len(call["prompt"]) > max_input_chars
                    and weight(call, uncertainty) > 0
                }
            )
            estimates.append(
                {"id": key, **totals, "input_limit_exceeded": over_limit, "feasible": not over_limit}
            )
        baseline = estimates[0]["total"]
        for row in estimates:
            row["saving"] = 1 - row["total"] / baseline if baseline else None
        results.append(
            {
                "profile": asdict(profile),
                "images": {
                    key: profile.count(value["width"], value["height"]) for key, value in images.items()
                },
                "candidates": estimates,
                "per_call_tokens": counts,
            }
        )
    return results, calls
