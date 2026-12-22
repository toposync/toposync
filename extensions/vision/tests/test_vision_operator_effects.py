"""Persistence and sensor publication must not be shared as ordinary observations."""

import pytest

from toposync.runtime.config_store import Pipeline
from toposync.runtime.pipelines import GraphCompileError, OperatorRegistry, PipelineGraphCompiler
from toposync.runtime.pipelines.shared_runtime import build_merged_pipeline_plan
from toposync.runtime.pipelines.templates import build_pipeline_graph_v2
from toposync_ext_vision.pipelines import register_vision_pipeline_operators


@pytest.mark.parametrize(
    ("operator", "key", "reusable"),
    [
        ("vision.visual_state", "visual_state", False),
        ("vision.recognize_identity", "recognition", False),
        ("vision.identity_context", "identity_binding", True),
        ("vision.associate_entities", "association", True),
    ],
)
def test_scoped_vision_result_reuse_respects_external_effects(operator, key, reusable):
    registry = OperatorRegistry()
    register_vision_pipeline_operators(registry)
    registry.register_operator(
        operator_id="test.video",
        inputs=[],
        outputs=[{"name": "out"}],
        output_modalities=["video"],
        produces_payload_keys=["subject"],
    )
    compiler = PipelineGraphCompiler(registry)
    config = registry.get(operator).definition.defaults.copy()
    if operator == "vision.associate_entities":
        config.update(scope="entry", sources=[{"camera_id": "entry", "source_id": "stream"}])
    if operator in {"vision.identity_context", "vision.recognize_identity"}:
        config["enabled"] = True
    pipelines = [
        Pipeline(
            name=name,
            graph=build_pipeline_graph_v2(
                graph_uid=name,
                nodes=[
                    {"id": "video", "operator": "test.video"},
                    {
                        "id": "analysis",
                        "operator": operator,
                        "config": config,
                        "state": {"resource_owner": "entry", "resource_partition": "stream"},
                    },
                ],
                edges=[
                    {
                        "from": {"node": "video", "port": "out"},
                        "to": {"node": "analysis", "port": "in"},
                        "traffic": {"modality": "video"},
                    }
                ],
            ),
        )
        for name in ("first", "second")
    ]
    plan = build_merged_pipeline_plan(compiler.compile_many(pipelines))
    operators = [node.operator_id for node in plan.merged_pipeline.nodes]
    assert operators.count("test.video") == 1
    assert operators.count(operator) == (1 if reusable else 2)
    pipelines[0].graph.setdefault("meta", {})["outputs"] = [
        {
            "key": "entry.result",
            "node_uid": "analysis",
            "contract": {"version": 1, "payload_keys": [key]},
            "production_scope": "entry",
            "state_owner": "entry",
            "state_partition": "stream",
        }
    ]
    if reusable:
        compiler.compile_many([pipelines[0]])
    else:
        with pytest.raises(GraphCompileError, match="effect"):
            compiler.compile_many([pipelines[0]])
