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

from ..source import sha256_file
from . import candidates
from .rules import subset_classifier
from .token_cost import (
    PROFILES,
    choose,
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
    for row in rows:
        selected = {}
        for name in node.params["fields"]:
            media = node.params.get("media", {}).get(name)
            if media is None:
                selected[name] = row[name]
                continue
            key = row[media["key"]]
            if key is None:  # Aggregate's structured row has no image attachment.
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
        payload.append(selected)
    return (payload if node.op == "SemAggregate" else payload[0]), images


def sample_answer(node, row, case, trace, *, full_extraction=False):
    sufficient = {"sufficient": True}
    labels = {case.plan.nodes[key].params["instruction"]: set(ids) for key, ids in case.filter_ids.items()}
    if node.op == "SemFilter":
        answer = {"decision": row["page_id"] in labels[node.params["instruction"]], "reason": ""}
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
        if full_extraction:
            records = case.extracted[node.params["restriction"]["origin"]][row["page_id"]]
        else:
            fields = node.params["record_schema"]["properties"]
            records = [
                {key: item[key] for key in fields}
                for item in trace.rows[node.id]
                if item["page_id"] == row["page_id"]
            ]
        answer = {"records": records, "reason": ""}
    return {"answer": answer, "evidence": sufficient}


def planned_calls(candidate, case, book, pages, max_input_chars=None):
    """Instantiate prompts from supplied operator outputs, with retry probabilities.

    Fused Cascade assumes independent uncertainty per condition and rechecks only
    the uncertain subset in one image call. This is a costing assumption, not an
    empirical measurement of the model's routing behavior; the executor uses this routing.
    """
    plan = candidate.rewrite.plan
    trace, calls = case.run(plan), []

    def add(node, rows, mode, phase, routing, *, full_extraction=False):
        payload, images = payload_for(node, rows, pages, mode)
        sample = sample_answer(node, rows[0] if rows else None, case, trace, full_extraction=full_extraction)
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
                "prompt": book.render(node, payload),
                "sample_output": sample,
                "output_basis": "Supplied workload and final GT with empty reason placeholders",
            }
        )

    for node_id in plan.order():
        node = plan.nodes[node_id]
        if node.op == "SemAggregate":
            add(node, trace.semantic_inputs[node_id], "image", "aggregate", {"kind": "always"})
            continue
        if node.op == "SemMap":
            for row in trace.semantic_inputs[node_id]:
                add(node, [row], "image", "map", {"kind": "always"})
            continue
        if node.op not in {"SemFilter", "SemExtract"}:
            continue
        for row in trace.semantic_inputs[node_id]:
            cascade = node.params.get("strategy") == "cascade"
            restriction = node.params.get("restriction")
            retry = None
            if restriction:
                retry = copy.deepcopy(node)
                retry.params.update(
                    instruction=restriction["fallback"]["instruction"],
                    fields=restriction["fallback"]["fields"],
                )
                payload, _ = payload_for(node, [row], pages, "image")
                over_limit = max_input_chars is not None and len(book.render(node, payload)) > max_input_chars
                if trace.uncertain[restriction["key_relation"]] or over_limit:
                    add(
                        retry,
                        [row],
                        "image",
                        "restriction_fallback",
                        {"kind": "always"},
                        full_extraction=True,
                    )
                    continue
            add(node, [row], "text" if cascade else "image", "initial", {"kind": "always"})
            if cascade:
                count = (
                    len(node.params["classification"]["conditions"]) if "classification" in node.params else 1
                )
                for size in range(1, count + 1):
                    for indices in itertools.combinations(range(count), size):
                        retry = subset_classifier(node, indices) if "classification" in node.params else node
                        add(
                            retry,
                            [row],
                            "image",
                            "cascade_image",
                            {"kind": "uncertain_subset", "size": size, "conditions": count},
                        )
            if restriction:
                known_missing = any(
                    r.get("missing") for r in sample_answer(node, row, case, trace)["answer"]["records"]
                )
                add(
                    retry,
                    [row],
                    "image",
                    "restriction_retry",
                    {"kind": "always" if known_missing else "restriction_retry"},
                    full_extraction=True,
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
    restriction_retry=0.0,
    max_input_chars=None,
):
    if max_input_chars is not None and max_input_chars < 1:
        raise ValueError("max_input_chars must be positive")
    calls = {
        candidate.id: planned_calls(candidate, case, book, pages, max_input_chars)
        for candidate in candidates(case.plan)
    }
    results = []
    for profile in PROFILES:
        counts = {
            key: [count_call(call, encoding, images, profile, assumptions) for call in values]
            for key, values in calls.items()
        }

        def estimates(q, retry, costs=counts):
            rows = [{"id": key, **summarize(values, costs[key], q, retry)} for key, values in calls.items()]
            baseline = rows[0]["total"]
            for row in rows:
                row["saving"] = 1 - row["total"] / baseline
                row["input_limit_exceeded"] = sorted(
                    {
                        c["node"]
                        for c in calls[row["id"]]
                        if max_input_chars is not None
                        and len(c["prompt"]) > max_input_chars
                        and weight(c, q, retry) > 0
                    }
                )
                row["feasible"] = not row["input_limit_exceeded"]
            return rows

        main = estimates(uncertainty, restriction_retry)
        results.append(
            {
                "profile": asdict(profile),
                "images": {
                    key: profile.count(value["width"], value["height"]) for key, value in images.items()
                },
                "auto": choose(main),
                "candidates": main,
                "per_call_tokens": counts,
            }
        )
    return results, calls
