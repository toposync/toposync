import pytest

from toposync.runtime.config_store import Pipeline
from toposync.runtime.pipelines import (
    GraphCompileError,
    OperatorRegistry,
    PipelineGraphCompiler,
    register_builtin_operators,
)
from toposync.runtime.pipelines.recommendations import analyze_compiled_pipeline
from toposync.runtime.pipelines.templates import build_pipeline_graph_v2
from toposync_ext_cameras.pipelines import register_camera_pipeline_operators
from toposync_ext_vision.pipelines.operators import register_vision_pipeline_operators


@pytest.fixture(scope="module")
def registry():
    registry = OperatorRegistry()
    register_builtin_operators(registry)
    register_camera_pipeline_operators(registry)
    register_vision_pipeline_operators(registry)
    registry.register_operator(
        operator_id="test.side_input",
        inputs=[{"name": "in", "required": True}, {"name": "side", "required": True}],
        outputs=[{"name": "out"}, {"name": "reset", "preserves_input_contract": False}],
    )
    return registry


def node(identifier, operator, **config):
    return {"id": identifier, "operator": operator, "config": config}


def selector(**config):
    return node("best", "vision.best_frame", **config)


def edge(source, target, destination="in", origin="out"):
    item = {"from": {"node": source, "port": origin}, "to": {"node": target, "port": destination}}
    if source == "camera" and target != "best":
        item["traffic"] = {"modality": "video.frame", "semantic_class": "frame", "continuous": True}
    return item


def analyze(registry, *nodes, edges=None, all_alerts=False):
    if edges is None:
        edges = [edge(parent["id"], child["id"]) for parent, child in zip(nodes, nodes[1:])]
    graph = build_pipeline_graph_v2(graph_uid="selection", nodes=list(nodes), edges=edges)
    compiled = PipelineGraphCompiler(registry).compile_pipeline(
        Pipeline(name="selection", graph=graph)
    )
    context = {}
    alerts = analyze_compiled_pipeline(pipeline=compiled, registry=registry, context=context)
    assert "primary_path" not in context
    assert not [a for a in alerts if a.code == "operator_diagnostics_failed"]
    return alerts if all_alerts else [a for a in alerts if a.code.startswith("best_frame_")]


camera = node("camera", "camera.source", fps=10, password="do-not-expose")
detect = node("detect", "vision.detect", emit_mode="annotate")
track = node("track", "vision.track")
passage = selector(strategy="passage")
scenes = selector(strategy="detections")
store = node("store", "core.store_images")
notify = node("notify", "core.notify", stored_image_policy="latest_for_input")
silent = node("gate", "camera.motion_gate")
motion = node("gate", "camera.motion_gate", emit_when_idle=True)
sample = selector(region="full")
prepare = node("prepare", "vision.best_frame")


@pytest.mark.parametrize(
    "steps,code",
    [
        ([scenes], "requires_detections"),
        ([node("detect", "vision.detect"), scenes], "requires_detections"),
        ([detect, passage], "requires_tracking"),
        ([detect, track, node("group", "vision.group_events"), passage], "requires_tracking"),
        ([node("detect", "vision.detect"), sample], "event_input"),
        ([detect, track, sample], "event_input"),
        ([node("life", "core.lifecycle_from_boolean"), sample], "event_input"),
    ],
)
def test_missing_contract_blocks_activation(registry, steps, code):
    [alert] = analyze(registry, camera, *steps)
    assert (alert.code, alert.severity) == ("best_frame_" + code, "error")
    assert alert.node_id == "best"


@pytest.mark.parametrize(
    "steps",
    [
        [motion, prepare, detect, track, passage, store, notify],
        [
            motion,
            prepare,
            detect,
            track,
            passage,
            node(
                "crop",
                "vision.crop_objects",
                output_artifact_name="evidence",
                missing_policy="pass_through",
                fallback_to_detections=False,
            ),
            node("store", "core.store_images", input_artifact_name="evidence"),
            node(
                "notify",
                "core.notify",
                input_artifact_name="evidence",
                stored_image_policy="latest_for_input",
            ),
        ],
        [detect, scenes],
        [node("detect", "vision.detect", emit_mode="filter"), scenes],
        [silent, sample, detect, node("track", "vision.track", pause_when_gate_closed=False)],
        [detect, selector(policy="score_only", region="full"), track],
        [
            detect,
            track,
            selector(strategy="passage", policy="score_only"),
            node("notify", "core.notify"),
        ],
        [selector(maximum_age_ms=1000, region="full")],
    ],
)
def test_valid_paths_keep_controls_independent(registry, steps):
    alerts = analyze(registry, camera, *steps, all_alerts=True)
    assert not [alert for alert in alerts if alert.code.startswith("best_frame_")]
    if passage in steps:
        assert not [
            alert
            for alert in alerts
            if alert.code in ("store_images_missing_artifacts", "missing_required_artifacts")
        ]
        assert "store_images_without_rate_control" in {alert.code for alert in alerts}


def test_score_only_cannot_inherit_rate_settings(registry):
    config = registry.normalize_config("vision.best_frame", {"policy": "score_only"})
    for name in ("target_fps", "emit_first", "maximum_age_ms", "minimum_improvement"):
        assert config.get(name) is None
    assert not analyze(
        registry,
        camera,
        node("reduce", "core.fps_reducer", target_fps=1),
        selector(policy="score_only", region="full"),
        node("detect", "vision.detect", inference_interval_seconds=1),
    )


def test_compiler_still_owns_invalid_detector_topology(registry):
    with pytest.raises(GraphCompileError, match="annotate"):
        analyze(registry, camera, sample, node("detect", "vision.detect"), track)


@pytest.mark.parametrize(
    "steps,code,reason",
    [
        ([detect, sample], "after_detection", None),
        ([node("reduce", "core.fps_reducer", target_fps=2), sample], "serial_limits", None),
        ([sample, node("reduce", "core.throttle", interval_seconds=1)], "serial_limits", None),
        (
            [sample, node("detect", "vision.detect", inference_interval_seconds=0.5)],
            "detector_interval",
            None,
        ),
        ([detect, scenes, track], "tracking_gap", "between"),
        (
            [sample, detect, node("track", "vision.track", close_after_seconds=1)],
            "tracking_gap",
            "too_slow",
        ),
        ([silent, sample, detect, track], "tracking_gap", "idle"),
        (
            [motion, sample, node("detect", "vision.detect", emit_mode="filter"), track],
            "tracking_gap",
            "idle",
        ),
        ([selector(maximum_age_ms=100, region="full")], "age_window", None),
        ([selector(maximum_age_ms=1500, region="full"), detect], "detector_age", None),
        ([detect, track, store, passage], "evidence_path", "prior_store"),
        (
            [detect, track, passage, node("crop", "vision.crop_objects")],
            "evidence_path",
            "drops_packets",
        ),
        (
            [detect, track, passage, node("classify", "vision.classify_image")],
            "evidence_path",
            "needs_pixels",
        ),
        (
            [
                detect,
                track,
                passage,
                node("store", "core.store_images", input_artifact_name="other"),
            ],
            "evidence_path",
            "wrong_input",
        ),
        (
            [detect, track, passage, store, node("notify", "core.notify")],
            "evidence_path",
            "confidence",
        ),
    ],
)
def test_actionable_warnings(registry, steps, code, reason):
    [alert] = analyze(registry, camera, *steps)
    assert (alert.code, alert.severity) == ("best_frame_" + code, "warning")
    assert alert.suggestion
    assert alert.details.get("reason") == reason
    assert "do-not-expose" not in alert.model_dump_json()


def test_collision_and_prior_storage_remain_distinct(registry):
    [alert] = analyze(
        registry,
        camera,
        detect,
        track,
        node("old", "core.store_images", input_artifact_name="crop"),
        passage,
        node(
            "crop",
            "vision.crop_objects",
            output_artifact_name="crop",
            missing_policy="pass_through",
        ),
    )
    assert (alert.code, alert.severity) == ("best_frame_stored_key_collision", "error")


def test_motion_region_requires_matching_artifact(registry):
    [alert] = analyze(
        registry,
        camera,
        node("motion", "camera.motion_gate", input_artifact_name="detail"),
        selector(),
    )
    assert (alert.code, alert.severity) == ("best_frame_motion_fallback", "info")


def test_motion_boxes_are_only_verified_on_the_same_plane(registry):
    crop = node("crop", "camera.image_crop", right=50)
    [alert] = analyze(registry, camera, motion, crop, selector())
    assert alert.code == "best_frame_motion_fallback"
    assert not analyze(registry, camera, crop, motion, selector())


def test_two_selectors_do_not_duplicate_rate_advice(registry):
    [alert] = analyze(registry, camera, motion, prepare, selector())
    assert (alert.node_id, alert.code) == ("best", "best_frame_few_candidates")


def test_few_candidates_replaces_generic_serial_limit(registry):
    [alert] = analyze(registry, camera, node("low", "core.fps_reducer", target_fps=0.5), sample)
    assert alert.code == "best_frame_few_candidates"
    assert alert.details == {"related_node_id": "low", "input_fps": 0.5, "target_fps": 1}
    assert not analyze(registry, node("source", "camera.source"), sample)


def test_only_the_closest_detector_interval_is_relevant(registry):
    assert not analyze(
        registry,
        camera,
        sample,
        detect,
        node("next", "vision.detect", inference_interval_seconds=1),
    )


def test_join_requires_every_primary_branch(registry):
    inputs = [camera, detect, node("merge", "core.merge_streams"), scenes]
    edges = [
        edge("camera", "detect"),
        edge("detect", "merge", "left"),
        edge("camera", "merge", "right"),
        edge("merge", "best"),
    ]
    [alert] = analyze(registry, *inputs, edges=edges)
    assert alert.code == "best_frame_requires_detections"
    edges[2] = edge("second", "merge", "right")
    assert not analyze(
        registry,
        *inputs,
        node("second", "vision.detect", emit_mode="filter"),
        edges=edges + [edge("camera", "second")],
    )


def test_sibling_and_auxiliary_inputs_do_not_trigger_recommendations(registry):
    attach = node("join", "test.side_input")
    sibling = node("sibling", "vision.detect", inference_interval_seconds=1, emit_mode="annotate")
    edges = [
        edge("camera", "sibling"),
        edge("camera", "best"),
        edge("best", "join", "side"),
        edge("sibling", "join"),
        edge("join", "track"),
    ]
    assert not analyze(registry, camera, sibling, sample, attach, track, edges=edges)
    edges = [
        edge("camera", "sibling"),
        edge("camera", "join"),
        edge("sibling", "join", "side"),
        edge("join", "best"),
    ]
    [alert] = analyze(registry, camera, sibling, scenes, attach, edges=edges)
    assert alert.code == "best_frame_requires_detections"
    edges = [
        edge("camera", "detect"),
        edge("detect", "join"),
        edge("camera", "join", "side"),
        edge("join", "best", origin="reset"),
    ]
    [alert] = analyze(registry, camera, detect, scenes, attach, edges=edges)
    assert alert.code == "best_frame_requires_detections"
