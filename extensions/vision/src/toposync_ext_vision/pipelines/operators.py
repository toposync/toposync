from __future__ import annotations

from typing import Any, Callable

from toposync.runtime.pipelines.images import MAIN_ARTIFACT_NAME
from toposync.runtime.pipelines.operator_registry import (
    OperatorDiagnostic,
    OperatorRegistry,
    payload_path_hint,
)

from ..processing.tasks import (
    VisionClassifyImageRuntime,
    VisionCropObjectsRuntime,
    VisionDetectRuntime,
    VisionGroupEventsRuntime,
    VisionPoseEstimateRuntime,
    VisionSegmentInstancesRuntime,
    VisionSpatialRelationEventRuntime,
    VisionSyntheticDetectionSourceRuntime,
    VisionTrackRuntime,
)
from ..processing.tasks.gestures import VisionGestureRecognizeConfig, VisionGestureRecognizeRuntime
from ..registry import ModelRegistry, build_default_model_registry
from .schemas import (
    BestFrameConfig,
    VisionClassifyImageConfig,
    VisionCropObjectsConfig,
    VisionDetectConfig,
    VisionGroupEventsConfig,
    VisionPoseEstimateConfig,
    VisionSegmentInstancesConfig,
    VisionSpatialRelationEventConfig,
    VisionSyntheticDetectionSourceConfig,
    VisionTrackConfig,
)


def _vision_expression_hints(*, branch: str | None = None) -> list[Any]:
    hints: list[Any] = [
        payload_path_hint(
            "payload.vision",
            value_type="object",
            description="Structured vision annotations attached to the packet.",
        )
    ]
    if branch == "classification":
        hints.extend(
            [
                payload_path_hint(
                    "payload.source_stream_id",
                    value_type="string",
                    description="Source stream identifier emitted by the vision operator.",
                ),
                payload_path_hint(
                    "payload.classification_label",
                    value_type="string",
                    description="Top image-classification label selected by the model.",
                ),
                payload_path_hint(
                    "payload.classification_label_normalized",
                    value_type="string",
                    description="Lower-cased top image-classification label for stable filtering rules.",
                ),
                payload_path_hint(
                    "payload.classification_score",
                    value_type="number",
                    description="Confidence score for the top image-classification label.",
                ),
                payload_path_hint(
                    "payload.vision.classification",
                    value_type="object",
                    description="Structured image-classification payload.",
                ),
                payload_path_hint(
                    "payload.vision.classification.top_label",
                    value_type="string",
                    description="Top label predicted by the classifier.",
                ),
                payload_path_hint(
                    "payload.vision.classification.top_label_normalized",
                    value_type="string",
                    description="Lower-cased top label predicted by the classifier.",
                ),
                payload_path_hint(
                    "payload.vision.classification.top_score",
                    value_type="number",
                    description="Score for the top classifier label.",
                ),
                payload_path_hint(
                    "payload.vision.classification.labels",
                    value_type="array",
                    description="Ranked label scores kept on the packet.",
                ),
                payload_path_hint(
                    "payload.vision.classification.labels[0]",
                    value_type="object",
                    description="Highest-confidence label score entry.",
                ),
                payload_path_hint(
                    "payload.vision.classification.scores",
                    value_type="object",
                    description="Map of label -> score for the retained labels.",
                ),
            ]
        )
        return hints
    hints.extend(
        [
            payload_path_hint(
                "payload.event_id",
                value_type="string",
                description="Event identifier derived from the vision operator.",
            ),
            payload_path_hint(
                "payload.event_code",
                value_type="string",
                description="Short event code for UI grouping and visual correlation.",
            ),
            payload_path_hint(
                "payload.subject",
                value_type="object",
                description="Canonical product subject carried by event packets.",
            ),
            payload_path_hint(
                "payload.subject.type",
                value_type="string",
                description="Subject kind, such as event or group_event.",
            ),
            payload_path_hint(
                "payload.subject.id",
                value_type="string",
                description="Canonical product subject identifier for throttling, notifications, and storage.",
            ),
            payload_path_hint(
                "payload.subject.lifecycle",
                value_type="string",
                description="Lifecycle state for the canonical subject.",
            ),
            payload_path_hint(
                "payload.subject.category",
                value_type="string",
                description="Canonical subject category.",
            ),
            payload_path_hint(
                "payload.subject.confidence",
                value_type="number",
                description="Canonical subject confidence.",
            ),
            payload_path_hint(
                "payload.subject.bbox01",
                value_type="array",
                description="Normalized subject bounding box.",
            ),
            payload_path_hint(
                "payload.group_event_id",
                value_type="string",
                description="Aggregated group event identifier emitted by vision.group_events.",
            ),
            payload_path_hint(
                "payload.group_event_code",
                value_type="string",
                description="Short group event code emitted by vision.group_events.",
            ),
            payload_path_hint(
                "payload.member_event_ids",
                value_type="array",
                description="Individual event identifiers included in the current group event.",
            ),
            payload_path_hint(
                "payload.category_summary",
                value_type="object",
                description="Grouped category counts and confidence summary.",
            ),
            payload_path_hint(
                "payload.world_envelope",
                value_type="object",
                description="World-space envelope for grouped members when mapping is available.",
            ),
            payload_path_hint(
                "payload.tracklet_id",
                value_type="string",
                description="Technical tracklet identifier emitted by the tracker.",
            ),
            payload_path_hint(
                "payload.tracklet_ids",
                value_type="array",
                description="Technical tracklet identifiers stitched into the current event.",
            ),
            payload_path_hint(
                "payload.raw_tracking_id",
                value_type="string",
                description="Raw backend-specific tracking identifier.",
            ),
            payload_path_hint(
                "payload.tracker_track_id",
                value_type="string",
                description="Raw tracker-specific track identifier.",
            ),
            payload_path_hint(
                "payload.identity_id",
                value_type="string",
                description="Optional recognized identity identifier for the product event.",
            ),
            payload_path_hint(
                "payload.correlation_id",
                value_type="string",
                description="Correlation identifier connecting related packets.",
            ),
            payload_path_hint(
                "payload.source_stream_id",
                value_type="string",
                description="Source stream identifier emitted by the vision operator.",
            ),
        ]
    )
    if branch == "detections":
        hints.append(
            payload_path_hint(
                "payload.vision.detections",
                value_type="array",
                description="Frame-level detection annotations.",
            )
        )
    if branch == "tracks":
        hints.extend(payload_path_hint("payload.track_motion." + key, value_type=kind,
            description="Optional observed motion in the configured reference.")
            for key, kind in (("state", "string"), ("reference", "string"), ("speed_mps", "number"),
                              ("acceleration_mps2", "number"), ("stable_since", "number")))
        hints.append(
            payload_path_hint(
                "payload.vision.tracks",
                value_type="array",
                description="Frame-level track annotations.",
            )
        )
    if branch == "segmentations":
        hints.append(
            payload_path_hint(
                "payload.vision.segmentations",
                value_type="array",
                description="Frame-level instance segmentation annotations.",
            )
        )
    return hints


def _vision_registry_from_context(context: dict[str, Any]) -> ModelRegistry:
    cached = context.get("_toposync_vision_model_registry")
    if isinstance(cached, ModelRegistry):
        return cached
    registry = build_default_model_registry()
    context["_toposync_vision_model_registry"] = registry
    return registry


def _resolve_task_manifest(registry: ModelRegistry, task: str, model_id: str) -> Any:
    if task == "classification":
        return registry.resolve_classifier_manifest(model_id)
    if task == "segmentation":
        return registry.resolve_segmenter_manifest(model_id)
    if task == "pose":
        return registry.resolve_pose_manifest(model_id)
    return registry.resolve_detector_manifest(model_id)


def _vision_model_diagnostics(task: str) -> Any:
    def collect(config: dict[str, Any], context: dict[str, Any]) -> list[OperatorDiagnostic]:
        model_id = str(config.get("model_id") or "").strip().lower()
        try:
            if context.get("processing_server_id", "local") != "local":
                status = context.get("processing_server_status")
                vision = status.get("vision") if isinstance(status, dict) else None
                models = vision.get("models_installed") if isinstance(vision, dict) else None
                if not isinstance(models, list):
                    raise ValueError("The selected processing server did not provide a model inventory")
                matches = [
                    item for item in models
                    if isinstance(item, dict) and item.get("task") == task
                    and (not model_id or item.get("model_id") == model_id)
                ]
                if len(matches) != 1:
                    raise ValueError(f"No unambiguous {task} model on the selected processing server: {model_id}")
                artifact_exists = matches[0].get("artifact_exists") is True
                resolved_model_id = str(matches[0].get("model_id") or model_id)
                display_name = resolved_model_id
            else:
                manifest = _resolve_task_manifest(
                    _vision_registry_from_context(context), task, model_id
                )
                artifact_exists = manifest.resolve_artifact_path().is_file()
                resolved_model_id = manifest.model_id
                display_name = str(getattr(manifest, "display_name", "") or "").strip() or manifest.model_id
        except Exception as exc:  # noqa: BLE001
            return [
                OperatorDiagnostic(
                    severity="error",
                    code="vision_model_unresolved",
                    message=f"Vision {task} model is not ready: {exc}",
                    suggestion=(
                        "Open this step and select an available model, import a model manifest, "
                        "or configure the model_id expected by this processing server."
                    ),
                    details={"task": task, "model_id": model_id, "error": str(exc)},
                )
            ]

        if artifact_exists:
            return []

        return [
            OperatorDiagnostic(
                severity="error",
                code="vision_model_artifact_missing",
                message=f"Model file for {display_name} is missing on the selected processing server.",
                suggestion=(
                    "Open this step and prepare or upload the model artifact, "
                    "or choose another model that is already available."
                ),
                details={"task": task, "model_id": resolved_model_id, "model": display_name},
            )
        ]

    return collect


def _emits_detection_events(config: dict[str, Any]) -> bool:
    return config.get("emit_mode", "events") == "events"


def _validate_detection_topology(
    config: dict[str, Any], has_downstream: Callable[[str], bool]
) -> str | None:
    if _emits_detection_events(config) and has_downstream("vision.track"):
        return (
            "vision.detect emit_mode='events' cannot feed vision.track; "
            "use emit_mode='annotate' before tracking"
        )
    return None


def register_vision_pipeline_operators(registry: OperatorRegistry) -> None:
    from ..activity_evidence import register_activity_evidence_operator
    from ..tracked_object_activity import register_tracked_object_activity_operator
    from ..visual_state.operator import register_visual_state_operator
    from .filter_size import register_size_filter_operator

    register_activity_evidence_operator(registry)
    register_tracked_object_activity_operator(registry)
    register_size_filter_operator(registry)
    register_visual_state_operator(registry)
    from ..association_runtime import register_association_operator
    from ..observation_detail import register_observation_detail_operator

    register_association_operator(registry)
    register_observation_detail_operator(registry)
    if registry.get("vision.best_frame") is None:
        from ..processing.tasks.best_frame import BestFrameRuntime
        from .best_frame_diagnostics import best_frame_diagnostics

        registry.register_operator(
            operator_id="vision.best_frame",
            description=(
                "Select original frames for detection, compare annotated scenes, or keep "
                "improving images of each tracked event without dropping lifecycle updates."
            ),
            ui={"pipeline_group": "vision", "pipeline_level": "basic", "pipeline_order": 65,
                "aliases": ["Best frame", "Melhor quadro", "Frame quality", "Nitidez"]},
            config_model=BestFrameConfig,
            merge_defaults=False,
            inputs=[{"name": "in", "required": True}],
            outputs=[{"name": "out"}],
            capabilities=["vision", "artifact", "versioned_remote_config"],
            requires_artifacts=[MAIN_ARTIFACT_NAME],
            produces_payload_keys=["best_frame"],
            intermittent_artifacts=lambda config: (
                {config["input_artifact_name"]} if config["policy"] == "improvement" else set()
            ),
            expression_hints=[
                payload_path_hint("payload.best_frame.selected", value_type="boolean",
                                  description="The configured image was selected on this packet."),
                payload_path_hint("payload.best_frame.quality", value_type="number",
                                  description="Image quality from zero to one when measurable."),
            ],
            telemetry_metrics=[
                {"id": f"best_frame.{key}", "label": label, "labels": {"pt-BR": translated},
                 "unit": unit, "maximum": maximum}
                for key, label, translated, unit, maximum in (
                    ("quality", "Candidate quality", "Qualidade recebida", "", 1),
                    ("selected_quality", "Selected quality", "Qualidade selecionada", "", 1),
                    ("selected", "Image selected", "Imagem selecionada", "", 1),
                    ("candidates", "Candidates", "Candidatos", "", 120),
                    ("wait_ms", "Selection wait", "Espera pela seleção", "ms", 10000),
                    ("evaluation_ms", "Evaluation time", "Tempo de avaliação", "ms", 1000),
                    ("age_ms", "Image age", "Idade da imagem", "ms", 10000),
                )
            ],
            state_kind="stateful_per_stream",
            share_strategy="never",
            execution_mode="thread_pool",
            max_concurrency=1,
            ordering="strict",
            pressure_behavior="block",
            owner="com.toposync.vision",
            diagnostics_factory=best_frame_diagnostics,
            runtime_factory=lambda config, _deps: BestFrameRuntime(config),
        )
    if registry.get("vision.gesture_recognize") is None:
        registry.register_operator(
            operator_id="vision.gesture_recognize",
            description=(
                "Body-relative 2D gesture candidates with duration, hysteresis and cooldown. "
                "Annotates each tracked person by default; separate finite gesture events are opt-in. "
                "Does not infer 3D targets or perform physical actions."
            ),
            config_model=VisionGestureRecognizeConfig,
            default_input_policy={"queue": {"max_items": 256, "drop_policy": "keyed_latest_only"}},
            default_output_policy={"queue": {"max_items": 256, "drop_policy": "keyed_latest_only"}},
            inputs=[{"name": "in", "required": True}],
            outputs=[{"name": "out"}],
            capabilities=["vision", "pose", "gesture", "event", "origin_compatible"],
            defaults=VisionGestureRecognizeConfig().model_dump(),
            requires_payload_keys=["subject", "vision"],
            state_kind="stateful_per_subject",
            ordering="strict",
            max_concurrency=1,
            pressure_behavior="ignore",
            preserves_lifecycle=False,
            produces_payload_keys=["vision", "subject", "actor_subject_id", "gesture_event"],
            expression_hints=[
                payload_path_hint(
                    "payload.vision.gestures", value_type="object",
                    description="Temporal 2D gesture status, candidates and active episodes for the actor.",
                ),
                payload_path_hint(
                    "payload.vision.gestures.status", value_type="string",
                    description="active, none or unknown; unknown is insufficient evidence, not no gesture.",
                ),
                payload_path_hint(
                    "payload.gesture_event", value_type="object",
                    description="Independent gesture episode, emitted only in event mode.",
                ),
                payload_path_hint(
                    "payload.actor_subject_id", value_type="string",
                    description="Canonical presence subject responsible for the gesture event.",
                ),
            ],
            share_strategy="never",
            owner="com.toposync.vision",
            runtime_factory=lambda config, _deps: VisionGestureRecognizeRuntime(config),
        )
    from ..identity.pipelines import register_identity_operators

    register_identity_operators(registry)
    if registry.get("vision.synthetic_detection_source") is None:
        registry.register_operator(
            operator_id="vision.synthetic_detection_source",
            description=(
                "Deterministic synthetic camera source that emits frame artifacts with "
                "payload['vision']['detections'] for onboarding, demos, and smoke tests."
            ),
            config_model=VisionSyntheticDetectionSourceConfig,
            inputs=[],
            outputs=[{"name": "out"}],
            capabilities=["vision", "detection", "source", "test", "demo"],
            defaults=VisionSyntheticDetectionSourceConfig().model_dump(),
            produces_payload_keys=[
                "vision",
                "frame_ts",
                "frame_index",
                "camera_id",
                "camera_name",
                "frame_width",
                "frame_height",
                "source_stream_id",
            ],
            produces_artifacts=[MAIN_ARTIFACT_NAME],
            produces_source_fields=[
                "device_id",
                "source_id",
                "source_name",
                "view_id",
                "role",
                "kind",
                "modality",
                "name",
                "transport",
                "clock_domain",
            ],
            produces_media_fields=["modality", "ts", "width", "height", "frame_rate"],
            output_modalities=["video"],
            expression_hints=_vision_expression_hints(branch="detections"),
            share_strategy="never",
            owner="com.toposync.vision",
            runtime_factory=lambda config, _deps: VisionSyntheticDetectionSourceRuntime(config),
        )
    if registry.get("vision.classify_image") is None:
        registry.register_operator(
            operator_id="vision.classify_image",
            telemetry_metrics=[{"id": "vision.confidence", "label": "Vision confidence", "labels": {"pt-BR": "Confiança da visão"}}],
            description=(
                "Image classification. Attaches ranked label scores to the frame so later steps "
                "can filter, store, or notify according to semantic labels such as nsfw, scene, or quality."
            ),
            config_model=VisionClassifyImageConfig,
            inputs=[{"name": "in", "required": True}],
            outputs=[{"name": "out"}],
            capabilities=["vision", "classification", "heavy_compute"],
            defaults=VisionClassifyImageConfig().model_dump(),
            execution_mode="thread_pool",
            max_concurrency=1,
            requires_artifacts=[MAIN_ARTIFACT_NAME],
            state_kind="stateless",
            resource_kind="vision_model",
            pressure_behavior="skip_before_compute",
            produces_payload_keys=[
                "vision",
                "source_stream_id",
                "classification_label",
                "classification_label_normalized",
                "classification_score",
            ],
            expression_hints=_vision_expression_hints(branch="classification"),
            share_strategy="by_signature",
            owner="com.toposync.vision",
            runtime_factory=lambda config, deps: VisionClassifyImageRuntime(
                config,
                deps,
                operator_id="vision.classify_image",
            ),
            diagnostics_factory=_vision_model_diagnostics("classification"),
        )
    if registry.get("vision.pose_estimate") is None:
        registry.register_operator(
            operator_id="vision.pose_estimate",
            description=(
                "Pose estimation. Produces keypoint annotations under payload['vision']['poses']."
            ),
            config_model=VisionPoseEstimateConfig,
            inputs=[{"name": "in", "required": True}],
            outputs=[{"name": "out"}],
            capabilities=["vision", "pose", "heavy_compute"],
            defaults=VisionPoseEstimateConfig().model_dump(),
            execution_mode="thread_pool",
            max_concurrency=1,
            requires_artifacts=[MAIN_ARTIFACT_NAME],
            state_kind="stateless",
            resource_kind="vision_model",
            pressure_behavior="skip_before_compute",
            produces_payload_keys=[
                "vision",
                "event_id",
                "tracking_id",
                "tracker_track_id",
                "correlation_id",
                "source_stream_id",
            ],
            expression_hints=_vision_expression_hints(),
            share_strategy="by_signature",
            owner="com.toposync.vision",
            runtime_factory=lambda config, deps: VisionPoseEstimateRuntime(
                config,
                deps,
                operator_id="vision.pose_estimate",
            ),
            diagnostics_factory=_vision_model_diagnostics("pose"),
        )
    if registry.get("vision.segment_instances") is None:
        registry.register_operator(
            operator_id="vision.segment_instances",
            telemetry_metrics=[{"id": "vision.confidence", "label": "Vision confidence", "labels": {"pt-BR": "Confiança da visão"}}],
            description=(
                "Instance segmentation. Produces real mask artifacts plus packet annotations in "
                "payload['vision']['segmentations'], optionally reconciled with upstream "
                "detections or tracks."
            ),
            config_model=VisionSegmentInstancesConfig,
            inputs=[{"name": "in", "required": True}],
            outputs=[{"name": "out"}],
            capabilities=["vision", "segmentation", "heavy_compute"],
            defaults=VisionSegmentInstancesConfig().model_dump(),
            execution_mode="thread_pool",
            max_concurrency=1,
            requires_artifacts=[MAIN_ARTIFACT_NAME],
            state_kind="stateless",
            resource_kind="vision_model",
            pressure_behavior="skip_before_compute",
            produces_payload_keys=[
                "vision",
            ],
            expression_hints=_vision_expression_hints(branch="segmentations"),
            share_strategy="by_signature",
            owner="com.toposync.vision",
            runtime_factory=lambda config, deps: VisionSegmentInstancesRuntime(
                config,
                deps,
                operator_id="vision.segment_instances",
            ),
            diagnostics_factory=_vision_model_diagnostics("segmentation"),
        )
    if registry.get("vision.crop_objects") is None:
        registry.register_operator(
            operator_id="vision.crop_objects",
            description=(
                "Object crop by bbox. Consumes one object lifecycle packet and writes the "
                "configured artifact without merging independent object streams."
            ),
            config_model=VisionCropObjectsConfig,
            intermittent_artifacts=lambda config: (
                {config["output_artifact_name"]} if config["missing_policy"] == "pass_through" else set()
            ),
            inputs=[{"name": "in", "required": True}],
            outputs=[{"name": "out"}],
            capabilities=["vision", "artifact", "crop"],
            defaults=VisionCropObjectsConfig().model_dump(),
            execution_mode="thread_pool",
            requires_payload_keys=["subject"],
            requires_artifacts=[MAIN_ARTIFACT_NAME],
            pressure_behavior="block",
            produces_payload_keys=[],
            produces_artifacts=[MAIN_ARTIFACT_NAME],
            expression_hints=_vision_expression_hints(),
            share_strategy="by_signature",
            owner="com.toposync.vision",
            runtime_factory=lambda config, _deps: VisionCropObjectsRuntime(
                config,
                operator_id="vision.crop_objects",
            ),
        )
    if registry.get("vision.track") is None:
        registry.register_operator(
            operator_id="vision.track",
            telemetry_metrics=[{"id": "vision.confidence", "label": "Vision confidence", "labels": {"pt-BR": "Confiança da visão"}}],
            description=(
                "Object tracking and event lifecycle. Consumes payload['vision']['detections'], "
                "stitches technical tracklets into stable product events, and emits per-object "
                "OPEN/UPDATE/CLOSE packets with payload.subject."
            ),
            config_model=VisionTrackConfig,
            inputs=[{"name": "in", "required": True}],
            outputs=[{"name": "out"}],
            capabilities=["vision", "tracking", "heavy_compute", "split_stream"],
            defaults=VisionTrackConfig().model_dump(),
            execution_mode="thread_pool",
            max_concurrency=1,
            requires_payload_keys=["vision"],
            requires_artifacts=[MAIN_ARTIFACT_NAME],
            state_kind="stateful_per_stream",
            ordering="strict",
            resource_kind="vision_model",
            pressure_behavior="skip_before_compute",
            produces_payload_keys=[
                "vision",
                "event_id",
                "event_code",
                "subject",
                "identity_id",
                "tracklet_id",
                "tracklet_ids",
                "raw_tracking_id",
                "tracker_track_id",
                "correlation_id",
                "source_stream_id",
            ],
            expression_hints=_vision_expression_hints(branch="tracks"),
            share_strategy="never",
            owner="com.toposync.vision",
            runtime_factory=lambda config, deps: VisionTrackRuntime(
                config,
                deps,
                operator_id="vision.track",
            ),
        )
    if registry.get("vision.group_events") is None:
        registry.register_operator(
            operator_id="vision.group_events",
            description=(
                "Grouped event lifecycle. Consumes individual event packets from vision.track "
                "and emits aggregated group_event subjects for quieter storage, throttling, "
                "and notifications."
            ),
            config_model=VisionGroupEventsConfig,
            inputs=[{"name": "in", "required": True}],
            outputs=[{"name": "out"}],
            capabilities=["vision", "tracking", "grouping", "split_stream", "origin_compatible"],
            defaults=VisionGroupEventsConfig().model_dump(),
            execution_mode="thread_pool",
            requires_payload_keys=["subject"],
            requires_artifacts=[MAIN_ARTIFACT_NAME],
            state_kind="stateful_per_subject",
            ordering="per_key",
            default_key_path="payload.subject.id",
            produces_payload_keys=[
                "vision",
                "event_id",
                "event_code",
                "group_event_id",
                "group_event_code",
                "subject",
                "member_event_id",
                "member_event_ids",
                "active_member_event_ids",
                "category_summary",
                "world_envelope",
                "group_bbox01",
                "correlation_id",
                "source_stream_id",
            ],
            expression_hints=_vision_expression_hints(),
            share_strategy="never",
            owner="com.toposync.vision",
            runtime_factory=lambda config, _deps: VisionGroupEventsRuntime(
                config,
                operator_id="vision.group_events",
            ),
        )
    if registry.get("vision.spatial_relation_event") is None:
        registry.register_operator(
            operator_id="vision.spatial_relation_event",
            description=(
                "Qualifies grouped tracked events by required categories, spatial proximity, "
                "dwell, hysteresis, close grace, and stale timeout. Emits an independent finite "
                "spatial_relation_event lifecycle."
            ),
            config_model=VisionSpatialRelationEventConfig,
            inputs=[{"name": "in", "required": True}],
            outputs=[{"name": "out"}],
            input_modalities=["data"],
            output_modalities=["data"],
            capabilities=[
                "vision",
                "tracking",
                "grouping",
                "relation",
                "event",
                "split_stream",
                "rate_limited_emission",
            ],
            defaults=VisionSpatialRelationEventConfig().model_dump(),
            requires_payload_keys=["subject"],
            state_kind="stateful_per_subject",
            ordering="per_key",
            default_key_path="payload.subject.id",
            pressure_behavior="ignore",
            preserves_lifecycle=False,
            produces_payload_keys=[
                "vision",
                "event_id",
                "event_code",
                "relation_event_id",
                "relation_event_code",
                "source_group_event_id",
                "source_group_event_code",
                "subject",
                "spatial_relation_event",
                "world_envelope",
                "group_bbox01",
                "correlation_id",
                "source_stream_id",
            ],
            expression_hints=_vision_expression_hints(),
            share_strategy="never",
            owner="com.toposync.vision",
            runtime_factory=lambda config, _deps: VisionSpatialRelationEventRuntime(
                config,
                operator_id="vision.spatial_relation_event",
            ),
        )
    if registry.get("vision.detect") is None:
        registry.register_operator(
            operator_id="vision.detect",
            telemetry_metrics=[
                {"id": "vision.confidence", "label": "Vision confidence", "labels": {"pt-BR": "Confiança da visão"}},
                {"id": "vision.detect.wait_ms", "label": "Detector wait", "unit": "ms", "maximum": 1000,
                 "labels": {"pt-BR": "Espera pelo detector"}},
                {"id": "vision.detect.preparation_ms", "label": "Input preparation", "unit": "ms", "maximum": 128,
                 "labels": {"pt-BR": "Preparação da imagem"}},
                {"id": "vision.detect.inference_ms", "label": "ONNX inference", "unit": "ms", "maximum": 512,
                 "labels": {"pt-BR": "Inferência ONNX"}},
            ],
            description=(
                "Object detection. Can emit finite per-detection events, filter the stream to "
                "frames that contain detections, or pass every frame through with detection "
                "payload attached. Use vision.track for temporal identity and long-lived object "
                "lifecycle."
            ),
            config_model=VisionDetectConfig,
            validate_topology=_validate_detection_topology,
            effective_output=lambda config: {"categories": config["categories"]},
            inputs=[{"name": "in", "required": True}],
            outputs=[{"name": "out"}],
            capabilities=["vision", "detection", "heavy_compute", "split_stream"],
            split_stream_when=_emits_detection_events,
            defaults=VisionDetectConfig().model_dump(),
            execution_mode="thread_pool",
            max_concurrency=1,
            requires_artifacts=[MAIN_ARTIFACT_NAME],
            state_kind="stateless",
            resource_kind="vision_model",
            pressure_behavior="skip_before_compute",
            produces_payload_keys=[
                "vision",
                "event_id",
                "tracking_id",
                "tracker_track_id",
                "correlation_id",
                "source_stream_id",
            ],
            expression_hints=_vision_expression_hints(branch="detections"),
            share_strategy="by_signature",
            owner="com.toposync.vision",
            runtime_factory=lambda config, deps: VisionDetectRuntime(
                config,
                deps,
                operator_id="vision.detect",
            ),
            diagnostics_factory=_vision_model_diagnostics("detection"),
        )
