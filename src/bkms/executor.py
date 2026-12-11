"""Execute validated optimizer DAGs with independent, audited semantic calls."""

from __future__ import annotations

import copy
import uuid
from dataclasses import dataclass, field, replace

import pandas as pd

from .codex import PromptLimitError
from .core import Apply
from .optimizer.replay import RELATIONAL_OPS, relational_rows, uncertain_null_keys
from .optimizer.rules import subset_classifier
from .prompts import PromptBook, aggregate_row
from .semantic import filter_route_reasons, prepare_images, request
from .store import clean


def uncertain(evidence):
    return bool(filter_route_reasons(evidence))


@dataclass
class Execution:
    outputs: dict[str, pd.DataFrame] = field(default_factory=dict)
    relations: dict[str, pd.DataFrame] = field(default_factory=dict)
    uncertain: dict[str, bool] = field(default_factory=dict)


class Executor:
    def __init__(self, plan, ctx):
        self.plan = plan.clone().prune().validate()
        self.ctx = ctx
        self.book = ctx.prompts or PromptBook()
        self.schemas = self.plan.schemas()
        self.result = Execution()

    def call(self, node, rows, *, mode=None, logical_id=None, routing=(), validate=None):
        p = node.params
        key = p.get("media", {}).get("page_image", {}).get("key", "page_id")
        kind = {"SemFilter": "filter", "SemExtract": "extract", "SemMap": "map", "SemAggregate": "aggregate"}[
            node.op
        ]
        aggregate = node.op == "SemAggregate"
        context = replace(self.ctx, strategy=p.get("strategy", "image"), prompts=self.book)
        return request(
            context,
            kind,
            p["instruction"],
            self.book.answer_schema(node),
            [(row, p["fields"], key) for row in rows],
            rows if aggregate else rows[0],
            aggregate=aggregate,
            mode_override=mode,
            logical_id=logical_id,
            return_response=True,
            routing=routing,
            validate_response=validate,
        )

    def classify(self, node, row):
        spec = node.params["classification"]
        names = spec["fields"]
        logical_id = uuid.uuid4().hex

        def call(target, mode, routing=()):
            expected = [c["predicate_id"] for c in target.params["classification"]["conditions"]]

            def validate(response):
                actual = [r[names["predicate_id"]] for r in response["answer"]["records"]]
                if sorted(actual) != sorted(expected):
                    raise ValueError("Classification must return each predicate exactly once")

            return self.call(
                target, [row], mode=mode, logical_id=logical_id, routing=routing, validate=validate
            )

        visual = "page_image" in node.params["fields"]
        strategy = node.params.get("strategy", "image")
        mode = "image" if visual and strategy == "image" else "text"
        initial = call(node, mode)
        records = {r[names["predicate_id"]]: r for r in initial["answer"]["records"]}
        conditions = spec["conditions"]
        pending = [
            i for i, c in enumerate(conditions) if uncertain(records[c["predicate_id"]][names["evidence"]])
        ]
        # If the outer evidence is inconsistent, conservatively recheck all conditions.
        if not pending and uncertain(initial["evidence"]):
            pending = list(range(len(conditions)))
        final = initial
        if pending and visual and strategy == "cascade":
            final = call(subset_classifier(node, pending), "image", ("uncertain_conditions",))
            records.update({r[names["predicate_id"]]: r for r in final["answer"]["records"]})
        ordered = [records[c["predicate_id"]] for c in conditions]
        return ordered, uncertain(final["evidence"]) or any(uncertain(r[names["evidence"]]) for r in ordered)

    def extract(self, node, row):
        restriction = node.params.get("restriction")
        if not restriction:
            response = self.call(node, [row])
            return response["answer"]["records"], uncertain(response["evidence"])
        key_uncertain = self.result.uncertain[restriction["key_relation"]]
        allowed = row[restriction["allowed_field"]]
        if not key_uncertain and not allowed:
            return [], False
        logical_id = uuid.uuid4().hex
        reason = "uncertain_keys" if key_uncertain else None
        if reason is None:
            try:
                response = self.call(node, [row], logical_id=logical_id)
            except PromptLimitError:
                reason = "input_limit"
            else:
                if uncertain(response["evidence"]) or any(
                    r.get("missing") for r in response["answer"]["records"]
                ):
                    reason = "insufficient_extraction_evidence"
                else:
                    return response["answer"]["records"], False
        original = copy.deepcopy(node)
        original.params.update(
            instruction=restriction["fallback"]["instruction"], fields=restriction["fallback"]["fields"]
        )
        response = self.call(original, [row], logical_id=logical_id, routing=(reason,))
        # The following Select still enforces the original normalized join key.
        return response["answer"]["records"], uncertain(response["evidence"])

    def semantic(self, node, rows):
        if node.op == "SemAggregate":
            response = self.call(node, rows)
            output = aggregate_row(node.params.get("result_schema", {"type": "string"}), response["answer"])
            return [output], uncertain(response["evidence"])

        def evaluate(row):
            if node.op == "SemMap":
                response = self.call(node, [row])
                output = aggregate_row(
                    node.params.get("result_schema", {"type": "string"}), response["answer"]
                )
                return [{**row, **output}], uncertain(response["evidence"])
            if node.op == "SemFilter":
                response = self.call(node, [row])
                return ([row] if response["answer"]["decision"] else []), uncertain(response["evidence"])
            records, incomplete = (
                self.classify(node, row) if node.params.get("classification") else self.extract(node, row)
            )
            return [{**row, **r} for r in records], incomplete or any(bool(r.get("missing")) for r in records)

        def prepare(row):
            p = node.params
            restriction = p.get("restriction")
            if (
                restriction
                and not self.result.uncertain[restriction["key_relation"]]
                and not row[restriction["allowed_field"]]
            ):
                return
            key = p.get("media", {}).get("page_image", {}).get("key", "page_id")
            text_only = (node.op == "SemFilter" or p.get("classification")) and p.get("strategy") == "text"
            fields = p["fields"]
            if restriction:
                fields = set(fields) | set(restriction["fallback"]["fields"])
            prepare_images(self.ctx, [(row, fields, key)], text_only=text_only)

        results = self.ctx.map(evaluate, rows, prepare)
        return [row for output, _ in results for row in output], any(missing for _, missing in results)

    def run(self, sources):
        sources = {name: clean(df.to_dict("records")) for name, df in sources.items()}
        # Reject invalid declared identities and unsupported media before any model call.
        for node in self.plan.nodes.values():
            if node.op == "Scan":
                rows = relational_rows(node, [], self.schemas, sources)
                if any(set(row) != set(self.schemas[node.id]) for row in rows):
                    raise ValueError(f"Source columns differ at {node.id}")
            if set(node.params.get("media", {})) - {"page_image"}:
                raise ValueError("Only page_image virtual inputs are supported")
            if node.op.startswith("Sem"):
                if node.params.get("strategy", "image") not in {"image", "text", "cascade"}:
                    raise ValueError(f"Unsupported strategy at {node.id}")
                for setting in ("model", "reasoning_effort"):
                    declared = node.params.get(setting)
                    actual = getattr(getattr(self.ctx.client, "config", None), setting, None)
                    if declared is not None and declared != actual:
                        raise ValueError(f"Declared {setting} at {node.id} differs from the execution client")
        for node_id in self.plan.order():
            node = self.plan.nodes[node_id]
            incoming = [clean(self.result.relations[i].to_dict("records")) for i in node.inputs]
            inherited = any(self.result.uncertain[i] for i in node.inputs)

            def evaluate(_df, node=node, incoming=incoming, inherited=inherited):
                if node.op in RELATIONAL_OPS:
                    rows = relational_rows(node, incoming, self.schemas, sources)
                    missing = uncertain_null_keys(node, incoming)
                else:
                    rows, missing = self.semantic(node, incoming[0])
                columns = self.schemas[node.id]
                if any(set(row) != set(columns) for row in rows):
                    raise ValueError(f"Execution output columns differ at {node.id}")
                self.result.uncertain[node.id] = inherited or missing
                return pd.DataFrame(rows, columns=columns, dtype=object)

            inputs = (
                pd.DataFrame([r for relation in incoming for r in relation], dtype=object)
                if incoming
                else pd.DataFrame(sources[node.params["relation"]], dtype=object)
            )
            self.result.relations[node_id] = self.ctx.run(Apply(evaluate, node_id), inputs)
        self.result.outputs = {name: self.result.relations[node] for name, node in self.plan.outputs.items()}
        return self.result


def execute_plan(plan, sources, ctx):
    return Executor(plan, ctx).run(sources)
