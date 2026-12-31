"""Camera recipes for source-tracked objects and event-triggered local detection."""

from typing import Any

from toposync.runtime.pipelines.templates import build_pipeline_graph_v2

from .observation_categories import normalize_categories


OBJECT_RECIPES = ("external_objects", "event_detection")


def validate_disjoint_classes(external: list[str], local: list[str]) -> None:
    if set(normalize_categories(external)).intersection(normalize_categories(local)):
        raise ValueError("Choose each category for either external tracking or local detection")


def _edge(source: str, target: str, *, input_port: str, video: bool) -> dict[str, Any]:
    edge = {
        "from": {"node": source, "port": "out"},
        "to": {"node": target, "port": input_port},
    }
    if video:
        return {
            **edge,
            "traffic": {"modality": "video.frame", "semantic_class": "frame", "continuous": True},
            "queue": {"max_items": 1, "drop_policy": "latest_only"},
        }
    # A packet after tracking describes a single object. Two updates in the
    # same frame may concern different subjects and must never replace one another.
    return {
        **edge,
        "queue": {"max_items": 32, "drop_policy": "block"},
        "backpressure": {"mode": "block"},
        "lifecycle": {"compact_updates": False},
    }


def build_object_recipe(
    *,
    preset: str,
    graph_uid: str,
    camera_id: str,
    source_id: str,
    provider_id: str,
    binding_id: str,
    classes: list[str],
    composition_id: str,
    recording_reference: bool,
    detection_model_id: str,
    signals: list[str],
    min_long_px: int,
    min_short_px: int,
) -> dict[str, Any]:
    if preset not in OBJECT_RECIPES:
        raise ValueError("Unknown camera object recipe")

    provider = {"provider_id": provider_id, "binding_id": binding_id}
    source = {"camera_id": camera_id, "source_id": source_id}
    objective = {
        "objective_id": f"camera_objects:{graph_uid}",
        "kind": "object_activity",
        "scope": {"camera_ids": [camera_id]},
    }
    nodes: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []

    def add(
        node_id: str, operator: str, config: dict[str, Any], *, input_port: str = "in", video: bool = False,
    ) -> None:
        if nodes:
            edges.append(_edge(nodes[-1]["id"], node_id, input_port=input_port, video=video))
        nodes.append({"id": node_id, "operator": operator, "config": config})

    external = preset == "external_objects"
    if external:
        add("objects", "camera.tracked_objects", {**provider, **source, "classes": classes})
    else:
        add("gate", "camera.event_gate", {
            **provider, **source, "signals": signals, "match": "any", "hold_seconds": 0, "fail_open": False,
        })
        # Keep a brief observation window after the first usable frame, including
        # when a short signal ends while the video source is still connecting.
        add("source", "camera.source", {
            **source, "fps": 4.0, "gate_min_observation_seconds": 5.0,
        }, input_port="gate")
        add("detect", "vision.detect", {
            "model_id": detection_model_id, "categories": classes,
            "confidence_threshold": 0.25, "emit_mode": "annotate",
        }, video=True)
        if min_long_px or min_short_px:
            add("size", "vision.filter_size", {
                "min_long_px": min_long_px, "min_short_px": min_short_px,
            }, video=True)

    if composition_id:
        add("map", "camera.camera_mapping", {
            "camera_id": camera_id, "composition_id": composition_id,
        }, video=not external)

    if external:
        add("activity", "vision.tracked_object_activity", objective)
    else:
        add("track", "vision.track", {
            "tracker_id": "byte_world", "pause_when_gate_closed": False,
            "default_interval_seconds": 0.25, "use_world_anchor": "auto" if composition_id else "never",
        }, video=True)
        add("presence", "camera.frame_occurrence", {"categories": classes, "minimum_duration_seconds": 0})
        add("activity", "vision.activity_evidence", {})

    if recording_reference:
        add("recording", "camera.recording_reference", provider)
    add("occurrence", "core.record_occurrence", {
        **objective, "title": "Atividade de objetos", "captures_enabled": False, "enrich": False, "notice": "none",
    })
    return build_pipeline_graph_v2(graph_uid=graph_uid, nodes=nodes, edges=edges)
