from __future__ import annotations

from toposync.runtime.pipelines.inspection import inspection_execution

import math
import time
import uuid
from collections import deque
from copy import deepcopy
from dataclasses import dataclass, field, replace
from typing import Any

from toposync.runtime.pipelines.execution import TransformOperatorRuntime
from toposync.runtime.pipelines.runtime import Lifecycle, Packet
from toposync.runtime.pipelines.packet_contract import resolve_frame_freshness, resolve_media_ts
from toposync.runtime.pipelines.subject_lifecycle import ClosedSubjectLedger

from ...pipelines.schemas import VisionSpatialRelationEventConfig
from ..contracts import normalize_bbox01


def _text(value: Any) -> str:
    return str(value or "").strip()


def _label(value: Any) -> str:
    return _text(value).lower()


def _bbox(raw: Any) -> tuple[float, float, float, float] | None:
    if not isinstance(raw, (list, tuple)) or len(raw) < 4:
        return None
    try:
        values = tuple(float(raw[index]) for index in range(4))
    except Exception:
        return None
    if not all(math.isfinite(value) for value in values):
        return None
    return normalize_bbox01(values)


def _world_anchor(raw: Any) -> dict[str, float] | None:
    if not isinstance(raw, dict):
        return None
    out: dict[str, float] = {}
    for axis in ("x", "y", "z", "confidence"):
        if raw.get(axis) is None:
            continue
        try:
            value = float(raw[axis])
        except Exception:
            continue
        if math.isfinite(value):
            out[axis] = max(0.0, min(1.0, value)) if axis == "confidence" else value
    if "x" not in out or "z" not in out:
        return None
    return out


def _world_distance(left: dict[str, float], right: dict[str, float]) -> float:
    return math.hypot(float(right["x"]) - float(left["x"]), float(right["z"]) - float(left["z"]))


def _world_anchor_meets_confidence(
    anchor: dict[str, float] | None,
    *,
    minimum: float,
) -> bool:
    if anchor is None or "confidence" not in anchor:
        return False
    return float(anchor["confidence"]) >= float(minimum)


def _panorama_reference(member: dict[str, Any]) -> tuple[Any, ...] | None:
    anchor = _world_anchor(member.get("world_anchor"))
    mapping = member.get("mapping")
    if anchor is None or "confidence" in member["world_anchor"] or not isinstance(mapping, dict):
        return None
    revision = mapping.get("panorama_revision")
    quality = mapping.get("quality")
    model = mapping.get("projection_model")
    pose = mapping.get("pose_evidence")
    if (
        mapping.get("status") != "mapped"
        or not isinstance(quality, dict) or quality.get("status") != "ready"
        or type(revision) is not int or revision < 1
        or any(not isinstance(value, str) or not value.strip() for value in (
            mapping.get("composition_id"), mapping.get("calibrated_view_id"),
        ))
        or (model, pose) not in (
            ("panorama_image_ground_v1", "fixed_source_frame"),
            ("panorama_ray_ground_v1", "numeric_pose"),
            ("panorama_ray_ground_v1", "visual_frame_rotation"),
        )
    ):
        return None
    reference = (mapping["composition_id"], mapping["calibrated_view_id"], revision, model, pose)
    if pose == "visual_frame_rotation":
        localization = mapping.get("visual_localization")
        if (
            not isinstance(localization, dict)
            or not isinstance(member.get("capture_evidence"), dict)
            or localization.get("capture_evidence") != member["capture_evidence"]
            or any(not isinstance(value, str) or not value.strip() for value in (
                localization.get("source_artifact_id"), localization.get("geometry_digest"),
            ))
        ):
            return None
        reference += (localization["source_artifact_id"], localization["geometry_digest"])
    return reference


def _trusted_world_envelope(match: _RelationMatch) -> dict[str, Any]:
    assert match.left.world_anchor is not None
    assert match.right.world_anchor is not None
    anchors = (match.left.world_anchor, match.right.world_anchor)
    center = {
        axis: sum(float(anchor[axis]) for anchor in anchors if axis in anchor)
        / sum(1 for anchor in anchors if axis in anchor)
        for axis in ("x", "y", "z")
        if any(axis in anchor for anchor in anchors)
    }
    return {
        "center": center,
        "radius_meters": max(_world_distance(center, anchor) for anchor in anchors),
        "member_count": len(anchors),
    }


def _bbox_center_distance(
    left: tuple[float, float, float, float],
    right: tuple[float, float, float, float],
) -> float:
    left_x = (float(left[0]) + float(left[2])) / 2.0
    left_y = (float(left[1]) + float(left[3])) / 2.0
    right_x = (float(right[0]) + float(right[2])) / 2.0
    right_y = (float(right[1]) + float(right[3])) / 2.0
    return math.hypot(right_x - left_x, right_y - left_y)


def _lifecycle(raw: Any, fallback: Lifecycle) -> Lifecycle:
    value = _label(raw)
    if value == Lifecycle.OPEN.value:
        return Lifecycle.OPEN
    if value == Lifecycle.CLOSE.value:
        return Lifecycle.CLOSE
    if value == Lifecycle.UPDATE.value:
        return Lifecycle.UPDATE
    return fallback


@dataclass(frozen=True, slots=True)
class _Member:
    event_id: str
    category: str
    confidence: float
    bbox01: tuple[float, float, float, float]
    world_anchor: dict[str, float] | None
    panorama_reference: tuple[Any, ...] | None
    active: bool
    media_ts: float
    evidence: dict[str, Any]


@dataclass(frozen=True, slots=True)
class _GroupSnapshot:
    group_event_id: str
    group_event_code: str
    source_stream_id: str
    camera_id: str
    lifecycle: Lifecycle
    members: tuple[_Member, ...]
    bbox01: tuple[float, float, float, float]


@dataclass(frozen=True, slots=True)
class _RelationMatch:
    left: _Member
    right: _Member
    coordinate_space: str
    distance: float
    threshold: float


@dataclass(slots=True)
class _RelationState:
    group_event_id: str
    group_event_code: str
    source_stream_id: str
    camera_id: str
    last_input_monotonic: float
    last_packet: Packet
    last_bbox01: tuple[float, float, float, float]
    last_members: tuple[_Member, ...] = field(default_factory=tuple)
    last_match: _RelationMatch | None = None
    visit_pair: tuple[str, str] | None = None
    observed_outside: bool = False
    visits: deque[float] = field(default_factory=lambda: deque(maxlen=256))
    visits_overflow_until: float = float("-inf")
    last_positive_media_ts: float | None = None
    capture: tuple[str, int, int] | None = None
    published_at: float = float("-inf")
    media_ts: float = float("-inf")
    observed_duration_seconds: float = 0.0
    losing_since_monotonic: float | None = None
    loss_reason: str = ""
    last_emit_monotonic: float | None = None
    relation_event_id: str = ""
    relation_event_code: str = ""
    correlation_id: str = ""

    @property
    def opened(self) -> bool:
        return bool(self.relation_event_id)


class VisionSpatialRelationEventRuntime(TransformOperatorRuntime):
    def __init__(
        self,
        config: dict[str, Any],
        *,
        operator_id: str = "vision.spatial_relation_event",
    ) -> None:
        self._config = VisionSpatialRelationEventConfig.model_validate(config)
        self._operator_id = _text(operator_id) or "vision.spatial_relation_event"
        self._states_by_group: dict[tuple[str, str, str], _RelationState] = {}
        self._closed_groups = ClosedSubjectLedger()
        self._next_event_number_by_source_stream: dict[str, int] = {}

    async def shutdown(self) -> None:
        self._states_by_group.clear()
        self._closed_groups.clear()

    async def run(self, context) -> None:  # noqa: ANN001
        while not context.is_cancelled():
            packet = await context.read(port="in", timeout_s=0.2)
            started_ns = time.monotonic_ns()
            try:
                with inspection_execution(context, packet):
                    outputs = (
                        self._flush_due(now_monotonic=time.monotonic())
                        if packet is None
                        else await self.process_packet(packet, context)
                    )
            except Exception as exc:  # noqa: BLE001
                context.metrics.record_error(exc)
                context.logger.exception("Node '%s' failed to process packet", context.node_id)
                continue
            context.metrics.record_latency(
                max(0.0, (time.monotonic_ns() - started_ns) / 1_000_000.0)
            )
            if packet is not None:
                context.metrics.record_completion()
            for output in outputs:
                await context.emit(output, port="out")

    def _extract_group(self, packet: Packet) -> _GroupSnapshot | None:
        subject = packet.payload.get("subject")
        if not isinstance(subject, dict) or _label(subject.get("type")) != "group_event":
            return None
        group_event_id = _text(subject.get("id")) or _text(packet.payload.get("group_event_id"))
        if not group_event_id:
            return None
        raw_members = subject.get("members")
        if not isinstance(raw_members, list):
            return None
        members: list[_Member] = []
        for raw in raw_members:
            if not isinstance(raw, dict):
                continue
            event_id = _text(raw.get("event_id"))
            category = _label(raw.get("category"))
            bbox01 = _bbox(raw.get("bbox01"))
            if not event_id or not category or bbox01 is None:
                continue
            try:
                confidence = float(raw.get("confidence", 0.0) or 0.0)
            except Exception:
                confidence = 0.0
            if not math.isfinite(confidence):
                confidence = 0.0
            # Group publication belongs to its triggering member, not every member.
            member_packet = replace(packet, payload=raw)
            freshness = resolve_frame_freshness(member_packet)
            evidence = raw.get("capture_evidence")
            group_evidence = packet.payload.get("capture_evidence")
            member_ts = raw.get("frame_ts")
            if (
                freshness.age_seconds is None
                or freshness.age_seconds > self._config.stale_timeout_seconds
                or not isinstance(group_evidence, dict)
                or (evidence["capture_instance"], evidence["generation"])
                != (group_evidence.get("capture_instance"), group_evidence.get("generation"))
                or isinstance(member_ts, bool)
                or not isinstance(member_ts, (int, float))
                or not math.isfinite(member_ts)
                or not 0 <= resolve_media_ts(packet) - member_ts <= self._config.stale_timeout_seconds
            ):
                continue
            evidence_details = deepcopy({key: raw[key] for key in (
                "capture_evidence", "image_observation", "source_anchor", "world_projection"
            ) if key in raw})
            mapping = raw.get("mapping")
            if isinstance(mapping, dict):
                evidence_details["mapping"] = deepcopy({key: mapping[key] for key in (
                    "status", "composition_id", "calibrated_view_id", "panorama_revision",
                    "projection_model", "pose_evidence", "quality", "visual_localization"
                ) if key in mapping})
            members.append(
                _Member(
                    event_id=event_id,
                    category=category,
                    confidence=max(0.0, min(1.0, confidence)),
                    bbox01=bbox01,
                    world_anchor=_world_anchor(raw.get("world_anchor")),
                    panorama_reference=_panorama_reference(raw),
                    active=bool(raw.get("active", True)),
                    media_ts=float(member_ts),
                    evidence=evidence_details,
                )
            )
        bbox01 = _bbox(packet.payload.get("group_bbox01")) or _bbox(subject.get("bbox01"))
        if bbox01 is None:
            bbox01 = (0.0, 0.0, 1.0, 1.0)
        source_stream_id = (
            _text(packet.payload.get("source_stream_id"))
            or _text(packet.metadata.get("source_stream_id"))
            or packet.stream_id
        )
        return _GroupSnapshot(
            group_event_id=group_event_id,
            group_event_code=_text(packet.payload.get("group_event_code")),
            source_stream_id=source_stream_id,
            camera_id=(
                _text(packet.payload.get("camera_id"))
                or _text(packet.metadata.get("camera_id"))
                or source_stream_id
            ),
            lifecycle=_lifecycle(subject.get("lifecycle"), packet.lifecycle),
            members=tuple(members),
            bbox01=bbox01,
        )

    def _best_match(
        self,
        members: tuple[_Member, ...],
        *,
        use_exit_threshold: bool,
        preferred: _RelationMatch | None = None,
        require_proximity: bool = True,
    ) -> _RelationMatch | None:
        category_groups = list(self._config.required_categories.values())
        left_categories = set(category_groups[0])
        right_categories = set(category_groups[1])
        left_members = [
            item for item in members if item.active and item.category in left_categories
        ]
        right_members = [
            item for item in members if item.active and item.category in right_categories
        ]
        best: tuple[float, _RelationMatch] | None = None
        for left in left_members:
            for right in right_members:
                minimum_world_confidence = float(self._config.minimum_world_anchor_confidence)
                confidence_accepted = _world_anchor_meets_confidence(
                    left.world_anchor,
                    minimum=minimum_world_confidence,
                ) and _world_anchor_meets_confidence(
                    right.world_anchor,
                    minimum=minimum_world_confidence,
                )
                # Calibrated geometry has provenance, not a fabricated probability.
                geometry_accepted = (
                    left.panorama_reference is not None
                    and left.panorama_reference == right.panorama_reference
                )
                if confidence_accepted or geometry_accepted:
                    coordinate_space = "world"
                    assert left.world_anchor is not None
                    assert right.world_anchor is not None
                    distance = _world_distance(left.world_anchor, right.world_anchor)
                    threshold = (
                        float(self._config.exit_distance_meters)
                        if use_exit_threshold
                        else float(self._config.enter_distance_meters)
                    )
                else:
                    coordinate_space = "image"
                    distance = _bbox_center_distance(left.bbox01, right.bbox01)
                    threshold = (
                        float(self._config.exit_image_center_distance)
                        if use_exit_threshold
                        else float(self._config.enter_image_center_distance)
                    )
                if require_proximity and distance > threshold:
                    continue
                match = _RelationMatch(
                    left=left,
                    right=right,
                    coordinate_space=coordinate_space,
                    distance=distance,
                    threshold=threshold,
                )
                if preferred is not None and (left.event_id, right.event_id) == (
                    preferred.left.event_id,
                    preferred.right.event_id,
                ):
                    return match
                score = distance / max(1e-9, threshold)
                if best is None or score < best[0]:
                    best = (score, match)
        return best[1] if best is not None else None

    def _next_relation_identity(self, state: _RelationState) -> None:
        next_number = (
            int(self._next_event_number_by_source_stream.get(state.source_stream_id, 0)) + 1
        )
        self._next_event_number_by_source_stream[state.source_stream_id] = next_number
        state.relation_event_code = str(next_number)
        state.relation_event_id = (
            f"{self._config.event_id_prefix}:{state.source_stream_id}:{state.relation_event_code}"
        )
        state.correlation_id = uuid.uuid4().hex

    def _relation_payload(
        self,
        state: _RelationState,
        *,
        lifecycle: Lifecycle,
        now_monotonic: float,
        reason: str,
    ) -> dict[str, Any]:
        source_payload = dict(state.last_packet.payload)
        match = state.last_match
        trusted_world_envelope = (
            _trusted_world_envelope(match)
            if match is not None and match.coordinate_space == "world"
            else None
        )
        matched_member_ids = (
            [match.left.event_id, match.right.event_id] if match is not None else []
        )
        active_members = [member for member in state.last_members if member.active]
        selected_members = [
            {"id": member.event_id, "label": member.category, "confidence": member.confidence,
             "bbox01": list(member.bbox01), "world_anchor": member.world_anchor, **deepcopy(member.evidence)}
            for member in ((match.left, match.right) if match else ())
        ]
        # Stored annotations stay compact; control consumers need the member's own pose below.
        for member in selected_members:
            if isinstance(member.get("mapping"), dict):
                member["mapping"].pop("visual_localization", None)
        projections = [item["world_projection"] if isinstance(item.get("world_projection"), dict) else {}
                       for item in selected_members]
        distance_quality = (
            "image" if match and match.coordinate_space == "image" else
            "extrapolated" if any(p.get("extrapolated") is True for p in projections) else
            "within_support" if len(projections) == 2 and all(p.get("extrapolated") is False for p in projections) else
            "unknown"
        )
        active_member_ids = sorted(member.event_id for member in active_members)
        confidence_members = (
            (match.left, match.right) if match is not None else tuple(active_members)
        )
        confidence = min((member.confidence for member in confidence_members), default=0.0)
        loss_seconds = (
            max(0.0, now_monotonic - state.losing_since_monotonic)
            if state.losing_since_monotonic is not None
            else 0.0
        )
        subject: dict[str, Any] = {
            "type": "spatial_relation_event",
            "id": state.relation_event_id,
            "lifecycle": lifecycle.value,
            "category": "spatial_relation",
            "confidence": confidence,
            "bbox01": list(state.last_bbox01),
            "member_event_ids": active_member_ids,
            "matched_member_event_ids": matched_member_ids,
            "members": [
                {"event_id": member.event_id, "role": role, "category": member.category,
                 "confidence": member.confidence, "bbox01": list(member.bbox01),
                 "world_anchor": deepcopy(member.world_anchor), "frame_ts": member.media_ts,
                 "active": member.active and member.event_id in active_member_ids,
                 **deepcopy(member.evidence)}
                for role, member in zip(self._config.required_categories,
                    (match.left, match.right) if match else ())
            ],
        }
        if trusted_world_envelope is not None:
            subject["world_envelope"] = dict(trusted_world_envelope)
            subject["world_anchor"] = dict(trusted_world_envelope["center"])
        while state.visits and state.visits[0] <= state.media_ts - self._config.visit_window_seconds:
            state.visits.popleft()
        visits_description = ""
        if len(state.visits) > 1:
            qualifier = "Pelo menos " if state.media_ts < state.visits_overflow_until else ""
            visits_description = (
                f"{qualifier}{len(state.visits)} aproximações do mesmo par, em "
                f"{self._config.visit_window_seconds:g} s de acompanhamento contínuo. "
            )
        relation = {
            "matched_members": selected_members,
            "distance_quality": distance_quality,
            "member_decisions": {
                member["event_id"]: deepcopy(member["stationary_event"])
                for member in (source_payload.get("subject") or {}).get("members", [])
                if isinstance(member, dict) and member.get("event_id") in matched_member_ids
                and isinstance(member.get("stationary_event"), dict)
            },
            "source_group_event_id": state.group_event_id,
            "source_group_event_code": state.group_event_code,
            "required_categories": {
                key: list(value) for key, value in self._config.required_categories.items()
            },
            "minimum_world_anchor_confidence": float(self._config.minimum_world_anchor_confidence),
            "matched_member_event_ids": matched_member_ids,
            "active_member_event_ids": active_member_ids,
            "coordinate_space": match.coordinate_space if match is not None else None,
            "distance": float(match.distance) if match is not None else None,
            "threshold": float(match.threshold) if match is not None else None,
            "dwell_seconds": state.observed_duration_seconds,
            "visits": {
                "count": len(state.visits),
                "description": visits_description,
                "window_seconds": self._config.visit_window_seconds,
                "count_is_lower_bound": state.media_ts < state.visits_overflow_until,
                "scope": "continuous_pair_tracking",
                "requires_observed_entry": True,
            },
            "loss_seconds": loss_seconds,
            "reason": _text(reason) or None,
        }
        for field_name in ("world", "world_anchor", "world_envelope"):
            source_payload.pop(field_name, None)
        source_payload["image_evidence"] = {
            "annotations": selected_members,
            "distance": relation["distance"],
            "coordinate_space": relation["coordinate_space"],
            "distance_quality": distance_quality,
        }
        source_payload.update(
            {
                "event_id": state.relation_event_id,
                "event_code": state.relation_event_code,
                "relation_event_id": state.relation_event_id,
                "relation_event_code": state.relation_event_code,
                "source_group_event_id": state.group_event_id,
                "source_group_event_code": state.group_event_code,
                "subject": subject,
                "spatial_relation_event": relation,
                "group_bbox01": list(state.last_bbox01),
                "correlation_id": state.correlation_id,
                "camera_id": state.camera_id,
                "source_stream_id": state.source_stream_id,
            }
        )
        if trusted_world_envelope is not None:
            center = dict(trusted_world_envelope["center"])
            source_payload["world"] = center
            source_payload["world_anchor"] = center
            source_payload["world_envelope"] = dict(trusted_world_envelope)
        vision_raw = source_payload.get("vision")
        vision = dict(vision_raw) if isinstance(vision_raw, dict) else {}
        vision["task"] = "spatial_relation_event"
        vision["spatial_relation_event"] = dict(relation)
        source_payload["vision"] = vision
        return source_payload

    def _build_packet(
        self,
        state: _RelationState,
        *,
        lifecycle: Lifecycle,
        now_monotonic: float,
        reason: str,
    ) -> Packet:
        payload = self._relation_payload(
            state,
            lifecycle=lifecycle,
            now_monotonic=now_monotonic,
            reason=reason,
        )
        metadata = dict(state.last_packet.metadata)
        metadata.update(
            {
                "operator_id": self._operator_id,
                "event_id": state.relation_event_id,
                "event_code": state.relation_event_code,
                "relation_event_id": state.relation_event_id,
                "relation_event_code": state.relation_event_code,
                "source_group_event_id": state.group_event_id,
                "subject_id": state.relation_event_id,
                "subject_type": "spatial_relation_event",
                "subject_lifecycle": lifecycle.value,
                "correlation_id": state.correlation_id,
                "camera_id": state.camera_id,
                "source_stream_id": state.source_stream_id,
                "vision_task": "spatial_relation_event",
            }
        )
        return Packet.create(
            stream_id=f"relation:{state.source_stream_id}:{state.relation_event_code}",
            lifecycle=lifecycle,
            payload=payload,
            artifacts=state.last_packet.artifacts,
            metadata=metadata,
            parent_packet_id=state.last_packet.packet_id,
        )

    def _close_state(
        self,
        state: _RelationState,
        *,
        now_monotonic: float,
        reason: str,
    ) -> Packet:
        packet = self._build_packet(
            state,
            lifecycle=Lifecycle.CLOSE,
            now_monotonic=now_monotonic,
            reason=reason,
        )
        if reason == "relation_lost" and state.observed_outside:
            state.relation_event_id = ""
            state.relation_event_code = ""
            state.correlation_id = ""
            state.last_positive_media_ts = None
            state.observed_duration_seconds = 0.0
            state.losing_since_monotonic = None
            state.last_match = None
        else:
            self._states_by_group.pop((state.source_stream_id, state.camera_id, state.group_event_id), None)
        return packet

    def _flush_due(self, *, now_monotonic: float) -> list[Packet]:
        outputs: list[Packet] = []
        for state in list(self._states_by_group.values()):
            stale_for = max(0.0, now_monotonic - state.last_input_monotonic)
            if stale_for >= float(self._config.stale_timeout_seconds):
                if state.opened:
                    outputs.append(
                        self._close_state(
                            state,
                            now_monotonic=now_monotonic,
                            reason="stale_timeout",
                        )
                    )
                else:
                    self._states_by_group.pop((state.source_stream_id, state.camera_id, state.group_event_id), None)
                continue
            if state.opened and state.losing_since_monotonic is not None:
                losing_for = max(0.0, now_monotonic - state.losing_since_monotonic)
                if losing_for >= float(self._config.close_grace_seconds):
                    outputs.append(
                        self._close_state(
                            state,
                            now_monotonic=now_monotonic,
                            reason=state.loss_reason or "relation_lost",
                        )
                    )
        return outputs

    async def process_packet(self, packet: Packet, context) -> list[Packet]:  # noqa: ANN001, ARG002
        now_monotonic = time.monotonic()
        outputs = self._flush_due(now_monotonic=now_monotonic)
        group = self._extract_group(packet)
        if group is None:
            return outputs

        key = (group.source_stream_id, group.camera_id, group.group_event_id)
        subject = packet.payload["subject"]
        if self._closed_groups.capacity_reached or self._closed_groups.observe(key, subject, retain=False):
            return outputs
        state = self._states_by_group.get(key)
        capture = None
        evidence = packet.payload.get("capture_evidence")
        media_ts = resolve_media_ts(packet)
        if group.lifecycle == Lifecycle.CLOSE and state is not None and state.capture is not None:
            if not isinstance(evidence, dict) or (
                evidence.get("capture_instance"), evidence.get("generation")
            ) != state.capture[:2]:
                return outputs
        if group.lifecycle != Lifecycle.CLOSE:
            freshness = resolve_frame_freshness(packet)
            if freshness.age_seconds is None or freshness.age_seconds > self._config.stale_timeout_seconds:
                if state is not None:
                    if state.opened:
                        outputs.append(self._close_state(state, now_monotonic=now_monotonic, reason="evidence_unavailable"))
                    else:
                        self._states_by_group.pop(key, None)
                return outputs
            capture = (evidence["capture_instance"], evidence["generation"], evidence["sequence"])
            if state is not None and state.capture is not None:
                if evidence["published_at"] < state.published_at:
                    return outputs
                if capture[0] == state.capture[0] and (capture[1] < state.capture[1] or (
                    capture[1] == state.capture[1] and capture[2] < state.capture[2]
                )):
                    return outputs
                if capture == state.capture and (media_ts != state.media_ts or packet.packet_id == state.last_packet.packet_id):
                    return outputs
                if capture[:2] != state.capture[:2]:
                    if state.opened:
                        outputs.append(self._close_state(state, now_monotonic=now_monotonic, reason="source_reset"))
                    self._states_by_group.pop(key, None)
                    state = None
                elif media_ts < state.media_ts:
                    return outputs
        if self._closed_groups.capacity_reached or self._closed_groups.observe(key, subject):
            return outputs
        if group.lifecycle == Lifecycle.CLOSE:
            self._closed_groups.close(key, subject)
            if state is None:
                return outputs
        relation_match = None
        if group.lifecycle != Lifecycle.CLOSE:
            relation_match = self._best_match(
                group.members,
                use_exit_threshold=bool(
                    state and (state.opened or state.last_match is not None)
                ),
                preferred=state.last_match if state else None,
            )
        if state is not None and state.last_match is not None and relation_match is not None:
            previous = state.last_match
            if (previous.left.event_id, previous.right.event_id) != (
                relation_match.left.event_id,
                relation_match.right.event_id,
            ):
                # Preserve the old packet and participants in its closing evidence.
                if state.opened:
                    outputs.append(
                        self._close_state(
                            state, now_monotonic=now_monotonic, reason="participants_changed"
                        )
                    )
                state = None
                relation_match = self._best_match(group.members, use_exit_threshold=False)
        if state is None:
            state = _RelationState(
                group_event_id=group.group_event_id,
                group_event_code=group.group_event_code,
                source_stream_id=group.source_stream_id,
                camera_id=group.camera_id,
                last_input_monotonic=now_monotonic,
                last_packet=packet,
                last_bbox01=group.bbox01,
            )
            self._states_by_group[key] = state
        state.group_event_code = group.group_event_code or state.group_event_code
        state.source_stream_id = group.source_stream_id or state.source_stream_id
        state.camera_id = group.camera_id or state.camera_id
        if capture != state.capture:
            state.last_input_monotonic = now_monotonic
        if capture is not None:
            state.capture = capture
            state.published_at = evidence["published_at"]
            state.media_ts = media_ts
        state.last_packet = packet
        state.last_members = group.members
        state.last_bbox01 = group.bbox01

        observed_pair = relation_match or self._best_match(
            group.members, use_exit_threshold=True, preferred=state.last_match, require_proximity=False
        )
        pair_ids = (observed_pair.left.event_id, observed_pair.right.event_id) if observed_pair else None
        if pair_ids is None or pair_ids != state.visit_pair:
            # Closing evidence retains observed history; recovery starts a new count.
            if not state.opened or pair_ids is not None:
                state.visits.clear()
                state.visits_overflow_until = float("-inf")
            state.observed_outside = False
            state.visit_pair = pair_ids
        if observed_pair is not None and relation_match is None and observed_pair.distance > observed_pair.threshold:
            state.observed_outside = True

        if relation_match is not None:
            pair_media_ts = min(relation_match.left.media_ts, relation_match.right.media_ts)
            if state.last_positive_media_ts is not None and state.losing_since_monotonic is None:
                state.observed_duration_seconds += max(
                    0.0, pair_media_ts - state.last_positive_media_ts
                )
            state.last_positive_media_ts = pair_media_ts
            state.last_match = relation_match
            state.losing_since_monotonic = None
            state.loss_reason = ""
            if not state.opened:
                if state.observed_duration_seconds >= float(self._config.dwell_seconds):
                    if state.observed_outside:
                        if len(state.visits) == state.visits.maxlen:
                            state.visits_overflow_until = state.visits[0] + self._config.visit_window_seconds
                        state.visits.append(pair_media_ts)
                    state.observed_outside = False
                    self._next_relation_identity(state)
                    state.last_emit_monotonic = now_monotonic
                    outputs.append(
                        self._build_packet(
                            state,
                            lifecycle=Lifecycle.OPEN,
                            now_monotonic=now_monotonic,
                            reason="confirmed",
                        )
                    )
                return outputs
            state.observed_outside = False
            interval = float(self._config.update_interval_seconds)
            last_emit = state.last_emit_monotonic
            if interval <= 0.0 or last_emit is None or (now_monotonic - last_emit) >= interval:
                state.last_emit_monotonic = now_monotonic
                outputs.append(
                    self._build_packet(
                        state,
                        lifecycle=Lifecycle.UPDATE,
                        now_monotonic=now_monotonic,
                        reason="confirmed",
                    )
                )
            return outputs

        if not state.opened:
            state.last_positive_media_ts = None
            state.observed_duration_seconds = 0.0
            state.last_match = None
            if group.lifecycle == Lifecycle.CLOSE:
                self._states_by_group.pop(key, None)
            return outputs

        if state.losing_since_monotonic is None:
            state.losing_since_monotonic = now_monotonic
            state.loss_reason = (
                "source_closed" if group.lifecycle == Lifecycle.CLOSE else "relation_lost"
            )
        if float(self._config.close_grace_seconds) <= 0.0:
            outputs.append(
                self._close_state(
                    state,
                    now_monotonic=now_monotonic,
                    reason=state.loss_reason,
                )
            )
        return outputs
