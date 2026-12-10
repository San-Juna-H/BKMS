"""Offline rewrite checks. Semantic results are fixed fixtures, never model calls."""

import copy
import json
from collections import Counter

import pytest
from jsonschema import Draft202012Validator

from bkms.optimizer import Plan, Rules, candidates, col, expr, literal, optimize, record
from bkms.optimizer.__main__ import demo_plan, main, preview
from bkms.optimizer.replay import replay

FUSION = Rules(False, True, False)
RESTRICTION = Rules(False, False, True)
CASCADE = Rules(True, False, False)


def evaluate(plan, sources, extracted):
    trace = replay(
        plan,
        sources,
        filter_answer=lambda instruction, row: ("a" if "조건 A" in instruction else "b") in row["text"],
        extract_answer=lambda node, row: extracted.get(row["rid"], []),
    )
    outputs = {
        name: trace.aggregate_inputs.get(node, trace.rows[node]) for name, node in plan.outputs.items()
    }
    visits = Counter({node: len(rows) for node, rows in trace.semantic_inputs.items()})
    return outputs, visits


@pytest.fixture
def relations():
    return {
        "R": [
            {"rid": 1, "text": "ab"},
            {"rid": 2, "text": "ab"},
            {"rid": 3, "text": "b"},
            {"rid": 4, "text": "neither"},
        ],
        "L": [
            {"code": "A-1", "label": "same"},
            {"code": "A1", "label": "same"},
            {"code": "B2", "label": "other"},
            {"code": None, "label": "unknown"},
            {"code": "missing", "label": "unmatched"},
        ],
    }


@pytest.fixture
def extracted():
    return {
        1: [
            {"code": "A1", "value": "x"},
            {"code": "A1", "value": "x"},
            {"code": "unused", "value": "z"},
            {"code": None, "value": "unknown"},
        ],
        2: [{"code": "B-2", "value": "y"}],
        3: [{"code": "A-1", "value": "second source"}],
    }


@pytest.mark.parametrize("join_kind", ["Join", "LeftJoin"])
def test_all_eight_plans_preserve_fixture_results_and_input(join_kind, relations, extracted):
    plan = demo_plan()
    plan.nodes["match"].op = join_kind
    before = copy.deepcopy(plan.to_dict())
    expected, _ = evaluate(plan, relations, extracted)
    variants = candidates(plan)
    assert len(variants) == 8
    assert len({c.rewrite.plan.fingerprint() for c in variants}) == 8
    for candidate in variants:
        actual, _ = evaluate(candidate.rewrite.plan, relations, extracted)
        assert actual == expected, candidate.id
        assert candidate.rewrite.plan.outputs == plan.outputs
    assert plan.to_dict() == before
    assert expected["selected"][:2] == relations["R"][:2]  # Duplicate values, distinct original rows.


@pytest.mark.parametrize("empty", ["left", "null_keys", "source", "extraction"])
def test_empty_and_null_inputs_preserve_outer_rows(empty, relations, extracted):
    if empty == "left":
        relations["L"] = []
    elif empty == "null_keys":
        relations["L"] = [{"code": None, "label": "unknown"}] * 2
    elif empty == "source":
        relations["R"] = []
    else:
        extracted = {}
    plan = demo_plan()
    optimized = optimize(plan).plan
    actual, visits = evaluate(optimized, relations, extracted)
    expected, _ = evaluate(plan, relations, extracted)
    assert actual == expected
    if empty in {"left", "null_keys"}:
        restricted = next(n.id for n in optimized.nodes.values() if n.params.get("restriction"))
        assert (visits[restricted] == 0) == (empty == "left")


def test_restriction_without_project_and_with_helper_name_collisions(relations, extracted):
    plan = demo_plan()
    plan.nodes["records"].params["columns"] += ["_join_key", "_allowed_keys"]
    for row in relations["R"]:
        row.update(_join_key="original", _allowed_keys=["original"])
    plan.nodes["match"].inputs = ("requirements", "extract")
    plan.nodes["match"].params["keys"] = [
        (expr("remove_hyphens", col("code")), expr("remove_hyphens", col("code")))
    ]
    plan.outputs = {"result": "match"}
    plan.prune()
    result = optimize(plan, RESTRICTION)
    restricted = next(n for n in result.plan.nodes.values() if n.params.get("restriction"))
    assert restricted.params["restriction"]["allowed_field"] == "_allowed_keys_1"
    assert evaluate(result.plan, relations, extracted)[0] == evaluate(plan, relations, extracted)[0]


def test_filter_fusion_shares_one_classification_and_preserves_all_consumers(relations, extracted):
    plan = demo_plan()
    plan.add("both", "UnionAll", "condition_a", "condition_b")
    plan.outputs.update(both="both", all_rows="records", second="condition_b")
    result = optimize(plan, FUSION)
    classifiers = [n for n in result.plan.nodes.values() if n.params.get("classification")]
    assert len(classifiers) == 1
    assert all(result.plan.nodes[k].op == "SemiJoin" for k in ["condition_a", "condition_b"])
    actual, visits = evaluate(result.plan, relations, extracted)
    expected, _ = evaluate(plan, relations, extracted)
    assert actual == expected
    assert visits[classifiers[0].id] == len(relations["R"])


def test_fusion_is_not_bound_to_three_filters_or_specific_node_names():
    count = 4
    plan = Plan()
    plan.add(
        "arbitrary_source",
        "Scan",
        relation="anything",
        columns=["identity", "value"],
        unique_keys=[["identity"]],
    )
    for index in range(count):
        node = f"predicate_{100 + index}"
        plan.add(node, "SemFilter", "arbitrary_source", instruction=f"Condition {index}", fields=["value"])
        plan.outputs[node] = node
    result = optimize(plan, FUSION)
    classifier = next(n for n in result.plan.nodes.values() if n.params.get("classification"))
    spec = classifier.params["classification"]
    assert spec["min_records"] == spec["max_records"] == count
    Draft202012Validator.check_schema(classifier.params["answer_schema"])
    records = classifier.params["answer_schema"]["properties"]["records"]
    assert records["minItems"] == records["maxItems"] == count
    assert [c["instruction"] for c in spec["conditions"]] == [f"Condition {i}" for i in range(count)]
    assert len([n for n in result.plan.nodes.values() if n.op == "SemiJoin"]) == count


def test_fusion_uses_composite_key_and_avoids_output_name_collisions():
    plan = Plan()
    plan.add(
        "input",
        "Scan",
        columns=["tenant", "id", "decision", "predicate_id", "reason", "evidence"],
        unique_keys=[["tenant", "id"]],
    )
    for name in ["first", "second"]:
        plan.add(name, "SemFilter", "input", instruction=name, fields=["decision"])
        plan.outputs[name] = name
    result = optimize(plan, FUSION)
    classifier = next(n for n in result.plan.nodes.values() if n.params.get("classification"))
    assert set(classifier.params["record_schema"]["properties"]).isdisjoint(plan.schemas()["input"])
    assert result.plan.nodes["first"].params["keys"] == [
        (col("tenant"), col("tenant")),
        (col("id"), col("id")),
    ]


@pytest.mark.parametrize("change", ["no_key", "model", "fields", "parent", "media", "strategy", "budget"])
def test_incompatible_filters_are_not_fused(change):
    plan = demo_plan()
    options = {}
    if change == "no_key":
        plan.nodes["records"].params["unique_keys"] = []
    elif change == "parent":
        plan.add("copy", "Scan", **plan.nodes["records"].params)
        plan.nodes["condition_b"].inputs = ("copy",)
    elif change == "budget":
        options["max_instruction_chars"] = 1
    else:
        plan.nodes["condition_b"].params[change] = {
            "model": "different",
            "fields": ["text"],
            "media": {},
            "strategy": "text",
        }[change]
        if change == "media":
            plan.nodes["condition_b"].params["fields"] = ["text"]
    result = optimize(plan, FUSION, **options)
    assert not result.applied
    assert result.skipped


@pytest.mark.parametrize("exposed", ["extract", "pack", "alias"])
def test_full_result_consumer_blocks_key_restriction(exposed):
    plan = demo_plan()
    plan.outputs["full_result"] = exposed
    result = optimize(plan, RESTRICTION)
    assert not result.applied
    assert "another consumer" in result.skipped[0]["reason"]


@pytest.mark.parametrize("change", ["opt_in", "source_field", "null_safe", "multiple_keys", "project_value"])
def test_unsafe_key_restrictions_are_rejected(change):
    plan = demo_plan()
    join = plan.nodes["match"]
    if change == "opt_in":
        plan.nodes["extract"].params.pop("key_filterable")
    elif change == "source_field":
        join.params["keys"] = [(col("code"), col("item.source"))]
    elif change == "null_safe":
        join.params["null_safe"] = True
    elif change == "multiple_keys":
        join.params["keys"].append((col("label"), col("item.value")))
    else:
        plan.nodes["pack"].params["fields"]["record"] = record(code=literal("fixed"), value=col("value"))
    result = optimize(plan, RESTRICTION)
    assert not result.applied
    assert result.skipped


def test_dependency_cycle_is_not_introduced():
    plan = demo_plan()
    plan.nodes["match"].inputs = ("extract", "extract")
    plan.nodes["match"].params["keys"] = [(col("code"), col("code"))]
    plan.outputs = {"result": "match"}
    plan.prune()
    result = optimize(plan, RESTRICTION)
    assert not result.applied
    assert "cycle" in result.skipped[0]["reason"]


def test_cascade_only_changes_eligible_execution_properties():
    plan = demo_plan()
    before = copy.deepcopy(plan.to_dict())
    result = optimize(plan, CASCADE)
    assert {c["nodes"][0] for c in result.applied} == {"condition_a", "condition_b"}
    for key in plan.nodes:
        assert result.plan.nodes[key].inputs == plan.nodes[key].inputs
    assert result.plan.nodes["extract"].params["strategy"] == "image"
    assert (
        result.plan.nodes["condition_a"].params["instruction"]
        == plan.nodes["condition_a"].params["instruction"]
    )
    assert plan.to_dict() == before
    plan.nodes["condition_a"].params["media"]["image"]["text_available"] = False
    plan.nodes["condition_b"].params["strategy"] = "text"
    assert not optimize(plan, CASCADE).applied


def test_candidates_deduplicate_inapplicable_rules_and_rewriting_is_idempotent():
    simple = Plan()
    simple.add("r", "Scan", columns=["x"])
    simple.outputs = {"result": "r"}
    variants = candidates(simple)
    assert [v.duplicate_of for v in variants] == [None] + ["V0"] * 7
    once = optimize(demo_plan()).plan
    twice = optimize(once).plan
    assert twice.fingerprint() == once.fingerprint()


def test_json_roundtrip_and_invalid_dags():
    plan = optimize(demo_plan()).plan
    restored = Plan.from_dict(json.loads(json.dumps(plan.to_dict())))
    assert restored.fingerprint() == plan.fingerprint()
    broken = demo_plan()
    broken.nodes["records"].inputs = ("extract",)
    with pytest.raises(ValueError, match="Cycle"):
        broken.validate()
    broken = demo_plan()
    broken.nodes["condition_a"].inputs = ("missing",)
    with pytest.raises(ValueError, match="Missing"):
        broken.validate()
    broken = demo_plan()
    broken.nodes["condition_a"].params["fields"] = ["not_in_schema"]
    with pytest.raises(ValueError, match="Missing semantic input"):
        broken.validate()
    broken = demo_plan()
    broken.nodes["pack"].params["fields"] = {"x": expr("arbitrary_python", col("rid"))}
    with pytest.raises(ValueError, match="Unsupported expression"):
        broken.validate()
    payload = demo_plan().to_dict()
    payload["nodes"].append(payload["nodes"][0])
    with pytest.raises(ValueError, match="Duplicate"):
        Plan.from_dict(payload)


def test_preview_and_cli_never_construct_model_or_source_clients(monkeypatch, tmp_path, capsys):
    from bkms.codex import CodexClient
    from bkms.source import PageSource

    def forbidden(*args, **kwargs):
        raise AssertionError("Optimizer must not call a model or read/render the source")

    monkeypatch.setattr(CodexClient, "__init__", forbidden)
    monkeypatch.setattr(PageSource, "__init__", forbidden)
    report, markdown = preview(demo_plan())
    assert report["model_calls"] == 0 and report["cost_estimated"] is False
    assert "SelectDecision" not in markdown and "Attach" not in markdown
    main(["--demo", "--out", str(tmp_path)])
    first = json.loads(capsys.readouterr().out)
    main(["--plan", str(tmp_path / "original.json")])
    second = json.loads(capsys.readouterr().out)
    assert first == second
    assert len(json.loads((tmp_path / "candidates.json").read_text())["candidates"]) == 8


def test_rewrites_carry_unselected_source_fields_to_later_projects(relations, extracted):
    plan = demo_plan()
    plan.nodes["records"].params["columns"] += ["provenance", "later_text"]
    for row in relations["R"]:
        row.update(provenance={"source": f"file-{row['rid']}", "tags": ["original"]}, later_text="keep me")
    plan.nodes["pack"].params["fields"]["record"] = record(
        code=col("code"),
        value=col("value"),
        source=col("rid"),
        provenance=col("provenance"),
        annotation=col("later_text"),
    )
    baseline, _ = evaluate(plan, relations, extracted)
    original_schemas = plan.schemas()
    for candidate in candidates(plan):
        rewritten = candidate.rewrite.plan
        before_diagram = rewritten.to_dict()
        rewritten.mermaid()
        assert rewritten.to_dict() == before_diagram
        assert {key: rewritten.schemas()[key] for key in original_schemas} == original_schemas
        actual, _ = evaluate(rewritten, relations, extracted)
        assert actual == baseline
        assert actual["matched"][0]["item"]["provenance"] == relations["R"][0]["provenance"]
        assert actual["matched"][0]["item"]["annotation"] == "keep me"
        for node in rewritten.nodes.values():
            if node.op in {"SemFilter", "SemExtract"}:
                assert {"provenance", "later_text"}.isdisjoint(node.params["fields"])


def test_rewrite_rejects_intermediate_column_loss_even_when_final_schema_matches(monkeypatch):
    from bkms.optimizer import rules

    plan = demo_plan()
    plan.nodes["records"].params["columns"].append("trace")
    plan.outputs = {"result": "summary"}

    def broken_rewrite(result, limit):
        result.plan.nodes["records"].params["columns"].remove("trace")

    monkeypatch.setattr(rules, "_filter_fusion", broken_rewrite)
    with pytest.raises(ValueError, match="carried columns at records"):
        optimize(plan, FUSION)


def test_input_field_labels_cover_logical_operators_without_changing_schemas():
    plan = Plan()
    plan.add("r", "Scan", columns=["id", "text", "metadata", "later"])
    plan.add(
        "project",
        "Project",
        "r",
        fields={
            "renamed": record(label=col("text"), code=col("metadata.code")),
            "constant": literal(None),
        },
    )
    plan.add("select", "Select", "r", predicate=expr("eq", col("metadata.code"), literal("A")))
    plan.add("distinct", "Distinct", "select", keys=["id"])
    plan.add("aggregate", "Aggregate", "distinct", collect=col("metadata.code"), **{"as": "codes"})
    plan.add("cross", "CrossJoin", "r", "aggregate")
    plan.add("union", "UnionAll", "r", "select")
    for operator in ("Join", "LeftJoin", "SemiJoin"):
        plan.add(operator, operator, "r", "r", keys=[(col("id"), col("metadata.code"))])
        assert plan.input_fields(operator, 0) == ("id",)
        assert plan.input_fields(operator, 1) == ("metadata.code",)
    plan.add("constant", "Project", "r", fields={"x": literal(1)})
    plan.outputs = {key: key for key in plan.nodes}
    before = plan.to_dict()
    assert plan.input_fields("project") == ("text", "metadata.code")
    assert plan.input_fields("select") == ("metadata.code",)
    assert plan.input_fields("distinct") == ("id",)
    assert plan.input_fields("aggregate") == ("metadata.code",)
    assert plan.input_fields("cross", 0) == ("id", "text", "metadata", "later")
    assert plan.input_fields("cross", 1) == ("codes",)
    assert plan.input_fields("union", 1) == ("id", "text", "metadata", "later")
    assert plan.input_fields("constant") == ()
    assert '-->|"text, metadata.code"|' in plan.mermaid()
    assert " --> n" in plan.mermaid()  # A constant Project does not read any input field.
    assert plan.to_dict() == before
    assert plan.schemas()["select"] == plan.schemas()["r"]
    assert plan.schemas()["distinct"] == plan.schemas()["r"]
    assert plan.schemas()["SemiJoin"] == plan.schemas()["r"]
