from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .pipelines.postprocess import ImageCropConfig, ImageCropSnapshotBinding

from toposync.runtime.pipelines.templates import build_pipeline_graph_v2


NotificationPriority = Literal["low", "medium", "high"]

PERSON_STOPPED_OBJECT_CATEGORIES = ["person"]
VEHICLE_STOPPED_OBJECT_CATEGORIES = ["car", "truck", "bus", "motorcycle"]
PRESENCE_OBJECT_CATEGORIES = ["person", "dog", "cat"]
PERSON_VEHICLE_INTERACTION_OBJECT_CATEGORIES = [
    *PERSON_STOPPED_OBJECT_CATEGORIES,
    *VEHICLE_STOPPED_OBJECT_CATEGORIES,
]
STOPPED_DEFAULT_SPEED_THRESHOLD_MPS = 1.0 / 3.6
STOPPED_DEFAULT_MIN_STATIONARY_SECONDS = 1.25

PERSON_VEHICLE_INTERACTION_TARGET_FPS = 4.0
PERSON_VEHICLE_INTERACTION_ENTER_DISTANCE_METERS = 3.0
PERSON_VEHICLE_INTERACTION_EXIT_DISTANCE_METERS = 4.0
PERSON_VEHICLE_INTERACTION_DWELL_SECONDS = 4.0
PERSON_VEHICLE_INTERACTION_CLOSE_GRACE_SECONDS = 6.0
PERSON_VEHICLE_INTERACTION_STALE_TIMEOUT_SECONDS = 15.0

CAT_ACTIVITY_RECIPES = {
    "cat_litter_use": {
        "target": "A caixa de areia inteira e o gato associado, incluindo postura e patas",
        "condition": (
            "Há um gato dentro da caixa de areia com postura visível de uso ou ação de escavar/cobrir? "
            "Estar perto, passar ao lado, cheirar a borda ou evidência ocluída não confirma uso. "
            "Não inferir eliminação, saúde ou identidade. Responder falso se a ação não estiver visível."
        ),
        "title": "{{camera_name}}: atividade observável na caixa de areia",
    },
    "cat_drinking": {
        "target": "O bebedouro ou recipiente de água inteiro e a cabeça do gato associado",
        "condition": (
            "Há um gato com a boca junto à água e ação visível de beber? Proximidade, cheirar "
            "ou cabeça ocluída não confirma que está bebendo. Não inferir volume, saúde ou identidade. "
            "Responder falso se a ação não estiver visível."
        ),
        "title": "{{camera_name}}: gato com ação observável de beber",
    },
}


# Only these lifecycle outputs carry the location and close events required by PTZ.
PTZ_EVENT_OUTPUTS = {
    "people_quiet": ("group", "out"),
    "presence_area": ("group", "out"),
    "vehicle_stopped": ("stationary_event", "out"),
    "person_stopped": ("stationary_event", "out"),
    "person_vehicle_interaction": ("relation", "out"),
}


def attach_ptz_attention(
    graph: dict[str, Any], *, output: tuple[str, str], camera_id: str, source_id: str, composition_id: str,
) -> None:
    node, port = output
    if not any(item["id"] == node for item in graph["nodes"]):
        raise ValueError("Preset does not expose the configured PTZ event output")
    graph["nodes"].append(
        {
            "uid": "ptz_attention",
            "id": "ptz_attention",
            "operator": "ptz_attention.request",
            "config": {
                "camera_id": camera_id,
                "source_id": source_id,
                "composition_id": composition_id,
                "priority": 0,
                "hold_after_close_seconds": 8.0,
                "native_tracking_disabled_confirmed": True,
            },
        }
    )
    graph["edges"].append(
        {
            "uid": "edge_ptz_attention_request",
            "from": {"node": node, "port": port},
            "to": {"node": "ptz_attention", "port": "in"},
            "traffic": {
                "modality": "data.event",
                "semantic_class": "event",
                "continuous": False,
            },
            "queue": {"max_items": 16, "drop_policy": "block"},
            "backpressure": {"mode": "pause_upstream"},
        }
    )


def build_shared_camera_detection_nodes(
    *, camera_id: str, source_id: str, detection_model_id: str
) -> list[dict[str, Any]]:
    nodes = [
        {"id": "source", "operator": "camera.source",
         "config": {"camera_id": camera_id, "source_id": source_id, "fps": 4.0}},
        {"id": "motion", "operator": "camera.motion_gate",
         "config": {"threshold": 0.01, "activation_frames": 2, "hold_seconds": 6.0,
                    "emit_when_idle": True}},
        {"id": "cadence", "operator": "core.velocity_throttle",
         "config": {"moving_interval_seconds": 0.01, "stopped_interval_seconds": 1.0,
                    "key_field": "stream_id", "moving_field": "metadata.motion_gate_open",
                    "default_moving": True}},
        {"id": "motion_region", "operator": "camera.image_crop",
         "config": {"region_mode": "motion"}},
        {"id": "detect", "operator": "vision.detect",
         "config": {"model_id": detection_model_id,
                    "categories": [*PRESENCE_OBJECT_CATEGORIES, *VEHICLE_STOPPED_OBJECT_CATEGORIES],
                    "confidence_threshold": 0.25, "emit_mode": "annotate",
                    "use_image_region": True}},
    ]
    owner = f"camera-analysis:{camera_id}/{source_id}"
    for node in nodes:
        if node["id"] in {"motion", "cadence", "motion_region"}:
            node["state"] = {
                "resource_owner": owner,
                "resource_partition": "camera/source/stream",
            }
    return nodes


def build_visual_state_graph(*, camera_id: str, source_id: str, graph_uid: str, sensor_configuration: dict[str, Any]) -> dict[str, Any]:
    nodes = [
        {"id": "source", "operator": "camera.source",
         "config": {"camera_id": camera_id, "source_id": source_id, "fps": 8.0}},
        {"id": "motion", "operator": "camera.motion_gate",
         "config": {"threshold": 0.01, "activation_frames": 2, "hold_seconds": 6.0,
                    "emit_when_idle": True}},
        {"id": "cadence", "operator": "core.velocity_throttle",
         "config": {"moving_interval_seconds": 0.25, "stopped_interval_seconds": 0.5,
                    "key_field": "stream_id", "moving_field": "metadata.motion_gate_open",
                    "default_moving": True}},
        {"id": "sensor", "operator": "vision.visual_state", "config": sensor_configuration},
    ]
    return build_pipeline_graph_v2(graph_uid=graph_uid, nodes=nodes, edges=[
        {"from": {"node": source, "port": "out"}, "to": {"node": target, "port": "in"},
         "traffic": {"modality": "video.frame", "semantic_class": "frame", "continuous": True},
         "maxsize": 1, "drop_policy": "latest_only"}
        for source, target in [("source", "motion"), ("motion", "cadence"), ("cadence", "sensor")]
    ])


class CameraObservationRegion(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    left: float = Field(ge=0, le=100)
    top: float = Field(ge=0, le=100)
    right: float = Field(ge=0, le=100)
    bottom: float = Field(ge=0, le=100)
    snapshot_binding: ImageCropSnapshotBinding

    @model_validator(mode="after")
    def _validate_crop(self) -> CameraObservationRegion:
        ImageCropConfig.model_validate(self.model_dump())
        return self


def build_cat_activity_graph(
    *, preset: str, camera_id: str, source_id: str, graph_uid: str,
    notification_title: str = "", notification_description: str = "",
    notification_priority: NotificationPriority | None = None,
    observation_region: CameraObservationRegion | None = None,
) -> dict[str, Any]:
    recipe = CAT_ACTIVITY_RECIPES[preset]
    nodes = [
        {"id": "source", "operator": "camera.source", "config": {"camera_id": camera_id, "source_id": source_id}},
        {"id": "fps", "operator": "core.fps_reducer", "config": {"target_fps": 0.5}},
        {"id": "crop", "operator": "ai.smart_crop", "config": {
            "target_description": recipe["target"], "refresh_interval_seconds": 0,
            "missing_policy": "drop", "padding_ratio": 0.15,
        }},
        {"id": "condition", "operator": "ai.condition_filter", "config": {
            "condition_description": recipe["condition"], "emit_mode": "occurrence",
            "minimum_duration_seconds": 2, "evidence_timeout_seconds": 10,
            "confidence_threshold": 0.75, "failure_policy": "drop",
            "evaluation_interval_seconds": 0, "reuse_last_decision_seconds": 0,
        }},
        {"id": "store", "operator": "core.store_images", "config": {"format": "webp"}},
        {"id": "notify", "operator": "core.notify", "config": {
            "notification_type": "pipelines.tracking", "title": notification_title or recipe["title"],
            "description": notification_description or "{{payload.condition_occurrence.description}}",
            "priority": notification_priority or "medium", "dedupe_key_template": "{{subject.id}}",
            "dedupe_by_occurrence": True,
            "include_payload_paths": ["condition_occurrence"],
        }},
    ]
    if observation_region is not None:
        binding = observation_region.snapshot_binding
        if binding.camera_id != camera_id or binding.source_id != source_id:
            raise ValueError("Observation region belongs to a different camera or source")
        nodes[2] = {"id": "crop", "operator": "camera.image_crop", "config": observation_region.model_dump()}
    edges = _linear_edges([node["id"] for node in nodes])
    for edge in edges:
        if edge["to"]["node"] in {"crop", "condition", "store"}:
            edge["traffic"] = {"modality": "image", "semantic_class": "frame", "continuous": False}
        if edge["to"]["node"] == "condition":
            edge["maxsize"] = 1
            edge["drop_policy"] = "latest_only"
    return build_pipeline_graph_v2(graph_uid=graph_uid, nodes=nodes, edges=edges)


def _tracking_nodes(camera_id, source_id, detection_model_id, composition_id, categories, interval_seconds,
                    *, attach_region_support=False):
    nodes = [
        {
            "id": "source",
            "operator": "camera.source",
            "config": {"camera_id": camera_id, "source_id": source_id},
        },
        {
            "id": "fps",
            "operator": "core.fps_reducer",
            "config": {"target_fps": PERSON_VEHICLE_INTERACTION_TARGET_FPS},
        },
        {
            "id": "detect",
            "operator": "vision.detect",
            "config": {
                "model_id": detection_model_id,
                "categories": categories,
                "confidence_threshold": 0.25,
                "emit_mode": "annotate",
            },
        },
    ]
    if composition_id:
        nodes.append({
            "id": "map",
            "operator": "camera.camera_mapping",
            "config": {"camera_id": camera_id, "composition_id": composition_id,
                       **({"attach_region_support": True} if attach_region_support else {})},
        })
    nodes.append(
        {
            "id": "track",
            "operator": "vision.track",
            "config": {
                "tracker_id": "byte_world",
                "open_confidence_threshold": 0.50,
                "continue_confidence_threshold": 0.25,
                "close_after_seconds": 10.0,
                "stitch_gap_seconds": 30.0,
                "default_interval_seconds": interval_seconds,
                "use_world_anchor": "auto" if composition_id else "never",
                **({"world_match_distance_meters": 3.0} if composition_id else {}),
            },
        }
    )
    return nodes


def build_parking_activity_graph(
    *, activity: dict[str, Any], detection_model_id: str, objective_id: str,
    profile_id: str | None = None, graph_uid: str = "camera_parking_activity",
) -> dict[str, Any]:
    """Record the selected event first. Physical attention requires a separately bound profile."""
    from .pipelines.parking_activity import ParkingActivityConfig

    config = ParkingActivityConfig.model_validate(activity)
    if not config.areas:
        raise ValueError("A parking graph requires a saved visual region")
    region = config.areas[0].region
    nodes = _tracking_nodes(region.camera_id, region.source_id, detection_model_id,
                            None if config.optical_point else config.composition_id,
                            ["person", "car", "bicycle", "motorcycle"], 0,
                            attach_region_support=not config.optical_point)
    nodes.extend([
        {"id": "parking", "operator": "camera.parking_activity", "config": config.model_dump(mode="json")},
        {"id": "activity_capture", "operator": "vision.crop_objects", "config": {
            "input_artifact_name": "main", "output_artifact_name": "activity_capture",
            "fallback_to_detections": False, "missing_policy": "pass_through", "use_segmentation": True}},
        {"id": "activity_evidence", "operator": "vision.activity_evidence", "config": {}},
        {"id": "occurrence", "operator": "core.record_occurrence", "config": {
            "objective_id": objective_id, "kind": "parking_activity", "title": "Atividade junto a carros",
            "scope": {"camera_ids": [region.camera_id], "area_ids": [area.id for area in config.areas]},
            "captures_enabled": True, "forward_lifecycle": bool(profile_id), "notice": "none"}},
    ])
    if profile_id:
        nodes.append({"id": "attention", "operator": "ptz_attention.request", "config": {
            "profile_id": profile_id, "hold_after_close_seconds": 0}})
    edges = _linear_edges([node["id"] for node in nodes])
    # Never discard one member of a tracking frame or one lifecycle transition.
    for edge in edges:
        if edge["to"]["node"] in {"parking", "activity_capture", "activity_evidence", "occurrence", "attention"}:
            edge.update(maxsize=16, drop_policy="block")
    return build_pipeline_graph_v2(graph_uid=graph_uid, nodes=nodes, edges=edges)


def build_person_vehicle_interaction_graph(
    *,
    camera_id: str,
    source_id: str,
    detection_model_id: str,
    composition_id: str,
    area_restriction_config: dict[str, Any] | None,
    notification_title: str,
    notification_description: str,
    notification_priority: NotificationPriority | None,
    graph_uid: str = "camera_person_vehicle_interaction",
) -> dict[str, Any]:
    if not composition_id:
        raise ValueError("composition_id is required for person_vehicle_interaction")

    nodes = _tracking_nodes(camera_id, source_id, detection_model_id, composition_id,
                            PERSON_VEHICLE_INTERACTION_OBJECT_CATEGORIES, .25)
    nodes.append(
        {
            "id": "velocity",
            "operator": "camera.velocity_estimation",
            "config": {
                "filter_mode": "annotate",
                "min_elapsed_seconds": 0.05,
                "stopped_speed_threshold": STOPPED_DEFAULT_SPEED_THRESHOLD_MPS,
            },
        }
    )
    if area_restriction_config:
        nodes.append(
            {
                "id": "area",
                "operator": "camera.area_restriction",
                "config": area_restriction_config,
            }
        )

    nodes.extend(
        [
            {
                "id": "group",
                "operator": "vision.group_events",
                "config": {
                    "mode": "proximity",
                    "categories": PERSON_VEHICLE_INTERACTION_OBJECT_CATEGORIES,
                    "idle_timeout_seconds": PERSON_VEHICLE_INTERACTION_STALE_TIMEOUT_SECONDS,
                    "update_interval_seconds": 1.0,
                    "use_world_anchor": "auto",
                    "group_distance_meters": 5.0,
                    "image_center_distance": 0.32,
                    "include_stationary_members": True,
                },
            },
            {
                "id": "relation",
                "operator": "vision.spatial_relation_event",
                "config": {
                    "required_categories": {
                        "person": PERSON_STOPPED_OBJECT_CATEGORIES,
                        "vehicle": VEHICLE_STOPPED_OBJECT_CATEGORIES,
                    },
                    "enter_distance_meters": (PERSON_VEHICLE_INTERACTION_ENTER_DISTANCE_METERS),
                    "exit_distance_meters": PERSON_VEHICLE_INTERACTION_EXIT_DISTANCE_METERS,
                    "minimum_world_anchor_confidence": 0.70,
                    "enter_image_center_distance": 0.20,
                    "exit_image_center_distance": 0.28,
                    "dwell_seconds": PERSON_VEHICLE_INTERACTION_DWELL_SECONDS,
                    "close_grace_seconds": PERSON_VEHICLE_INTERACTION_CLOSE_GRACE_SECONDS,
                    "stale_timeout_seconds": PERSON_VEHICLE_INTERACTION_STALE_TIMEOUT_SECONDS,
                    "update_interval_seconds": 1.0,
                    "event_id_prefix": "person_vehicle_interaction",
                },
            },
            {"id": "crop", "operator": "vision.crop_objects", "config": {}},
            {"id": "store", "operator": "core.store_images", "config": {"format": "webp"}},
            {
                "id": "notify",
                "operator": "core.notify",
                "config": {
                    "notification_type": "pipelines.tracking",
                    "title": notification_title
                    or "{{camera_name}}: pessoa próxima de veículo",
                    "description": notification_description
                    or "{{payload.spatial_relation_event.visits.description}}Pessoa próxima de veículo por {{payload.spatial_relation_event.dwell_seconds}} s",
                    "include_payload_paths": ["area_id", "spatial_relation_event"],
                    "priority": notification_priority or "high",
                    "dedupe_key_template": "{{subject.id}}",
                },
            },
        ]
    )

    edges = _linear_edges([str(node["id"]) for node in nodes])
    return build_pipeline_graph_v2(graph_uid=graph_uid, nodes=nodes, edges=edges)


def _linear_edges(node_ids: list[str]) -> list[dict[str, Any]]:
    edges: list[dict[str, Any]] = []
    for index in range(len(node_ids) - 1):
        source_id = node_ids[index]
        target_id = node_ids[index + 1]
        drop_policy = "drop_oldest"
        maxsize = 8
        if target_id == "fps":
            maxsize = 2
        elif target_id == "detect":
            maxsize = 1
        elif target_id in {"track", "velocity", "area", "group", "relation", "crop"}:
            maxsize = 32
            drop_policy = "keyed_latest_only"
        elif target_id in {"store", "notify"}:
            maxsize = 16
            drop_policy = "block"
        edges.append(
            _edge(
                source_id,
                target_id,
                maxsize=maxsize,
                drop_policy=drop_policy,
            )
        )
    return edges


def _edge(
    source_node: str,
    target_node: str,
    *,
    source_port: str = "out",
    target_port: str = "in",
    maxsize: int = 8,
    drop_policy: str = "drop_oldest",
) -> dict[str, Any]:
    return {
        "from": {"node": source_node, "port": source_port},
        "to": {"node": target_node, "port": target_port},
        "maxsize": maxsize,
        "drop_policy": drop_policy,
    }
