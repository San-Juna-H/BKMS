"""Verify physical rules on operators outside the drawing query and check call accounting."""

import json
import unittest
from dataclasses import replace
from threading import get_ident
from types import SimpleNamespace

import pandas as pd
from test_experiment_plans import DOCS, DOCUMENT, FixtureClient, MemoryStore, Pages

from bkms import Context, SemAggregate, SemExtract, SemFilter, SemJoin, SemMap, execute_plan
from bkms.optimizer import Plan, Rules, candidates, optimize
from bkms.optimizer.replay import replay
from bkms.optimizer.token_cost import weight
from bkms.optimizer.token_plan import planned_calls
from bkms.optimizer.use_case import read_case, verify
from bkms.prompts import PromptBook
from bkms.store import dumps

BOOK = PromptBook(DOCS / "Semantic Operators.md")
MEDIA = {"page_image": {"key": "page_id", "text_available": True}}


class OperatorClient:
    config = SimpleNamespace(workers=1)

    def __init__(self):
        self.calls = []

    def complete(self, *, prompt, schema, mode, images, logical_id, **kwargs):
        payload = json.loads(prompt.split("# Input\n")[1])
        self.calls.append((mode, payload, images, logical_id))
        props = schema["properties"]["answer"]["properties"]

        def answer(data, fields):
            result = {"reason": "done"}
            if "decision" in fields:
                if "left" in data:
                    result["decision"] = data["left"]["v"] == data["right"]["v"]
                else:
                    result["decision"] = data["v"] % 2 == 0
            elif "records" in fields:
                result["records"] = [{"output": data["v"]}] * data["v"]
            else:
                result["result"] = str(len(data) if isinstance(data, list) else data["v"])
            return result

        if "items" in props:
            fields = props["items"]["items"]["properties"]["answer"]["properties"]
            items = [
                {
                    "row_id": part["row_id"],
                    "answer": answer(part["input"], fields),
                    "evidence": {"sufficient": True},
                }
                for part in reversed(payload)
            ]
            return {"answer": {"items": items, "reason": "batch"}, "evidence": {"sufficient": True}}
        return {"answer": answer(payload, props), "evidence": {"sufficient": mode == "image"}}


def context(strategy):
    rows = [{"page_id": i, "page_no": i, "page_text": f"text-{i}", "ocr_status": "ok"} for i in range(1, 8)]
    return Context(OperatorClient(), Pages(rows), MemoryStore("."), "test", strategy, prompts=BOOK)


class RoutingTest(unittest.TestCase):
    def setUp(self):
        self.left = pd.DataFrame({"page_id": [1, 1], "v": [1, 2]})
        self.right = pd.DataFrame({"page_id": [3, 4, 5], "v": [2, 3, 1]})
        self.fields = {"left": ["page_image", "v"], "right": ["page_image", "v"]}

    def test_fusion_matches_every_eligible_branch_regardless_of_names(self):
        plan = Plan()
        plan.add("files", "Scan", relation="invoices", columns=["doc"], unique_keys=[["doc"]])
        media = {"page_image": {"key": "doc", "text_available": True}}
        schema = {
            "type": "object",
            "properties": {"value": {"type": "string"}},
            "required": ["value"],
            "additionalProperties": False,
        }
        pairs = {"amount": "tax", "address": "shipping", "expiry": "coupon"}
        for extract, predicate in pairs.items():
            plan.add(
                predicate, "SemFilter", "files", fields=["page_image"], media=media, instruction=predicate
            )
            plan.add(
                extract,
                "SemExtract",
                predicate,
                fields=["page_image"],
                media=media,
                instruction=extract,
                record_schema=schema,
            )
            plan.outputs[extract] = extract

        for candidate in candidates(plan):
            with self.subTest(candidate.id):
                nodes = candidate.rewrite.plan.nodes.values()
                if candidate.rules.filter_extract_fusion:
                    origins = {
                        n.id: n.params["filter_extract"]["origin"] for n in nodes if n.op == "SemExtract"
                    }
                    self.assertEqual(origins, pairs)
                    self.assertFalse(any(n.op == "SemFilter" for n in nodes))
                if candidate.rules.filter_fusion:
                    (spec,) = [n.params["classification"] for n in nodes if "classification" in n.params]
                    self.assertEqual(set(spec["origins"]), set(pairs.values()))
                for node in nodes:
                    if node.op in {"SemFilter", "SemExtract"}:
                        self.assertEqual(node.params.get("strategy", "image"), candidate.rules.strategy)

        # Keep shared outputs and incompatible settings without blocking other matches.
        plan.outputs["selected"] = "tax"
        plan.nodes["expiry"].params["model"] = "another-model"
        rewrite = optimize(plan, Rules(filter_extract_fusion=True))
        self.assertEqual([r["nodes"] for r in rewrite.applied], [["shipping", "address"]])
        self.assertEqual(
            {n.id for n in rewrite.plan.nodes.values() if n.op == "SemFilter"}, {"tax", "coupon"}
        )

    def test_semjoin_batches_pairs_not_pages(self):
        ctx = context("batch")
        out = SemJoin(self.right, "match", self.fields).run(self.left, ctx)
        self.assertEqual(out["page_id_right"].tolist(), [5, 3])
        self.assertEqual([len(c[1]) for c in ctx.client.calls], [5, 1])
        self.assertEqual(ctx.client.calls[0][2], ["image-1.png", "image-3.png", "image-4.png", "image-5.png"])
        self.assertEqual(ctx.client.calls[0][1][3]["input"]["left"]["page_image"]["attachment"], 1)

    def test_semjoin_plan_and_replay(self):
        plan = Plan()
        for name in ("a", "b"):
            plan.add(name, "Scan", relation=name, columns=["page_id", "v"])
        plan.add("j", "SemJoin", "a", "b", instruction="match", fields=self.fields, media=MEDIA)
        plan.outputs = {"result": "j"}
        sources = {"a": self.left, "b": self.right}
        for rules, count in ((Rules(batch=True), 2), (Rules(cascade=True), 12)):
            opt = Plan.from_dict(json.loads(dumps(optimize(plan, rules).plan.to_dict())))
            ctx = context("image")
            out = execute_plan(opt, sources, ctx).outputs["result"]
            self.assertEqual(len(ctx.client.calls), count)
            self.assertEqual(out["right__page_id"].tolist(), [5, 3])
            trace = replay(
                opt,
                {n: d.to_dict("records") for n, d in sources.items()},
                filter_answer=None,
                extract_answer=None,
                join_answer=lambda instruction, pair: pair["left"]["v"] == pair["right"]["v"],
            )
            self.assertEqual(trace.rows["j"], out.to_dict("records"))
            if rules.cascade:
                for a, b in zip(ctx.client.calls[:6], ctx.client.calls[6:], strict=True):
                    self.assertEqual((a[0], b[0]), ("text", "image"))
                    self.assertEqual(a[3], b[3])
                    self.assertEqual(len(b[2]), 2)
                    self.assertIn("page_text", a[1]["right"])
                    self.assertNotIn("page_text", b[1]["right"])

    def test_global_aggregate_and_empty_input(self):
        op = SemAggregate("count", ["page_image", "v"])
        for strategy, modes in (("batch", ["image"]), ("cascade", ["text", "image"])):
            ctx = context(strategy)
            frame = pd.concat([self.left, self.right, self.right])
            self.assertEqual(op.run(frame, ctx).iloc[0]["result"], "8")
            self.assertEqual([c[0] for c in ctx.client.calls], modes)
            self.assertTrue(all(len(c[1]) == 8 for c in ctx.client.calls))
            self.assertEqual(op.run(frame.head(0), ctx).iloc[0]["result"], "0")
            self.assertEqual(len(ctx.client.calls), len(modes) + 1)
            self.assertEqual(ctx.client.calls[-1][:3], ("text", [], []))

    def test_direct_text_batch_and_repeated_page(self):
        ctx = context("batch")
        schema = {
            "type": "object",
            "properties": {"output": {"type": "integer"}},
            "required": ["output"],
            "additionalProperties": False,
        }
        self.assertEqual(SemFilter("even", ["v"]).run(self.left, ctx)["v"].tolist(), [2])
        self.assertEqual(
            SemExtract("repeat", schema, ["v"]).run(self.left, ctx)["output"].tolist(), [1, 2, 2]
        )
        self.assertEqual(
            SemMap("read", ["page_image", "v"]).run(self.left, ctx)["result"].tolist(), ["1", "2"]
        )
        self.assertEqual([c[2] for c in ctx.client.calls], [[], [], ["image-1.png"]])

    def test_cascade_needs_text_for_each_image(self):
        plan = Plan()
        plan.add("a", "Scan", relation="a", columns=["page_id", "v"])
        plan.add(
            "j",
            "SemJoin",
            "a",
            "a",
            instruction="match",
            fields=self.fields,
            media={"left": MEDIA, "right": {"page_image": {"key": "page_id", "text_available": False}}},
        )
        plan.add("g", "SemAggregate", "a", instruction="count", fields=["page_image"], media=MEDIA)
        plan.outputs = {"pairs": "j", "all": "g"}
        cascade = optimize(plan, Rules(cascade=True)).plan
        self.assertNotIn("strategy", cascade.nodes["j"].params)
        self.assertEqual(cascade.nodes["g"].params["strategy"], "cascade")
        batch = optimize(plan, Rules(batch=True)).plan
        self.assertNotIn("batch_size", batch.nodes["g"].params)

    def test_parallel_cascade_only_prepares_pending_pages(self):
        case = read_case(DOCUMENT)
        ids = (91, 92, 93, 94, 140, 143, 146)
        pages = [
            dict.fromkeys(case.plan.schemas()["P"], "") | {"page_id": i, "page_no": i, "title": str(i)}
            for i in ids
        ]
        owner = get_ident()

        class LazyPages(Pages):
            def image(self, row, key):
                if row[key] not in rendered:
                    if get_ident() != owner:
                        raise AssertionError("Rendered a new page on a worker thread")
                    rendered.add(row[key])
                return super().image(row, key)

        for c in candidates(case.plan):
            if not c.rules.cascade:
                continue
            with self.subTest(c.id):
                rendered = set()
                client = FixtureClient(case, uncertain={(93, "D"), (91, "ME"), (92, "DE"), (146, "G")})
                client.config.workers = 4
                ctx = Context(client, LazyPages(pages), MemoryStore("."), "test", prompts=BOOK)
                result = execute_plan(c.rewrite.plan, {"pages": pd.DataFrame(pages)}, ctx).outputs["result"]
                self.assertEqual(rendered, {91, 92, 93, 146})
                self.assertEqual(result["page_id"].tolist(), [140, 143, 146])
                self.assertEqual(result["판정"].tolist(), ["일치", "확인 불가", "불일치"])

    def test_planned_prompts_match_executor(self):
        case = read_case(DOCUMENT)
        ids = (91, 92, 93, 94, 140, 143, 146, 148, 551)
        pages = [
            dict.fromkeys(case.plan.schemas()["P"], "") | {"page_id": i, "page_no": i, "title": str(i)}
            for i in ids
        ]
        gt = case.stage_tables
        filters = {n: [r["page_id"] for r in gt[n] if r["page_id"] in ids] for n in ("M", "D", "S")}
        extracts = {}
        for name, parent in [("ME", "M"), ("DE", "D")]:
            fields = case.plan.nodes[name].params["record_schema"]["properties"]
            extracts[name] = {
                page: [{k: r[k] for k in fields} for r in gt[name] if r["page_id"] == page]
                for page in filters[parent]
            }
        case = replace(case, pages=pages, filter_ids=filters, extracted=extracts)
        case.expected_rows = case.run(case.plan).semantic_inputs["G"]
        verify(case)
        for c in candidates(case.plan):
            with self.subTest(c.id):
                client = FixtureClient(case)
                observed = []
                complete = client.complete

                def record(*, request=complete, seen=observed, **kw):
                    seen.append((kw["mode"], kw["prompt"]))
                    return request(**kw)

                client.complete = record
                ctx = Context(client, Pages(pages), MemoryStore("."), "test", prompts=BOOK)
                execute_plan(c.rewrite.plan, {"pages": pd.DataFrame(pages)}, ctx)
                calls = planned_calls(c, case, BOOK, {p["page_id"]: p for p in pages})
                self.assertEqual(observed, [(r["mode"], r["prompt"]) for r in calls if weight(r, 0)])
                max_calls = len(observed) * (2 if c.rules.cascade else 1)
                self.assertEqual(sum(weight(r, 1) for r in calls), max_calls)
