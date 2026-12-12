"""Execute validated optimizer DAGs with independent, audited semantic calls."""

from __future__ import annotations

from dataclasses import dataclass, field

import pandas as pd

from .core import Apply
from .optimizer.plan import input_specs
from .optimizer.replay import RELATIONAL_OPS, relational_rows, uncertain_null_keys
from .semantic import SemanticRunner, join_pairs
from .store import clean


@dataclass
class Execution:
    outputs: dict[str, pd.DataFrame] = field(default_factory=dict)
    relations: dict[str, pd.DataFrame] = field(default_factory=dict)
    uncertain: dict[str, bool] = field(default_factory=dict)


class Executor:
    def __init__(self, plan, ctx):
        self.plan = plan.clone().prune().validate()
        self.ctx = ctx
        self.runner = SemanticRunner(ctx)
        self.schemas = self.plan.schemas()
        self.result = Execution()

    def run(self, sources):
        sources = {name: clean(df.to_dict("records")) for name, df in sources.items()}
        # Reject invalid declared identities and unsupported media before any model call.
        for node in self.plan.nodes.values():
            if node.op == "Scan":
                rows = relational_rows(node, [], self.schemas, sources)
                if any(set(row) != set(self.schemas[node.id]) for row in rows):
                    raise ValueError(f"Source columns differ at {node.id}")
            if node.op not in RELATIONAL_OPS:
                if any(set(media) - {"page_image"} for _, _, media in input_specs(node)):
                    raise ValueError("Only page_image virtual inputs are supported")
                if node.params.get("strategy", "image") not in {"image", "text", "cascade", "batch"}:
                    raise ValueError(f"Unsupported strategy at {node.id}")
                for setting in ("model", "reasoning_effort", "image_detail"):
                    declared = node.params.get(setting)
                    actual = getattr(getattr(self.ctx.client, "config", None), setting, None)
                    if declared is not None and declared != actual:
                        raise ValueError(f"Declared {setting} at {node.id} differs from the execution client")
        for node_id in self.plan.order():
            node = self.plan.nodes[node_id]
            incoming = [clean(self.result.relations[i].to_dict("records")) for i in node.inputs]
            inherited = any(self.result.uncertain[i] for i in node.inputs)

            def evaluate(_df, node=node, incoming=incoming, inherited=inherited):
                columns = self.schemas[node.id]
                if node.op in RELATIONAL_OPS:
                    rows = relational_rows(node, incoming, self.schemas, sources)
                    missing = uncertain_null_keys(node, incoming)
                elif node.op == "SemJoin":
                    pairs, missing = self.runner.semantic(node, join_pairs(*incoming))
                    rows = [
                        dict(zip(columns, [*r["left"].values(), *r["right"].values()], strict=True))
                        for r in pairs
                    ]
                else:
                    rows, missing = self.runner.semantic(node, incoming[0])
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
