"""Pure place/source resolution and graphs built from existing camera and vision operators."""

import math
import hashlib
import json
from dataclasses import asdict, replace
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field

from toposync.runtime.automatic import AutomaticIntent, AutomaticScope
from toposync.runtime.pipelines.templates import build_pipeline_graph_v2

from .pipelines.postprocess import (
    _camera_mapping_composition_status,
    _control_point_set_matches_source_scope,
    _parse_mapping_control_point_sets_from_props,
    resolve_composition_area,
)
from .observation_categories import DEFAULT_OBSERVATION_MODEL_ID, ObservationCategories
from .visit_lifecycle import continuity_window
from .settings import CamerasExtensionSettings, get_default_camera_source
from .visual_region_models import VisualRegionConfig
from .onvif.recipe_optimization import CameraOnvifOptimization


class NativeObservationSource(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_id: str = Field(min_length=1, max_length=128)
    profile_token: str = Field(min_length=1, max_length=256)
    signal: CameraOnvifOptimization


class NativeObservation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    sources: dict[str, NativeObservationSource] = Field(default_factory=dict, max_length=64)
    fallback_to_video: bool = False
    categories: list[str] = Field(default_factory=list, max_length=32)


LINE_OBSERVATION = "camera.line_protection"
LINE_NOTICE = "camera.line_notice"
LIVE_DETECTION = "camera.live_detection"
LIVE_OUTPUT = "camera.live_output"
VISIT_CAPABILITIES = {"vision.presence", "vision.entry", "vision.dwell"}


class ObservationCondition(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    model_id: str = DEFAULT_OBSERVATION_MODEL_ID
    categories: ObservationCategories = Field(default_factory=lambda: ["person"], min_length=1, max_length=32)
    minimum_duration_seconds: float = Field(default=1, ge=0, le=3600)
    evidence_timeout_seconds: float = Field(default=5, gt=0, le=60)
    max_speed_mps: float = Field(default=1 / 3.6, ge=0, le=100)
    association: dict | None = None
    resource_parameters: dict = Field(default_factory=dict)
    schedule: dict | None = None
    native_observation: NativeObservation | None = None
    learning_enabled: bool = True
    behavioral_alerts_enabled: bool = False


def resolve_sources(scope, configuration, *, project_camera=False):
    settings = CamerasExtensionSettings.model_validate(
        configuration.settings.extensions.get("com.toposync.cameras", {})
    )
    area = None
    candidates = set(scope.camera_ids)
    if scope.kind == "physical_area":
        area = resolve_composition_area(
            configuration.compositions, composition_id=scope.composition_id, area_id=scope.area_id
        )
        if area is None:
            return [], None, "area_unavailable"
        mapped = {
            element.props.get("camera_id")
            for composition in configuration.compositions
            if composition.id == scope.composition_id
            for element in composition.elements
            if _camera_mapping_composition_status(
                composition=composition, camera_id=element.props.get("camera_id")
            )["has_mapping"]
        }
        candidates = candidates or mapped
        candidates &= mapped
    composition = next((item for item in configuration.compositions if item.id == scope.composition_id), None) if project_camera else None
    spatial = bool(area or project_camera)
    selected = []
    for camera in settings.devices:
        if (
            camera.id not in candidates
            or camera.id in scope.excluded_camera_ids
            or not camera.enabled
        ):
            continue
        if project_camera:
            if composition is None:
                continue
            videos = sorted((source for source in camera.sources if source.enabled and source.kind == "video"),
                            key=lambda source: (not source.is_default, source.role != "main", source.id))
            chosen = next((video for video in videos if _supports_line_source(composition, camera.id, video)), None)
            source = chosen.model_dump(mode="json") if chosen else None
        else:
            source = get_default_camera_source(camera.model_dump(mode="json"), kind="video", enabled_only=True)
        if source:
            selected.append(
                {
                    "camera_id": camera.id,
                    "camera_name": camera.name or camera.id,
                    "source_id": source["id"],
                    "source_name": source.get("name") or source["id"],
                    "clock_domain": camera.clock_domain,
                    "coverage": "mapped_candidate" if spatial else "whole_frame",
                }
            )
    return selected, area, None if selected else ("mapping_required" if project_camera else "source_unavailable")


def observation_preparations(*, intent, configuration, legacy_view_labels=False):
    preparation, source, _ = _observation_signatures(
        intent=intent, configuration=configuration, legacy_view_labels=legacy_view_labels,
    )
    return preparation, source


def _observation_signatures(*, intent, configuration, legacy_view_labels=False):
    sources, area, reason = resolve_sources(intent.scope, configuration, project_camera=intent.capability == LINE_OBSERVATION)
    selected = {source["camera_id"] for source in sources}
    source_keys = {(item["camera_id"], item["source_id"]) for item in sources}
    settings = CamerasExtensionSettings.model_validate(configuration.settings.extensions.get("com.toposync.cameras", {}))
    locators = []
    for camera in settings.devices:
        for source in camera.sources:
            if (camera.id, source.id) not in source_keys:
                continue
            urls = [source.origin.rtsp_url]
            if camera.onvif:
                urls.extend([camera.onvif.xaddr, camera.onvif.media_xaddr or ""])
            # Credential rotation does not change the selected physical view.
            locations = [urlsplit(url)._replace(netloc=urlsplit(url).netloc.rsplit("@", 1)[-1]).geturl() for url in urls]
            locators.append([camera.id, source.id, source.view_id, source.role,
                             source.origin.type, source.origin.profile_token, locations])

    def view_signature(view):
        if intent.capability in {LINE_OBSERVATION, LIVE_DETECTION} and not legacy_view_labels:
            # Older unlabeled views used the stable view ID as the display label.
            # Keep their exact digest, even when the first edit adds a custom name.
            view = replace(view, label=view.id)
        return asdict(view)

    mapping = [
        [element.id, element.props.get("panorama_mapping"),
         [view_signature(item) for item in _parse_mapping_control_point_sets_from_props(element.props)]]
        for composition in configuration.compositions if composition.id == intent.scope.composition_id
        for element in composition.elements if element.props.get("camera_id") in selected
    ]
    value = {
        "sources": [{key: source[key] for key in ("camera_id", "source_id", "clock_domain", "coverage")} for source in sources],
        "area": area.model_dump(mode="json") if area else None,
        "mapping": mapping, "reason": reason, "locators": locators,
    }
    preparation_input = value
    if intent.capability in {LINE_OBSERVATION, LIVE_DETECTION}:
        preparation_input = {**value, "movable": [
            (camera.id, source.id, source.origin.has_ptz) for camera in settings.devices for source in camera.sources
            if (camera.id, source.id) in source_keys
        ]}
    preparation = hashlib.sha256(json.dumps(preparation_input, sort_keys=True).encode()).hexdigest()
    # Capture and inference belong to the physical feed. Calibration is part of the
    # mapping node signature below, so changing a map only resets downstream state.
    value.pop("area")
    value["mapping"] = []
    for source in value["sources"]:
        source["coverage"] = "whole_frame"
    source_preparation = hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()
    calibration = hashlib.sha256(json.dumps(mapping, sort_keys=True).encode()).hexdigest()
    return preparation, source_preparation, calibration


def observation_preparation(*, intent, configuration):
    return observation_preparations(intent=intent, configuration=configuration)[0]


def validate_observation_preparation(*, intent, configuration, preparation):
    return preparation == observation_preparation(intent=intent, configuration=configuration)


def plan_observation(*, intent, configuration):
    crossing = intent.capability == LINE_OBSERVATION
    live = intent.capability == LIVE_DETECTION
    projected = live and bool(intent.scope.composition_id)
    if live and intent.condition:
        raise ValueError("Live detection uses the shared person detector")
    if crossing and set(intent.condition) - {"learning_enabled", "behavioral_alerts_enabled"}:
        raise ValueError("Unsupported managed observation setting")
    condition = ObservationCondition.model_validate(intent.condition)
    sources, area, reason = resolve_sources(intent.scope, configuration, project_camera=intent.capability == LINE_OBSERVATION)
    limitations = ["continuous_full_frame_observation", "no_motion_gate"]
    if area or crossing:
        limitations.append("mapping_is_not_a_coverage_certificate")

    def unavailable(reason):
        return {
            "sources": sources,
            "state": "unavailable",
            "reason": reason,
            "limitations": limitations,
        }

    if reason:
        return unavailable(reason)
    if crossing:
        if intent.scope.kind != "camera" or not intent.scope.composition_id:
            return unavailable("mapping_required")
        composition = next((item for item in configuration.compositions if item.id == intent.scope.composition_id), None)
        if not composition or not _camera_mapping_composition_status(
            composition=composition, camera_id=sources[0]["camera_id"]
        )["has_mapping"]:
            return unavailable("mapping_required")
        from .line_barriers import resolve_barriers
        barriers, _ = resolve_barriers(composition)
        if not barriers:
            return unavailable("no_barriers")
        if len(barriers) > 512:
            return unavailable("barrier_capacity")
    native = (
        condition.native_observation
        if condition.native_observation and condition.native_observation.enabled
        else None
    )
    if native is not None:
        if set(native.categories) != set(condition.categories):
            return unavailable("native_categories_qualification_required")
        if set(native.sources) != {source["camera_id"] for source in sources}:
            return unavailable("native_sources_mismatch")
        settings = CamerasExtensionSettings.model_validate(
            configuration.settings.extensions.get("com.toposync.cameras", {})
        )
        for source in sources:
            selection = native.sources[source["camera_id"]]
            camera = next(camera for camera in settings.devices if camera.id == source["camera_id"])
            selected_source = next(
                item for item in camera.sources if item.id == source["source_id"]
            )
            if (
                selection.source_id != selected_source.id
                or selection.profile_token != selected_source.origin.profile_token
                or not selection.signal.coverage_confirmed
                or camera.control.type != "onvif"
            ):
                return unavailable("native_source_qualification_required")
            if "PeopleDetector" in selection.signal.topic and condition.categories != ["person"]:
                return unavailable("native_categories_not_covered")
        limitations = [
            "native_window_with_initial_observation",
            "visual_subjects_retain_observation",
            "fallback_to_video_allowed"
            if native.fallback_to_video
            else "no_native_failure_fallback",
        ]
        if area:
            limitations.append("mapping_is_not_a_coverage_certificate")
    eligible_categories = {
        "vision.pose": {"person"},
        "vision.gestures": {"person"},
        "vision.recognition": {"person", "dog", "cat"},
    }.get(intent.capability)
    if eligible_categories is not None and not set(condition.categories) <= eligible_categories:
        return unavailable("category_not_supported")
    if intent.capability == "ai.context":
        if not all(
            str(condition.resource_parameters.get(field) or "").strip()
            for field in ("profile_id", "condition_description")
        ):
            return unavailable("ai_question_and_profile_required")
        if condition.resource_parameters.get("concurrency_policy") == "fallback":
            raise ValueError(
                "Automatic contextual annotation does not authorize fallback providers"
            )
    if (
        intent.capability in {"vision.entry", "vision.stationary", "vision.route"}
        and intent.scope.kind == "camera"
    ):
        return unavailable("spatial_scope_required")
    if intent.capability in {"vision.stationary", "vision.route"} and area is None:
        return unavailable("metric_area_required")
    if intent.capability == "vision.route" and len(sources) < 2:
        return unavailable("multiple_sources_required")
    association = condition.association
    # Keep per-source identity choices when the user removes another participating camera.
    scoped_recognition = intent.capability == "vision.recognition" and area is not None and association is not None
    late_recognition = intent.capability == "vision.recognition" and intent.consequence.capability == "core.record"
    associate = len(sources) > 1 or scoped_recognition
    if associate:
        if not association:
            return unavailable("association_preparation_required")
        declared = {
            (source.get("camera_id"), source.get("source_id")): source
            for source in association.get("sources", [])
        }
        if any((source["camera_id"], source["source_id"]) not in declared for source in sources):
            return unavailable("association_sources_mismatch")
        selected = {(source["camera_id"], source["source_id"]) for source in sources}
        association = {
            **association,
            "sources": [source for key, source in declared.items() if key in selected],
        }
        cameras = {source["camera_id"] for source in sources}
        association["transitions"] = [
            item
            for item in association.get("transitions", [])
            if item.get("source_camera") in cameras and item.get("target_camera") in cameras
        ]
        if not scoped_recognition and any(
            source.get("identity_policy") != "anonymous_continuity"
            for source in association["sources"]
        ):
            return unavailable("anonymous_continuity_required")
        profiles = association["sources"]
        if any(
            not profile.get("clock_domain") or profile.get("clock_domain") != source["clock_domain"]
            for source in sources
            for profile in profiles
            if (source["camera_id"], source["source_id"])
            == (profile["camera_id"], profile["source_id"])
        ):
            return unavailable("association_clock_unverified")
        if len({profile["clock_domain"] for profile in profiles}) != 1:
            return unavailable("association_clock_unverified")
        for profile in profiles:
            for field, maximum in (
                ("clock_uncertainty_seconds", 60),
                ("position_error_metres", 100),
            ):
                value = profile.get(field)
                if (
                    type(value) not in (int, float)
                    or not math.isfinite(value)
                    or not 0 <= value <= maximum
                ):
                    return unavailable("association_uncertainty_unverified")
            if profile.get("coordinate_reference") != intent.scope.composition_id:
                return unavailable("association_coordinate_mismatch")
        connected = {sources[0]["camera_id"]}
        for _ in sources:
            for transition in association["transitions"]:
                ends = {transition.get("source_camera"), transition.get("target_camera")}
                if connected.intersection(ends):
                    connected.update(ends)
        if not cameras <= connected:
            return unavailable("association_transitions_required")
    preparation, source_preparation, calibration = _observation_signatures(intent=intent, configuration=configuration)
    nodes, edges, endpoints = [], [], []
    enrichment = None

    def add(identifier, operator, config, upstream=None, port="out"):
        nodes.append({"id": identifier, "operator": operator, "config": config})
        if upstream:
            edges.append(
                {"from": {"node": upstream, "port": port}, "to": {"node": identifier, "port": "in"}}
            )
        return identifier

    # Palm reversals require several observations inside a single wave.
    estimate_hands = intent.capability == "vision.gestures" and condition.resource_parameters.get("estimate_hands") is True
    frames_per_second = 12 if estimate_hands else 4
    for index, source in enumerate(sources):
        prefix = f"camera_{index}_"
        tail = add(
            prefix + "source",
            "camera.source",
            {
                "camera_id": source["camera_id"],
                "source_id": source["source_id"],
                "fps": frames_per_second,
                **(
                    {
                        "observation_window_id": "automatic",
                        "gate_min_observation_seconds": max(
                            5, native.sources[source["camera_id"]].signal.hold_seconds
                        ),
                        "observe_on_start": True,
                    }
                    if native
                    else {}
                ),
            },
        )
        if native:
            signal = native.sources[source["camera_id"]].signal
            gate = add(
                prefix + "native",
                "camera.onvif_state_gate",
                {
                    **signal.model_dump(exclude={"coverage_confirmed"}),
                    "camera_id": source["camera_id"],
                    "fail_open": native.fallback_to_video,
                    "stream_id": "automatic-native:"
                    + source["camera_id"]
                    + ":"
                    + source["source_id"],
                },
            )
            edges.append(
                {"from": {"node": gate, "port": "out"}, "to": {"node": tail, "port": "gate"}}
            )
        # Detection is deliberately independent of rule categories and duration so M2 can share it.
        tail = add(
            prefix + "detect",
            "vision.detect",
            {
                "model_id": condition.model_id,
                "categories": [],
                "confidence_threshold": 0.25,
                "emit_mode": "annotate",
            },
            tail,
        )
        if intent.capability in {"vision.pose", "vision.gestures"}:
            tail = add(
                prefix + "detail", "vision.pose_estimate", condition.resource_parameters, tail
            )
        if area or crossing or projected:
            tail = add(
                prefix + "mapping",
                "camera.camera_mapping",
                {
                    "camera_id": source["camera_id"],
                    "composition_id": intent.scope.composition_id,
                    "ptz_state_fetch": {"enabled": False},
                    "calibration_signature": calibration,
                    **({"qualify_passage_exposure": True} if crossing and condition.learning_enabled else {}),
                },
                tail,
            )
        if live:
            # Keep a heartbeat on empty frames. Tracking and occurrence operators emit
            # per subject and would make an empty view indistinguishable from lost video.
            tail = add("live", "camera.live_positions", {"composition_id": intent.scope.composition_id}, tail)
            graph = build_pipeline_graph_v2(
                graph_uid=intent.id, nodes=nodes, edges=edges,
                meta={"outputs": [{
                    "key": "automatic." + intent.id, "name": intent.name, "node_uid": tail,
                    "contract": {"type": "packet", "version": 1, "payload_keys": ["live_observation"], "artifacts": []},
                    "production_scope": "automatic-observation:" + source_preparation,
                    "state_owner": "automatic-observation", "state_partition": "source-or-place",
                }]},
            )
            return {"sources": sources, "graph": graph, "preparation": preparation, "limitations": limitations}
        tail = add(
            prefix + "track",
            "vision.track",
            {
                "tracker_id": "byte_world",
                "pause_when_gate_closed": False,
                "default_interval_seconds": 0.0 if crossing else 1 / frames_per_second,
                # The source already samples gestures. Keep each person's pose even
                # when consecutive media timestamps fall just short of that period.
                **({"category_intervals_seconds": {"person": 0}} if intent.capability == "vision.gestures" else {}),
                "use_world_anchor": "auto" if area or crossing else "never",
            },
            tail,
        )
        if intent.capability == "vision.gestures":
            tail = add(
                prefix + "gesture", "vision.gesture_recognize", {"output_mode": "annotate"}, tail
            )
        if scoped_recognition:
            tail = add(prefix + "categories", "core.category_gate", {"categories": condition.categories}, tail)
            if native:
                tail = add(prefix + "retain_observation", "camera.observation_hold", {
                    "window_id": "automatic", "hold_seconds": condition.evidence_timeout_seconds,
                }, tail)
            tail = add(prefix + "occurrence", "camera.area_occurrence", {
                "minimum_duration_seconds": condition.minimum_duration_seconds,
                "evidence_timeout_seconds": condition.evidence_timeout_seconds,
                "mode": "presence", "categories": condition.categories,
                "area": area.model_dump(), "composition_id": intent.scope.composition_id,
            }, tail)
            profile = next(profile for profile in association["sources"]
                           if (profile["camera_id"], profile["source_id"]) == (source["camera_id"], source["source_id"]))
            if profile["identity_policy"] == "recognize_here" or late_recognition:
                tail = add(prefix + "identity_context", "vision.identity_context", {
                    "enabled": profile["identity_policy"] == "recognize_here", "late_enrichment": late_recognition}, tail)
            if profile["identity_policy"] == "recognize_here" and not late_recognition:
                tail = add(prefix + "identity_evidence", "vision.identity_evidence", {"enabled": True}, tail)
                tail = add(prefix + "recognize", "vision.recognize_identity", {**condition.resource_parameters, "enabled": True}, tail)
        endpoints.append(tail)
    tail = endpoints[0]
    for index, endpoint in enumerate(endpoints[1:]):
        merged = add(f"merge_{index}", "core.merge_streams", {})
        edges.extend(
            [
                {"from": {"node": current, "port": "out"}, "to": {"node": merged, "port": port}}
                for current, port in [(tail, "left"), (endpoint, "right")]
            ]
        )
        tail = merged
    if crossing:
        crossing_config = {"composition_id": intent.scope.composition_id, "element_ids": [], "categories": ["person"]}
        # Geometry is part of the production revision. A new wall changes the result,
        # but it must not require authorizing the same camera or starting a second detector.
        passage = add("crossing", "camera.line_crossing", {**crossing_config,
            "prepared_barriers": [barrier.model_dump(mode="json") for barrier in barriers]}, tail)
        context = add("passage_context", "camera.unusual_passage", {
            "learning_enabled": condition.learning_enabled,
            "behavioral_alerts_enabled": condition.behavioral_alerts_enabled,
        }, passage, port="passages")
        lossless = {passage, context, "camera_0_track"}
        if condition.learning_enabled:
            exposure = add("exposure", "camera.passage_exposure", crossing_config, "camera_0_mapping")
            lossless.add(exposure)
            edges.append({"from": {"node": exposure, "port": "out"}, "to": {"node": context, "port": "exposure"}})
        tail = add("notifiable", "core.filter", {"expression": "payload.unusual_passage.should_notify == True"}, context)
        for edge in edges:
            if edge["from"]["node"] in lossless:
                edge.update(queue={"max_items": 64, "drop_policy": "block"}, backpressure={"mode": "block"},
                            lifecycle={"compact_updates": False})
        graph = build_pipeline_graph_v2(graph_uid=intent.id, nodes=nodes, edges=edges, meta={"outputs": [{
            "key": "automatic." + intent.id, "name": intent.name, "node_uid": tail,
            "contract": {"type": "packet", "version": 1, "payload_keys": [
                "access_scope", "subject", "camera_id", "source", "media", "frame_ts", "capture_evidence",
                "mapping", "composition_evidence", "correlation_id", "line_crossing", "unusual_passage"], "artifacts": []},
            "production_scope": "automatic-observation:" + source_preparation,
            "state_owner": "automatic-observation", "state_partition": "source-or-place",
        }]})
        return {"graph": graph, "sources": sources, "preparation": preparation, "limitations": limitations}
    visit = intent.capability in VISIT_CAPABILITIES
    shared_visit = visit and associate and area is not None
    if associate and not shared_visit:
        tail = add("association", "vision.associate_entities", association, tail)
    tail = add("categories", "core.category_gate", {"categories": condition.categories}, tail)
    if shared_visit:
        # The category gate reconstructs CLOSE from its last accepted packet.
        # Associate after it so that batch and membership describe this emission.
        tail = add("association", "vision.associate_entities", {**association, "visit_continuity": True}, tail)
    if native and not scoped_recognition:
        tail = add(
            "retain_observation",
            "camera.observation_hold",
            {
                "window_id": "automatic",
                "hold_seconds": condition.evidence_timeout_seconds,
            },
            tail,
        )
    occurrence = {
        "minimum_duration_seconds": condition.minimum_duration_seconds,
        "evidence_timeout_seconds": condition.evidence_timeout_seconds,
    }
    visit_mode = "entry" if intent.capability == "vision.entry" else "presence"
    if visit:
        occurrence["visit_continuity_seconds"] = continuity_window(condition.evidence_timeout_seconds)
    if intent.capability == "vision.stationary":
        tail = add(
            "velocity",
            "camera.velocity_estimation",
            {"filter_mode": "annotate", "stopped_speed_threshold": condition.max_speed_mps},
            tail,
        )
        tail = add(
            "area",
            "camera.area_restriction",
            {
                "composition_id": intent.scope.composition_id,
                "areas": [area.model_dump()],
                "include_area_names": [area.name],
                "drop_when_unmapped": True,
            },
            tail,
        )
        tail = add(
            "stationary",
            "core.stationary_event",
            {
                "min_stationary_seconds": condition.minimum_duration_seconds,
                "max_speed_mps": condition.max_speed_mps,
                "evidence_timeout_seconds": condition.evidence_timeout_seconds,
                "observation_started_field": "payload.area_observation_started_at",
            },
            tail,
        )
    elif intent.capability == "vision.route":
        tail = add(
            "area",
            "camera.area_restriction",
            {
                "composition_id": intent.scope.composition_id,
                "areas": [area.model_dump()],
                "include_area_names": [area.name],
                "drop_when_unmapped": True,
            },
            tail,
        )
    elif not scoped_recognition:
        if area:
            tail = add(
                "occurrence",
                "camera.area_occurrence",
                {
                    **({"classify_only": True} if shared_visit else {**occurrence, "mode": visit_mode}),
                    "categories": condition.categories,
                    "area": area.model_dump(),
                    "composition_id": intent.scope.composition_id,
                },
                tail,
            )
        elif intent.scope.kind == "image_region":
            region = VisualRegionConfig.model_validate(intent.scope.region)
            region.require_region()
            if (region.camera_id, region.source_id) != (
                sources[0]["camera_id"],
                sources[0]["source_id"],
            ) or region.framing != "passive":
                raise ValueError(
                    "The selected region must belong to this source and use passive observation"
                )
            tail = add("region", "camera.panorama_region", region.model_dump(), tail)
            tail = add(
                "occurrence",
                "camera.region_occurrence",
                {
                    **occurrence,
                    "mode": visit_mode,
                    "categories": condition.categories,
                    "region_name": region.name,
                },
                tail,
                port="observations",
            )
        else:
            tail = add(
                "occurrence",
                "camera.frame_occurrence",
                {**occurrence, "categories": condition.categories},
                tail,
            )
    if associate:
        tail = add(
            "entity_activity",
            "vision.entity_activity",
            {
                "scope": association["scope"],
                "mode": "route" if intent.capability == "vision.route" else "occurrence",
                "evidence_timeout_seconds": condition.evidence_timeout_seconds,
                "continuity_seconds": association.get("horizon_seconds", 120),
                **({**occurrence, "visit_mode": visit_mode} if shared_visit else {}),
            },
            tail,
        )
    retain_captures = intent.consequence.capability == "core.record" and intent.consequence.parameters.get("captures_enabled") is True
    if intent.capability == "vision.recognition" and not scoped_recognition:
        tail = add("identity_context", "vision.identity_context", {"enabled": True, "late_enrichment": late_recognition}, tail)
        if not late_recognition:
            tail = add("identity_evidence", "vision.identity_evidence", {"enabled": True}, tail)
            tail = add("recognize", "vision.recognize_identity", {**condition.resource_parameters, "enabled": True}, tail)
    elif intent.capability == "vision.segmentation":
        tail = add(
            "detail",
            "vision.segment_instances",
            {
                **condition.resource_parameters,
                "attach_polygons": True,
                "attach_mask_artifacts": retain_captures,
            },
            tail,
        )
    elif intent.capability == "ai.context":
        late_context = intent.consequence.capability == "core.record"
        tail = add(
            "subject_image",
            "vision.crop_objects",
            {
                "bbox_field": "subject.bbox01",
                "fallback_to_detections": False,
                "missing_policy": "pass_through",
                "preserve_scene": False,
                "padding_ratio": 0,
                "output_artifact_name": "main" if late_context else "automatic_subject",
            },
            tail,
        )
        context_config = {
                **condition.resource_parameters,
                "emit_mode": "annotate",
                "input_artifact_name": "main" if late_context else "automatic_subject",
                "failure_policy": "drop",
                "fallback_profile_ids": [],
                "fallback_on_low_confidence": False,
                "reuse_last_decision_seconds": 0,
                "bind_subject_context": True,
        }
        if late_context:
            enrichment = {"nodes": [{"id": "condition", "operator": "ai.condition_filter", "config": context_config}],
                          "edges": [], "entry": "condition", "exit": "condition"}
        else:
            tail = add("condition", "ai.condition_filter", context_config, tail)
    if late_recognition:
        enrichment = {"nodes": [
            {"id": "identity_evidence", "operator": "vision.identity_evidence", "config": {"enabled": True, "late_enrichment": True}},
            {"id": "recognize", "operator": "vision.recognize_identity", "config": {**condition.resource_parameters, "enabled": True, "late_enrichment": True}}],
            "edges": [{"from": {"node": "identity_evidence", "port": "out"}, "to": {"node": "recognize", "port": "in"},
                       "queue": {"max_items": 1, "drop_policy": "block"}}],
            "entry": "identity_evidence", "exit": "recognize"}
    if intent.capability in {"vision.pose", "vision.gestures", "vision.segmentation"}:
        tail = add(
            "public_detail",
            "vision.observation_detail",
            {"kind": intent.capability.split(".")[1]},
            tail,
        )
    if retain_captures:
        tail = add("activity_capture", "vision.crop_objects", {
            "input_artifact_name": "main", "output_artifact_name": "activity_capture",
            "fallback_to_detections": False, "missing_policy": "pass_through", "use_segmentation": True,
        }, tail)
    tail = add("activity_evidence", "vision.activity_evidence", {}, tail)
    evidence_keys = [
        field
        for operator, field in (
            ("camera.frame_occurrence", "frame_occurrence"),
            ("camera.region_occurrence", "region_occurrence"),
            ("camera.area_occurrence", "area_occurrence"),
            ("core.stationary_event", "stationary_event"),
            ("vision.entity_activity", "entity_activity"),
            ("vision.recognize_identity", "recognition"),
            ("vision.observation_detail", "vision_observation"),
            ("ai.condition_filter", "condition_annotation"),
        )
        if any(node["operator"] == operator for node in nodes)
        # Identity evidence is source-specific; the private M3 review resolves it by entity.
        and not (scoped_recognition and field == "recognition")
        and not (shared_visit and field == "area_occurrence")
    ]
    contract = {
        "type": "packet",
        "version": 1,
        "payload_keys": [
            "subject",
            "camera_id",
            "frame_ts",
            "activity_observation",
            *(["capture_evidence", "source", "media"] if enrichment else []),
            *(["identity_binding"] if late_recognition else []),
            *evidence_keys,
            *(["native_observation"] if native else []),
        ],
        "artifacts": [],
        "optional_artifacts": (["main"] if enrichment else []) + (["activity_capture"] if retain_captures else []),
    }
    operators = {node["id"]: node["operator"] for node in nodes}
    for edge in edges:
        if operators[edge["from"]["node"]] not in {
            "camera.source",
            "vision.detect",
            "camera.camera_mapping",
        }:
            # Association emits batches; discarding their intermediate observations loses duration.
            edge["queue"] = {"max_items": 64, "drop_policy": "block"}
            edge["backpressure"] = {"mode": "block"}
            edge["lifecycle"] = {"compact_updates": False}
    graph = build_pipeline_graph_v2(
        graph_uid=intent.id,
        nodes=nodes,
        edges=edges,
        meta={
            "outputs": [
                {
                    "key": "automatic." + intent.id,
                    "name": intent.name,
                    "node_uid": tail,
                    "contract": contract,
                    "production_scope": "automatic-observation:" + source_preparation,
                    "state_owner": "automatic-observation",
                    "state_partition": "source-or-place",
                }
            ]
        },
    )
    return {
        "sources": sources,
        "graph": graph,
        "limitations": limitations,
        "preparation": preparation,
        "enrichment": enrichment,
        **({"place_fingerprint": intent.scope.place_fingerprint()}
           if late_recognition and intent.scope.kind != "camera" and hasattr(intent.scope, "place_fingerprint") else {}),
    }


def observation_diagnostics(*, intents, configuration, events, health):
    records = health.snapshot()["sources"]
    result = []
    for intent in intents:
        condition = ObservationCondition.model_validate(intent.condition)
        native = condition.native_observation
        sources, _, _ = resolve_sources(intent.scope, configuration)
        observations = []
        for source in sources:
            candidates = [record for record in records if record["camera_id"] == source["camera_id"]
                          and record["camera_source_id"] == source["source_id"]]
            latest = max(candidates, key=lambda record: record["last_seen_at_unix"], default={})
            observation = {"camera_id": source["camera_id"], "source_id": source["source_id"],
                           "camera_name": source["camera_name"], "source_name": source["source_name"],
                           "video": latest.get("status", "unknown")}
            if native and native.enabled:
                binding = native.sources.get(source["camera_id"])
                raw = events.cached_snapshot(camera_id=source["camera_id"],
                    **binding.signal.model_dump(exclude={"coverage_confirmed", "hold_seconds"})) if binding else {}
                if raw.get("observation") == "not_started":
                    state = "not_observed"
                elif raw.get("available") is not True:
                    state = "unavailable"
                elif raw.get("known") is not True or type(raw.get("value")) is not bool:
                    state = "unknown"
                else:
                    state = "active" if raw["value"] else "inactive"
                observation.update(native=state, fallback_to_video=native.fallback_to_video)
            observations.append(observation)
        result.append({"id": intent.id, "diagnostics": {"native_observation": {"sources": observations}}})
    return result


def _composition_label(composition):
    label = {"name": composition.name}
    if composition.meta.get("default_name_key") == "ground":
        label["default_name_key"] = "ground"
    return label


def observation_targets(*, configuration):
    settings = CamerasExtensionSettings.model_validate(
        configuration.settings.extensions.get("com.toposync.cameras", {})
    )
    targets = []
    for camera in settings.devices:
        scope = AutomaticScope(camera_ids=[camera.id])
        sources, _, reason = resolve_sources(scope, configuration)
        targets.append(
            {
                "id": "camera:" + camera.id,
                "name": camera.name or camera.id,
                "scope": scope.model_dump(mode="json"),
                "sources": sources,
                "reason": reason,
            }
        )
        if sources:
            targets.append(
                {
                    "id": "region:" + camera.id,
                    "name": camera.name or camera.id,
                    "scope": {
                        **scope.model_dump(mode="json"),
                        "kind": "image_region",
                        "region": {
                            "camera_id": camera.id,
                            "source_id": sources[0]["source_id"],
                            "framing": "passive",
                        },
                    },
                    "sources": sources,
                    "reason": reason,
                    "scope_operator": "camera.panorama_region",
                }
            )
    for composition in configuration.compositions:
        for element in composition.elements:
            area = resolve_composition_area(
                configuration.compositions, composition_id=composition.id, area_id=element.id
            )
            if area is None:
                continue
            scope = AutomaticScope(
                kind="physical_area", composition_id=composition.id, area_id=element.id
            )
            sources, _, reason = resolve_sources(scope, configuration)
            targets.append(
                {
                    "id": "area:" + composition.id + ":" + element.id,
                    "name": composition.name + " · " + area.name,
                    "composition": _composition_label(composition),
                    "area_name": area.name,
                    "preparations": {
                        "vision.associate_entities": {
                            "sources": [
                                {
                                    "camera_id": source["camera_id"],
                                    "source_id": source["source_id"],
                                    "identity_policy": "no_identification",
                                    "clock_domain": source["clock_domain"],
                                    "clock_uncertainty_seconds": None,
                                    "coordinate_reference": composition.id,
                                    "position_error_metres": None,
                                }
                                for source in sources
                            ],
                            "transitions": [],
                        }
                    },
                    "scope": scope.model_dump(mode="json"),
                    "sources": sources,
                    "reason": reason,
                }
            )
    return targets


def line_capabilities():
    return [
        {"id": LINE_OBSERVATION, "kind": "observation", "managed_only": True,
         "extension_id": "com.toposync.cameras", "scopes": ["camera"], "required_consents": [],
         "title": {"en": "Protection from the composition", "pt-BR": "Proteção da composição"},
         "operators": ["camera.source", "vision.detect", "camera.camera_mapping", "vision.track",
                       "camera.line_crossing", "camera.passage_exposure", "camera.unusual_passage", "core.filter"],
         "planner": "automatic.plan.camera_observation", "required_features": ["tracking"],
         "diagnostics_provider": "automatic.diagnostics.camera_lines",
         "managed_status_operator": "camera.unusual_passage",
         "preparation_validator": "automatic.validate.camera_observation",
         "fields": [
             {"name": "learning_enabled", "type": "boolean", "default": True,
              "title": {"en": "Learn passage patterns", "pt-BR": "Aprender hábitos de passagem"}},
             {"name": "behavioral_alerts_enabled", "type": "boolean", "default": False,
              "title": {"en": "Notify about unusual passages", "pt-BR": "Avisar sobre passagens incomuns"}},
         ]},
        {"id": LINE_NOTICE, "kind": "consequence", "managed_only": True, "extension_id": "com.toposync.cameras",
         "title": {"en": "Platform notice", "pt-BR": "Aviso da plataforma"},
         "operators": ["core.notify"], "required_consents": [], "planner": "automatic.plan.line_notice"},
    ]


def line_notice(*, consequence, configuration):
    return {"operator": "core.notify", "config": {
        "notification_type": "pipelines.event", "realtime": True, "priority": "medium",
        "dedupe_by_occurrence": True, "dedupe_key_template": "{{subject.id}}",
        "title": "{{payload.line_crossing.notice_title}}", "description": "{{payload.line_crossing.notice_description}}",
        "include_payload_paths": ["line_crossing", "unusual_passage"],
        "localized_text_path": "line_crossing.notice_translations",
    }}


def _supports_line_source(composition, camera_id, source):
    calibrations = []
    for element in composition.elements:
        if element.props.get("camera_id") != camera_id:
            continue
        panorama = element.props.get("panorama_mapping")
        if (isinstance(panorama, dict) and panorama.get("status") == "ready"
                and panorama.get("source_id") == source.id and panorama.get("job_id")
                and type(panorama.get("revision")) is int and panorama["revision"] > 0):
            return True
        calibrations.extend(item for item in _parse_mapping_control_point_sets_from_props(element.props)
            if len(item.control_points) >= 4 and _control_point_set_matches_source_scope(
                item, source_id=source.id, source_role=source.role, source_view_id=source.view_id
            ))
    # A movable lens with a legacy unbound homography can project the wrong scene precisely.
    return bool(calibrations) and (not source.origin.has_ptz or all(
        item.pose_reference is not None or item.requires_pose_evidence for item in calibrations
    ))


def _live_identifier(camera_id, composition_id=""):
    digest = hashlib.sha256(json.dumps([camera_id, composition_id]).encode()).hexdigest()
    return "managed_live_" + digest[:40]


def live_capabilities():
    return [
        {"id": LIVE_DETECTION, "kind": "observation", "managed_only": True, "live_observation": True,
         "extension_id": "com.toposync.cameras", "scopes": ["camera"],
         "title": {"en": "Live person detection", "pt-BR": "Detecção de pessoas ao vivo"},
         "operators": ["camera.source", "vision.detect", "camera.live_positions"],
         "required_features": ["tracking"], "planner": "automatic.plan.camera_observation"},
        {"id": LIVE_OUTPUT, "kind": "consequence", "managed_only": True,
         "extension_id": "com.toposync.cameras", "operators": ["core.sink"],
         "planner": "automatic.plan.live_output"},
    ]


def managed_live_rules(*, configuration):
    settings = CamerasExtensionSettings.model_validate(configuration.settings.extensions.get("com.toposync.cameras", {}))
    rules = []
    for camera in settings.devices:
        name = " ".join((camera.name or camera.id).split())[:160] or camera.id
        scope = AutomaticScope(camera_ids=[camera.id])
        sources, _, reason = resolve_sources(scope, configuration)
        summary = {"camera_id": camera.id, "camera_name": name, "live_observation": True}
        if camera.metadata.get("exclude_automatic") is True:
            reason = "camera_excluded"
        elif not camera.enabled:
            reason = "camera_disabled"
        if reason:
            rules.append({"id": _live_identifier(camera.id), "name": name, "capability": LIVE_DETECTION,
                          "summary": {**summary, "show_in_review": False}, "reason": reason, "sources": []})
            continue
        video = next(item for item in camera.sources if item.id == sources[0]["source_id"])
        # Always retain the image-only branch, even during calibration loss or review.
        views = [None]
        for composition in configuration.compositions:
            if _supports_line_source(composition, camera.id, video):
                views.append(composition)
        for composition in views:
            place = composition.id if composition else ""
            identifier = _live_identifier(camera.id, place)
            intent = AutomaticIntent(id=identifier, name=name, capability=LIVE_DETECTION,
                scope=scope.model_copy(update={"composition_id": place}), consequence={"capability": LIVE_OUTPUT})
            rules.append({
                "id": identifier, "name": name, "capability": LIVE_DETECTION,
                "summary": {**summary, "composition_id": place,
                            **({"composition": _composition_label(composition)} if composition else {})},
                "intent": intent.model_dump(mode="json"), "sources": sources, "volatile_preparation": True,
                "preparation": observation_preparation(intent=intent, configuration=configuration),
                "requires_approval": [_live_identifier(camera.id)] if place else [],
            })
    return rules


def managed_line_rules(*, configuration):
    from .line_barriers import resolve_barriers

    settings = CamerasExtensionSettings.model_validate(configuration.settings.extensions.get("com.toposync.cameras", {}))
    names = {camera.id: camera.name or camera.id for camera in settings.devices}
    excluded = {camera.id for camera in settings.devices if camera.metadata.get("exclude_automatic") is True}
    rules = []
    approved = configuration.settings.core.get("automatic", {}).get("managed_preparations", {})
    for composition in configuration.compositions:
        barriers, _ = resolve_barriers(composition)
        camera_ids = sorted({element.props["camera_id"] for element in composition.elements
            if element.type == "com.toposync.cameras.camera" and isinstance(element.props.get("camera_id"), str)
            and element.props["camera_id"]})
        for camera_id in camera_ids or [""]:
            fingerprint = hashlib.sha256(json.dumps([composition.id, camera_id]).encode()).hexdigest()[:40]
            identifier = "managed_lines_" + fingerprint
            entry = {"id": identifier, "name": composition.name + (" · " + names.get(camera_id, camera_id) if camera_id else ""), "capability": LINE_OBSERVATION,
                     "summary": {"show_in_review": bool(barriers), "barrier_count": len(barriers),
                                 "composition_id": composition.id, "camera_id": camera_id,
                                 "composition": _composition_label(composition),
                                 "camera_name": names.get(camera_id, camera_id)},
                     "reason": "no_barriers" if not barriers else "mapping_required", "sources": []}
            rules.append(entry)
            if not camera_id:
                continue
            if camera_id in excluded:
                entry.update(reason="camera_excluded")
                entry["summary"]["show_in_review"] = False
                continue
            entry["requires_approval"] = [_live_identifier(camera_id), _live_identifier(camera_id, composition.id)]
            entry["summary"]["notice_filter"] = {"line_crossing.composition_id": composition.id, "line_crossing.camera_id": camera_id}
            scope = AutomaticScope(kind="camera", camera_ids=[camera_id], composition_id=composition.id)
            sources, _, _ = resolve_sources(scope, configuration, project_camera=True)
            entry["sources"] = sources
            entry["volatile_preparation"] = bool(barriers and sources)
            if not sources:
                continue
            intent = AutomaticIntent(id=identifier, name=(composition.name + " · " + sources[0]["camera_name"])[:160],
                capability=LINE_OBSERVATION, scope=scope, consequence={"capability": LINE_NOTICE})
            entry.update(preparation=observation_preparation(intent=intent, configuration=configuration),
                         name=intent.name)
            if identifier in approved and approved[identifier] != entry["preparation"]:
                # Recompute the old format on the current physical source. Only an exact
                # match can transfer an existing approval to the label-independent format.
                legacy, _ = observation_preparations(intent=intent, configuration=configuration, legacy_view_labels=True)
                if legacy == approved[identifier]:
                    entry["previous_preparation"] = legacy
            if barriers:
                entry.update(intent=intent.model_dump(mode="json"), reason=None)
    return rules


def register_automatic_planner(services):
    async def current_mapping_available(*, intent, configuration):
        if (intent.scope.kind != "physical_area" and intent.capability != LINE_OBSERVATION
                and not (intent.capability == LIVE_DETECTION and intent.scope.composition_id)):
            return True
        sources, _, _ = resolve_sources(intent.scope, configuration, project_camera=intent.capability == LINE_OBSERVATION)
        for source in sources:
            references = [element.props["panorama_mapping"]
                for composition in configuration.compositions if composition.id == intent.scope.composition_id
                for element in composition.elements
                if element.props.get("camera_id") == source["camera_id"]
                and element.props.get("panorama_mapping") is not None
                and (intent.capability not in {LINE_OBSERVATION, LIVE_DETECTION} or isinstance(element.props["panorama_mapping"], dict)
                     and element.props["panorama_mapping"].get("source_id") == source["source_id"])]
            if not references:
                continue
            try:
                active = await services.call("cameras.panorama.get_active", camera_id=source["camera_id"],
                    source_id=source["source_id"], composition_id=intent.scope.composition_id)
            except Exception:
                return False
            if not isinstance(active, dict) or active.get("applies") is not True or active.get("reason"):
                return False
            job = active.get("job")
            if not isinstance(job, dict) or any(
                not isinstance(reference, dict)
                or job.get("id") != reference.get("job_id")
                or job.get("revision") != reference.get("revision")
                or job.get("source_id") != source["source_id"]
                for reference in references
            ):
                return False
        return True

    async def validate(**kwargs):
        return validate_observation_preparation(**kwargs) and await current_mapping_available(
            intent=kwargs["intent"], configuration=kwargs["configuration"])

    async def plan(**kwargs):
        result = plan_observation(**kwargs)
        intent = kwargs["intent"]
        blockers = []
        if result.get("graph"):
            configuration = kwargs["configuration"]
            settings = CamerasExtensionSettings.model_validate(configuration.settings.extensions.get("com.toposync.cameras", {}))
            shared = {(camera.id, video.id) for camera in settings.devices for video in camera.sources
                      if video.ingest.mode != "direct"}
            registered = services.list_ids("streaming.ingest.")
            for source in result["sources"]:
                if (source["camera_id"], source["source_id"]) not in shared:
                    continue
                issue = None
                if "streaming.ingest.config_blocker" in registered:
                    issue = await services.call("streaming.ingest.config_blocker", configuration=configuration,
                                                camera_id=source["camera_id"], source_id=source["source_id"])
                elif "streaming.ingest.resolve_camera_source" not in registered:
                    issue = "source_ingest_unavailable"
                if issue and issue not in blockers:
                    blockers.append(issue)
        if blockers and intent.capability not in {LINE_OBSERVATION, LIVE_DETECTION}:
            result.pop("graph")
            result.update(state="unavailable", reason=blockers[0], summary={"blocking_reasons": blockers})
            return result
        if result.get("graph") and intent.capability in {LINE_OBSERVATION, LIVE_DETECTION}:
            model_id = ObservationCondition.model_validate(intent.condition).model_id
            try:
                issue = await services.call("vision.detector.config_blocker", model_id=model_id)
            except KeyError:
                issue = "vision_model_unresolved"
            if issue:
                blockers.append(issue)
            if blockers:
                result.pop("graph")
                result.update(state="unavailable", reason=blockers[0], summary={
                    "blocking_reasons": blockers, "model_id": model_id,
                    **({"action": "processing_servers", "preparation_issue": {
                        "code": issue, "operator": "vision.detect", "processing_server_id": "local",
                        "severity": "error", "model_id": model_id,
                    }} if issue else {}),
                })
                return result
        if result.get("graph") and not await current_mapping_available(**kwargs):
            result.pop("graph")
            result.update(state="unavailable", reason="source_preparation_changed")
            return result
        condition = ObservationCondition.model_validate(kwargs["intent"].condition)
        if (result.get("graph") and intent.capability in VISIT_CAPABILITIES
                and "vision.detector.categories" in services.list_ids("vision.detector.")):
            supported = await services.call("vision.detector.categories", model_id=condition.model_id)
            # Unknown models are handled by the compiler's existing server diagnostics.
            if supported is not None and not set(condition.categories).issubset(supported):
                result.pop("graph")
                result.update(state="unavailable", reason="category_not_supported")
                return result
        if (
            result.get("graph")
            and condition.native_observation
            and condition.native_observation.enabled
        ):
            qualification = hashlib.sha256(json.dumps({
                "preparation": result["preparation"],
                "selection": condition.native_observation.model_dump(exclude={"fallback_to_video"}),
            }, sort_keys=True).encode()).hexdigest()
            previous = next((pipeline for pipeline in kwargs["configuration"].pipelines
                             if pipeline.graph.get("meta", {}).get("automatic", {}).get("intent_id") == kwargs["intent"].id), None)
            if previous and previous.graph["meta"].get("native_observation_qualification") == qualification:
                result["graph"]["meta"]["native_observation_qualification"] = qualification
                return result
            try:
                await services.call(
                    "automatic.qualify.camera_native",
                    configuration=kwargs["configuration"],
                    selection=condition.native_observation,
                )
                result["graph"]["meta"]["native_observation_qualification"] = qualification
            except Exception:
                result.pop("graph")
                result.update(state="unavailable", reason="native_source_qualification_required")
        return result

    async def line_diagnostics(*, intents, configuration):
        entries = []
        for intent in intents:
            status = await services.call("cameras.passage_history.status", composition_id=intent.scope.composition_id,
                                         camera_id=intent.scope.camera_ids[0])
            sources, _, _ = resolve_sources(intent.scope, configuration, project_camera=True)
            if sources and "cameras.source_health.snapshot" in services.list_ids("cameras.source_health.snapshot"):
                health = await services.call("cameras.source_health.snapshot", camera_id=intent.scope.camera_ids[0])
                candidates = [record for record in health["sources"] if record.get("camera_source_id") == sources[0]["source_id"]]
                latest = max(candidates, key=lambda record: record.get("last_seen_at_unix", 0), default={})
                if latest.get("ingest_blocking_errors"):
                    status["source_issue"] = "source_ingest_unavailable"
                elif latest.get("status") in {"unreachable", "unauthorized", "error", "stale"}:
                    status["source_issue"] = "source_offline"
            entry = {"id": intent.id, "diagnostics": {"observation": status}}
            if status.get("source_issue"):
                entry.update(state="unavailable", reason=status["source_issue"])
            elif status.get("observed") or status.get("recent_passage"):
                entry.update(state="active", reason=None)
            entries.append(entry)
        return entries

    services.register("automatic.diagnostics.camera_lines", line_diagnostics)
    services.register("automatic.managed.camera_lines", managed_line_rules)
    services.register("automatic.managed.camera_live", managed_live_rules)
    services.register("automatic.catalog.camera_live", live_capabilities)
    services.register("automatic.plan.live_output", lambda **_: {"operator": "core.sink", "config": {}})
    services.register("automatic.catalog.camera_lines", line_capabilities)
    services.register("automatic.plan.line_notice", line_notice)
    services.register("automatic.plan.camera_observation", plan)
    services.register("automatic.validate.camera_observation", validate)
    services.register("automatic.sources.cameras", resolve_sources)
    services.register("automatic.targets.cameras", observation_targets)
