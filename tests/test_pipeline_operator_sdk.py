from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field
import pytest

from toposync.runtime.config_store import Pipeline
from toposync.runtime.pipelines import (
    GraphCompileError,
    OperatorConfigValidationError,
    OperatorRegistry,
    PipelineGraphCompiler,
)
from toposync.runtime.pipelines.recommendations import analyze_compiled_pipeline


class ThresholdConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    threshold: float = Field(default=0.25, ge=0.0, le=1.0)


def _graph_v2(*, uid: str, nodes: list[dict], edges: list[dict]) -> dict:
    return {
        "schema_version": 2,
        "uid": uid,
        "nodes": [{"uid": f"{uid}_node_{node['id']}", **node} for node in nodes],
        "edges": [
            {"uid": edge.get("uid", f"{uid}_edge_{index:03d}"), **edge}
            for index, edge in enumerate(edges)
        ],
    }


def test_operator_registry_validates_config_defaults() -> None:
    registry = OperatorRegistry()
    registry.register_operator(
        operator_id="test.source",
        config_model=ThresholdConfig,
        inputs=[],
        outputs=[{"name": "out"}],
        defaults={"threshold": 0.3},
        capabilities=["source"],
    )

    normalized = registry.normalize_config("test.source", {})
    assert normalized == {"threshold": 0.3}

    normalized = registry.normalize_config("test.source", {"threshold": 0.9})
    assert normalized == {"threshold": 0.9}

    with pytest.raises(OperatorConfigValidationError):
        registry.normalize_config("test.source", {"threshold": 2.0})


def test_pipeline_compiler_detects_reusable_signatures_across_pipelines() -> None:
    registry = OperatorRegistry()
    registry.register_operator(
        operator_id="test.source",
        config_model=ThresholdConfig,
        inputs=[],
        outputs=[{"name": "out"}],
        defaults={"threshold": 0.4},
        capabilities=["source"],
    )
    registry.register_operator(
        operator_id="test.filter",
        config_model=ThresholdConfig,
        inputs=[{"name": "in", "required": True}],
        outputs=[{"name": "out"}],
        defaults={"threshold": 0.6},
        capabilities=["heavy_compute"],
    )
    compiler = PipelineGraphCompiler(registry)

    graph_one = _graph_v2(
        uid="reusable_one",
        nodes=[
            {"id": "source_a", "operator": "test.source", "config": {"threshold": 0.4}},
            {"id": "filter_a", "operator": "test.filter", "config": {"threshold": 0.8}},
        ],
        edges=[
            {"from": {"node": "source_a", "port": "out"}, "to": {"node": "filter_a", "port": "in"}}
        ],
    )
    graph_two = _graph_v2(
        uid="reusable_two",
        nodes=[
            {"id": "source_b", "operator": "test.source", "config": {"threshold": 0.4}},
            {"id": "filter_b", "operator": "test.filter", "config": {"threshold": 0.8}},
        ],
        edges=[
            {"from": {"node": "source_b", "port": "out"}, "to": {"node": "filter_b", "port": "in"}}
        ],
    )
    pipelines = [
        Pipeline(name="pipeline_a", graph=graph_one),
        Pipeline(name="pipeline_b", graph=graph_two),
    ]
    report = compiler.compile_many(pipelines)
    assert len(report.pipelines) == 2
    assert report.shared_signatures
    assert any(len(occurrences) == 2 for occurrences in report.shared_signatures.values())


def test_pipeline_compiler_cancel_check_interrupts_compile_many() -> None:
    registry = OperatorRegistry()
    registry.register_operator(
        operator_id="test.source",
        config_model=ThresholdConfig,
        inputs=[],
        outputs=[{"name": "out"}],
        defaults={"threshold": 0.4},
        capabilities=["source"],
    )
    registry.register_operator(
        operator_id="test.filter",
        config_model=ThresholdConfig,
        inputs=[{"name": "in", "required": True}],
        outputs=[{"name": "out"}],
        defaults={"threshold": 0.6},
    )
    nodes = [{"id": "source", "operator": "test.source", "config": {}}]
    edges = []
    previous = "source"
    for index in range(64):
        node_id = f"filter_{index:02d}"
        nodes.append({"id": node_id, "operator": "test.filter", "config": {}})
        edges.append(
            {"from": {"node": previous, "port": "out"}, "to": {"node": node_id, "port": "in"}}
        )
        previous = node_id

    cancel_checks = 0

    def cancel_check() -> None:
        nonlocal cancel_checks
        cancel_checks += 1
        if cancel_checks >= 8:
            raise RuntimeError("cancelled")

    with pytest.raises(RuntimeError, match="cancelled"):
        PipelineGraphCompiler(registry).compile_many(
            [
                Pipeline(
                    name="cancel_compile",
                    graph=_graph_v2(uid="cancel_compile", nodes=nodes, edges=edges),
                )
            ],
            cancel_check=cancel_check,
        )
    assert cancel_checks >= 8


def test_pipeline_recommendations_cancel_check_interrupts_analysis() -> None:
    registry = OperatorRegistry()
    registry.register_operator(
        operator_id="test.source",
        config_model=ThresholdConfig,
        inputs=[],
        outputs=[{"name": "out"}],
        defaults={"threshold": 0.4},
        capabilities=["source"],
    )
    registry.register_operator(
        operator_id="test.filter",
        config_model=ThresholdConfig,
        inputs=[{"name": "in", "required": True}],
        outputs=[{"name": "out"}],
        defaults={"threshold": 0.6},
    )
    pipeline = Pipeline(
        name="cancel_recommendations",
        graph=_graph_v2(
            uid="cancel_recommendations",
            nodes=[
                {"id": "source", "operator": "test.source", "config": {}},
                {"id": "filter", "operator": "test.filter", "config": {}},
            ],
            edges=[
                {"from": {"node": "source", "port": "out"}, "to": {"node": "filter", "port": "in"}}
            ],
        ),
    )
    compiled = PipelineGraphCompiler(registry).compile_pipeline(pipeline)
    cancel_checks = 0

    def cancel_check() -> None:
        nonlocal cancel_checks
        cancel_checks += 1
        if cancel_checks >= 3:
            raise RuntimeError("cancelled")

    with pytest.raises(RuntimeError, match="cancelled"):
        analyze_compiled_pipeline(pipeline=compiled, registry=registry, cancel_check=cancel_check)
    assert cancel_checks >= 3


def test_pipeline_compiler_rejects_unknown_operator_and_cycle() -> None:
    registry = OperatorRegistry()
    registry.register_operator(
        operator_id="test.node",
        config_model=ThresholdConfig,
        inputs=[{"name": "in", "required": True}],
        outputs=[{"name": "out"}],
        defaults={"threshold": 0.1},
    )
    compiler = PipelineGraphCompiler(registry)

    unknown_operator_graph = _graph_v2(
        uid="unknown_operator",
        nodes=[{"id": "a", "operator": "test.missing", "config": {}}],
        edges=[],
    )
    with pytest.raises(GraphCompileError):
        compiler.compile_pipeline(Pipeline(name="missing_op", graph=unknown_operator_graph))

    cycle_graph = _graph_v2(
        uid="cycle",
        nodes=[
            {"id": "a", "operator": "test.node", "config": {}},
            {"id": "b", "operator": "test.node", "config": {}},
        ],
        edges=[
            {"from": {"node": "a", "port": "out"}, "to": {"node": "b", "port": "in"}},
            {"from": {"node": "b", "port": "out"}, "to": {"node": "a", "port": "in"}},
        ],
    )
    with pytest.raises(GraphCompileError):
        compiler.compile_pipeline(Pipeline(name="cyclic_graph", graph=cycle_graph))


def test_operator_registry_adds_purity_capability() -> None:
    registry = OperatorRegistry()
    registry.register_operator(
        operator_id="test.pure_node",
        inputs=[],
        outputs=[{"name": "out"}],
        defaults={},
        share_strategy="by_signature",
    )
    registry.register_operator(
        operator_id="test.side_effect_node",
        state_kind="external_side_effect",
        inputs=[{"name": "in", "required": True}],
        outputs=[{"name": "out"}],
        defaults={},
        share_strategy="never",
    )

    pure = registry.get("test.pure_node")
    assert pure is not None
    assert "pure" in set(pure.definition.capabilities)
    assert "side_effect" not in set(pure.definition.capabilities)

    side_effect = registry.get("test.side_effect_node")
    assert side_effect is not None
    assert "side_effect" in set(side_effect.definition.capabilities)
    assert "pure" not in set(side_effect.definition.capabilities)


def test_operator_registry_preserves_explicit_empty_outputs() -> None:
    registry = OperatorRegistry()
    registry.register_operator(
        operator_id="test.sink",
        inputs=[{"name": "in", "required": True}],
        outputs=[],
        defaults={},
        share_strategy="never",
    )

    sink = registry.get("test.sink")
    assert sink is not None
    assert sink.definition.outputs == []


def test_operator_registry_preserves_expression_hints() -> None:
    registry = OperatorRegistry()
    registry.register_operator(
        operator_id="test.hinted",
        inputs=[{"name": "in", "required": True}],
        outputs=[{"name": "out"}],
        defaults={},
        expression_hints=[
            {
                "kind": "payload_path",
                "path": "payload.motion.score",
                "type": "number",
                "description": "Motion score emitted by the operator.",
                "examples": ["payload.motion.score > 0.2"],
            },
            {
                "kind": "metadata_path",
                "path": "metadata.motion_gate_open",
                "type": "boolean",
                "description": "Gate-open state copied into metadata.",
            },
            {
                "kind": "artifact_name",
                "value": "main",
                "description": "Default artifact emitted by the operator.",
            },
        ],
    )

    hinted = registry.get("test.hinted")
    assert hinted is not None
    dumped = [item.model_dump(mode="json") for item in hinted.definition.expression_hints]
    assert dumped == [
        {
            "kind": "payload_path",
            "path": "payload.motion.score",
            "value": None,
            "type": "number",
            "description": "Motion score emitted by the operator.",
            "examples": ["payload.motion.score > 0.2"],
            "enum_values": [],
        },
        {
            "kind": "metadata_path",
            "path": "metadata.motion_gate_open",
            "value": None,
            "type": "boolean",
            "description": "Gate-open state copied into metadata.",
            "examples": [],
            "enum_values": [],
        },
        {
            "kind": "artifact_name",
            "path": None,
            "value": "main",
            "type": "",
            "description": "Default artifact emitted by the operator.",
            "examples": [],
            "enum_values": [],
        },
    ]


def test_operator_registry_preserves_ui_metadata() -> None:
    registry = OperatorRegistry()
    registry.register_operator(
        operator_id="test.ui_node",
        inputs=[{"name": "in", "required": True}],
        outputs=[{"name": "out"}],
        defaults={},
        ui={
            "pipeline_group": "Vision",
            "pipeline_level": "BASIC",
            "pipeline_order": "42",
            "aliases": ["Detect", "detect", " Objects "],
        },
    )

    registered = registry.get("test.ui_node")
    assert registered is not None
    assert registered.definition.ui is not None
    assert registered.definition.ui.model_dump(mode="json") == {
        "pipeline_group": "vision",
        "pipeline_level": "basic",
        "pipeline_order": 42.0,
        "aliases": ["Detect", "Objects"],
    }


def test_operator_diagnostics_are_collected_as_pipeline_alerts() -> None:
    registry = OperatorRegistry()
    captured_context: dict = {}

    registry.register_operator(
        operator_id="test.source",
        inputs=[],
        outputs=[{"name": "out"}],
        defaults={},
        capabilities=["source"],
    )

    def collect_diagnostics(config: dict, context: dict) -> list[dict]:
        captured_context.update(context)
        return [
            {
                "severity": "error",
                "code": "test_diagnostic_not_ready",
                "message": f"Diagnostic operator is not ready in {context['scope']}.",
                "suggestion": "Fix the diagnostic operator configuration.",
            }
        ]

    registry.register_operator(
        operator_id="test.diagnostic",
        inputs=[{"name": "in", "required": True}],
        outputs=[],
        defaults={},
        share_strategy="never",
        diagnostics_factory=collect_diagnostics,
    )

    compiled = PipelineGraphCompiler(registry).compile_pipeline(
        Pipeline(
            name="diagnostics",
            graph=_graph_v2(
                uid="diagnostics",
                nodes=[
                    {"id": "source", "operator": "test.source", "config": {}},
                    {"id": "diagnostic", "operator": "test.diagnostic", "config": {}},
                ],
                edges=[
                    {
                        "uid": "edge_source_diagnostic",
                        "from": {"node": "source", "port": "out"},
                        "to": {"node": "diagnostic", "port": "in"},
                        "traffic": {
                            "modality": "data.event",
                            "semantic_class": "event",
                            "continuous": False,
                            "loss_tolerance": "lossless",
                        },
                    }
                ],
            ),
        )
    )
    alerts = analyze_compiled_pipeline(
        pipeline=compiled, registry=registry, context={"scope": "test"}
    )

    assert any(
        alert.severity == "error"
        and alert.code == "test_diagnostic_not_ready"
        and alert.node_id == "diagnostic"
        and alert.operator_id == "test.diagnostic"
        for alert in alerts
    )
    assert captured_context["node_id"] == "diagnostic"
    assert captured_context["operator_id"] == "test.diagnostic"
    [incoming_edge] = captured_context["incoming_edges"]
    assert incoming_edge["uid"] == "edge_source_diagnostic"
    assert incoming_edge["from"] == {"node": "source", "port": "out"}
    assert incoming_edge["to"] == {"node": "diagnostic", "port": "in"}
    assert incoming_edge["traffic"] == {
        "modality": "data.event",
        "semantic_class": "event",
        "continuous": False,
        "loss_tolerance": "lossless",
    }
