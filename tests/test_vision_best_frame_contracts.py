"""Cross-extension contracts for the selector, independent of camera or detector hardware."""

import pytest
from toposync_ext_cameras.pipelines import register_camera_pipeline_operators
from toposync_ext_vision.pipelines.operators import register_vision_pipeline_operators

from toposync.runtime.config_store import Pipeline
from toposync.runtime.pipelines import OperatorRegistry, register_builtin_operators
from toposync.runtime.pipelines.distributed.plan import (
    build_distributed_graphs,
    required_operator_configs,
)
from toposync.runtime.pipelines.operator_registry import OperatorConfigValidationError
from toposync.runtime.pipelines.preview import (
    PipelinePreviewError,
    prepare_preview_pipeline,
)
from toposync.runtime.pipelines.result_references import ResultOutput, _validate_contract
from toposync.runtime.pipelines.templates import build_pipeline_graph_v2

SELECTOR = "vision.best_frame"


@pytest.fixture(scope="module")
def registry():
    registry = OperatorRegistry()
    register_builtin_operators(registry)
    register_camera_pipeline_operators(registry)
    register_vision_pipeline_operators(registry)
    return registry


def pipeline(*steps):
    nodes = [{"id": "source", "operator": "camera.source", "config": {"fps": 10}}]
    nodes.extend(
        {"id": name, "operator": operator, "config": config} for name, operator, config in steps
    )
    graph = build_pipeline_graph_v2(
        graph_uid="best_frame",
        nodes=nodes,
        edges=[
            {"from": {"node": a["id"], "port": "out"}, "to": {"node": b["id"], "port": "in"}}
            for a, b in zip(nodes, nodes[1:])
        ],
    )
    return Pipeline(name="best_frame", graph=graph)


@pytest.mark.parametrize(
    "strategy,policy,first",
    [
        ("visual", "window", True),
        ("detections", "window", False),
        ("passage", "improvement", None),
    ],
)
def test_partial_profile_and_normalized_round_trip(registry, strategy, policy, first):
    config = registry.normalize_config(SELECTOR, {"strategy": strategy})
    assert config["policy"] == policy
    assert config["emit_first"] is first
    assert config["target_fps"] == (1 if policy == "window" else None)
    assert config["minimum_improvement"] == (0.05 if policy == "improvement" else None)
    assert ("stability" in config["weights"]) == (strategy == "visual")
    assert registry.normalize_config(SELECTOR, config) == config
    config = registry.normalize_config(SELECTOR, {"strategy": strategy, "policy": "score_only"})
    assert config["target_fps"] is None and config["minimum_improvement"] is None


@pytest.mark.parametrize(
    "settings",
    [
        {"policy": "improvement"},
        {"strategy": "detections", "region": "full"},
        {"strategy": "passage", "emit_first": False},
        {"policy": "score_only", "target_fps": 1},
        {"target_fps": float("nan")},
        {"maximum_age_ms": 49},
        {"weights": {"sharpness": float("inf")}},
        {"weights": {"exposure": -1, "sharpness": 2}},
        {"weights": {"sharpness": 0}},
        {"weights": {"confidence": 1}},
        {"strategy": "passage", "weights": {"stability": 1}},
        {"strategy": "passage", "minimum_improvement": 1.5},
    ],
)
def test_invalid_settings_fail_config_validation(registry, settings):
    with pytest.raises(OperatorConfigValidationError):
        registry.normalize_config(SELECTOR, settings)


def test_config_accepts_explicit_subset_and_keeps_zero_margin(registry):
    config = registry.normalize_config(
        SELECTOR,
        {
            "strategy": "passage",
            "minimum_improvement": 0,
            "weights": {"size": 1, "confidence": 3},
        },
    )
    assert config["minimum_improvement"] == 0
    assert config["weights"]["size"] == 0.25
    assert config["weights"]["confidence"] == 0.75
    assert config["weights"]["sharpness"] == 0
    assert registry.normalize_config(SELECTOR, config) == config


def test_remote_requires_matching_signature_and_keeps_selection_before_storage(registry):
    source = pipeline(("choose", SELECTOR, {}), ("store", "core.store_images", {}))
    signatures = required_operator_configs([source], registry)
    assert signatures[SELECTOR] == registry.get(SELECTOR).config_signature
    context = {"processing_server_id": "worker", "processing_server_status": {}}
    assert [d.code for d in registry.collect_diagnostics(SELECTOR, {}, context)] == [
        "processing_operator_incompatible"
    ]
    context["processing_server_status"]["operator_config_signatures"] = signatures
    assert not registry.collect_diagnostics(SELECTOR, {}, context)
    distributed = build_distributed_graphs(source, registry)
    assert SELECTOR in {n["operator"] for n in distributed.processing_graph["nodes"]}
    assert "core.store_images" in {n["operator"] for n in distributed.origin_graph["nodes"]}


def test_preview_skips_window_without_relaxing_reference_capture(registry):
    source = pipeline(("choose", SELECTOR, {}))
    preview = prepare_preview_pipeline(pipeline=source, registry=registry)
    assert preview.graph["nodes"][1]["operator"] == "core.passthrough"
    with pytest.raises(PipelinePreviewError):
        prepare_preview_pipeline(pipeline=source, registry=registry, reference_capture=True)


@pytest.mark.parametrize("crop", [True, False])
def test_result_cannot_promise_an_image_on_every_event_update(registry, crop):
    steps = [
        ("detect", "vision.detect", {"emit_mode": "annotate"}),
        ("track", "vision.track", {}),
        ("choose", SELECTOR, {"strategy": "passage"}),
    ]
    artifact = "main"
    if crop:
        artifact = "evidence"
        steps.append(
            (
                "crop",
                "vision.crop_objects",
                {
                    "output_artifact_name": artifact,
                    "missing_policy": "pass_through",
                },
            )
        )
    steps.append(("last", "core.passthrough", {}))
    source = pipeline(*steps)
    output = ResultOutput(
        key="camera.best",
        node_uid="last",
        production_scope="fixture",
        contract={"version": 1, "artifacts": [artifact]},
    )
    with pytest.raises(ValueError, match="not guaranteed"):
        _validate_contract(source.graph, "last", output, registry)
    output.contract.artifacts.clear()
    output.contract.optional_artifacts.append(artifact)
    _validate_contract(source.graph, "last", output, registry)


def test_consumer_deadline_is_known_before_selection_and_refreshed_on_rewire(registry):
    import asyncio
    from toposync.runtime.pipelines import PipelineGraphCompiler
    from toposync.runtime.pipelines.execution import PipelineRuntime
    from toposync.runtime.pipelines.flow_limiter import FlowLimiter

    def graph(*steps):
        return PipelineGraphCompiler(registry).compile_pipeline(
            pipeline(("best", SELECTOR, {"maximum_age_ms": 1500}), *steps)
        )

    async def check():
        detector = ("detect", "vision.detect", {"emit_mode": "annotate"})
        runtime = PipelineRuntime(graph(("gate", "camera.motion_gate", {}), detector), registry)
        try:
            context = runtime._context_by_node["best"]
            limiter = runtime._context_by_node["detect"].flow_limiter
            assert isinstance(limiter, FlowLimiter)
            assert context.downstream_max_packet_age_ms == limiter.profile.max_packet_age_ms == 1000
            assert runtime._runtime_by_node["best"].config.maximum_age_ms == 1500
            await runtime.reconcile(graph(("gate", "camera.motion_gate", {})))
            assert runtime._context_by_node["best"].downstream_max_packet_age_ms is None
        finally:
            await runtime.stop()

    asyncio.run(check())
