"""Image-derived pointing annotation, scoped to a current calibrated composition."""

from dataclasses import dataclass, replace
import hashlib
import math
import time
from typing import Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field

from toposync.runtime.config_store import ConfigStore
from toposync.runtime.pipelines.subject_lifecycle import ClosedSubjectLedger, capture_accepts_close
from toposync.runtime.pipelines.execution import TransformOperatorRuntime
from toposync.runtime.pipelines.packet_contract import resolve_media_ts, resolve_source_id
from toposync.runtime.pipelines.runtime import Lifecycle
from ..processing.metric_camera import MetricCamera, validate_pose_image_axes as _check_image_axes
from ..processing.pose_evidence import pose_frame_error, superseded_capture
from ..processing.person_pointing import aligned_pointing_ray, select_target
from ..processing.composition_revision import composition_revision


class PointingTargetConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    enabled: bool = True
    arm: Literal["auto", "gesture", "left", "right"] = "auto"
    ray_method: Literal["forearm", "head_index"] = "forearm"
    minimum_model_score: float = Field(default=0.65, ge=0, le=1)
    maximum_reprojection_error: float = Field(default=0.02, gt=0, le=0.03)
    cone_half_angle_degrees: float = Field(default=12, ge=5, le=30)
    maximum_distance_meters: float = Field(default=20, gt=0, le=100)
    maximum_frame_age_ms: float = Field(default=750, gt=0, le=5000)


def _current_pointing_gesture(vision, packet, *, actor, camera, stream, timestamp):
    gesture = vision.get("gestures")
    pose_frame = vision.get("pose_frame_packet_id")
    if not isinstance(gesture, dict) or (
        type(gesture.get("schema_version")) is not int
        or gesture["schema_version"] != 1
        or gesture.get("status") != "active"
        or gesture.get("coordinate_basis") != "body_relative_2d"
        or gesture.get("actor_subject_id") != actor
        or gesture.get("camera_id") != camera
        or gesture.get("source_stream_id") != stream
        or not pose_frame
        or pose_frame not in (packet.packet_id, packet.parent_packet_id)
        or gesture.get("frame_packet_id") != pose_frame
    ):
        return None
    captured_at = gesture.get("frame_ts")
    active, evidence = gesture.get("active"), gesture.get("side_evidence")
    if (
        type(captured_at) not in (int, float)
        or not timestamp - 0.001 <= captured_at <= timestamp + 0.001
        or not isinstance(active, list)
        or not isinstance(evidence, dict)
    ):
        return None
    matches = [
        item for item in active
        if isinstance(item, dict) and item.get("name") == "pointing_candidate"
        and item.get("side") in ("left", "right")
        and item.get("evidence") == "heuristic_2d" and item.get("evidence_current") is True
    ]
    if len(matches) != 1:
        return None
    side_evidence = evidence.get(matches[0]["side"])
    return matches[0] if isinstance(side_evidence, dict) and side_evidence.get("status") == "available" else None


@dataclass(slots=True)
class _PointingSample:
    timestamp: float
    epoch: tuple
    sequence: int
    published_at: float
    seen_monotonic: float
    target: tuple | None = None
    since: float = 0.0

    def sustained(self, target, previous):
        self.target = target
        self.since = self.timestamp
        if (previous and previous.epoch == self.epoch and previous.target == target
                and 0 < self.timestamp - previous.timestamp <= 0.300001):
            self.since = previous.since
        return self.timestamp - self.since >= 0.299999


def _check_current_calibration(composition, record, camera, packet):
    # Reuse the mapping parser and scope rules; do not invent an entity catalog.
    from .postprocess import (
        _parse_metric_calibrations_from_props,
        _control_point_set_matches_source_scope,
    )

    matching = [
        view
        for element in composition.elements
        if element.props.get("camera_id") == record["camera_id"]
        for view in _parse_metric_calibrations_from_props(element.props)
        if view.id == record.get("metric_calibration_id", record.get("calibrated_view_id"))
    ]
    if len(matching) != 1:
        raise ValueError("persisted_metric_calibration_required")
    view = matching[0]
    # MetricCamera.solve_metric_camera uses this exact digest; no other digest helper exists.
    if (
        hashlib.sha256(repr(view.ground_projection).encode()).hexdigest()
        != camera.calibration_digest
    ):
        raise ValueError("metric_calibration_changed")
    source = packet.payload.get("source") or {}
    if view.physical_view_id != record.get(
        "physical_view_id"
    ) or not _control_point_set_matches_source_scope(
        view,
        source_id=resolve_source_id(packet),
        source_role=source.get("role"),
        source_view_id=source.get("view_id"),
    ):
        raise ValueError("metric_camera_source_scope_mismatch")


class PointingTargetRuntime(TransformOperatorRuntime):
    def __init__(self, config, dependencies):
        self.config = PointingTargetConfig.model_validate(config)
        self.store = dependencies.config_store
        self.timestamps = {}
        self.closed_subjects = ClosedSubjectLedger()

    def _remember_closed_subject(self, key, subject=None):
        self.closed_subjects.close(key, subject)
        if self.closed_subjects.capacity_reached:
            self.timestamps.clear()

    def _release_samples(self, key, packet):
        subject, source, view = key
        closing = packet.lifecycle == Lifecycle.CLOSE
        # An actor ends across views. A stream close can omit the source
        # descriptor entirely, or name a specific source or view.
        if subject[2]:
            scoped = [k for k in self.timestamps if k[0] == subject]
        else:
            scoped = [
                k for k in self.timestamps
                if k[0][:2] == subject[:2]
                and (not source or k[1] == source) and (not view or k[2] == view)
            ]
        evidence = packet.payload.get("capture_evidence")
        selected = [
            k for k in scoped
            if not closing or capture_accepts_close(evidence, *self.timestamps[k].epoch)
        ]
        if scoped and not selected:
            return False
        for k in selected:
            del self.timestamps[k]
        if closing and subject[2]:
            self._remember_closed_subject(subject, packet.payload["subject"])
        elif closing:
            active = {k[0] for k in self.timestamps}
            for ended in {k[0] for k in selected} - active:
                self._remember_closed_subject(ended)
        return True

    def _prune_idle(self, now):
        cutoff = now - self.config.maximum_frame_age_ms / 1000
        expired = [key for key, sample in self.timestamps.items() if sample.seen_monotonic < cutoff]
        if expired:
            for key in expired:
                del self.timestamps[key]
            self.closed_subjects.retain_active(key[0] for key in self.timestamps)

    async def on_idle(self, context):
        self._prune_idle(time.monotonic())
        return []

    async def shutdown(self):
        self.timestamps.clear()
        self.closed_subjects.clear()

    async def run(self, context):
        try:
            await super().run(context)
        finally:
            self.timestamps.clear()
            self.closed_subjects.clear()

    async def process_packet(self, packet, context):
        from toposync.runtime.pipelines.packet_contract import resolve_frame_freshness

        now = time.monotonic()
        self._prune_idle(now)
        payload, timestamp = packet.payload, resolve_media_ts(packet)
        actor = (payload.get("subject") or {}).get("id")
        source = payload.get("source") or {}
        source_stream = payload.get("source_stream_id") or packet.stream_id
        camera_id = payload.get("camera_id")
        subject_key = (source_stream, camera_id, actor)
        key = (subject_key, resolve_source_id(packet), source.get("view_id"))
        subject_closed = self.closed_subjects.observe(subject_key, payload.get("subject") or {}, retain=False)
        spatial = dict(payload.get("spatial") or {})
        result = {
            "schema_version": 1,
            "actor_subject_id": actor,
            "frame_packet_id": packet.packet_id,
            "timestamp": timestamp,
            "units": "meters",
            "world_axes": "x_y_up_z",
            "ray_method": self.config.ray_method,
            "selected_entity_id": None,
            "candidates": [],
            "actions_authorized": False,
            "source_stream_id": source_stream,
            "source_id": resolve_source_id(packet),
            "camera_id": camera_id,
        }

        try:
            if packet.lifecycle == Lifecycle.CLOSE or not self.config.enabled:
                if self.config.enabled and actor and subject_closed:
                    raise ValueError("subject_closed")
                if not self._release_samples(key, packet):
                    return []
                raise ValueError("subject_closed" if packet.lifecycle == Lifecycle.CLOSE else "disabled")
            if self.closed_subjects.capacity_reached:
                raise ValueError("closed_subject_capacity_reached")
            if subject_closed:
                raise ValueError("subject_closed")
            if (
                not isinstance(actor, str)
                or not actor
                or not isinstance(camera_id, str)
                or not camera_id
                or not math.isfinite(timestamp)
            ):
                raise ValueError("tracked_subject_and_timestamp_required")
            related = [k for k in self.timestamps if k[0] == subject_key]
            freshness = resolve_frame_freshness(packet)
            age = freshness.age_seconds
            if age is None or age * 1000 > self.config.maximum_frame_age_ms:
                # Break dwell without losing ordering for later replayed packets.
                for scope in related:
                    self.timestamps[scope].target = None
                raise ValueError(freshness.reason if age is None else "frame_too_old")
            evidence = payload["capture_evidence"]
            epoch = (evidence.get("capture_instance"), evidence.get("generation"))
            previous = self.timestamps.get(key)
            if previous and previous.epoch == epoch and (
                timestamp <= previous.timestamp or evidence["sequence"] <= previous.sequence
            ):
                raise ValueError("non_increasing_timestamp")
            # Ordering is per view. Capture restarts and target continuity
            # apply to the whole subject, even when it returns to a prior view.
            for scope in related:
                prior = self.timestamps[scope]
                if superseded_capture(evidence, *prior.epoch, prior.published_at):
                    raise ValueError("superseded_capture_epoch")
            for scope in related:
                if self.timestamps[scope].epoch != epoch:
                    del self.timestamps[scope]
                elif scope != key:
                    self.timestamps[scope].target = None
            if key not in self.timestamps and len(self.timestamps) >= 256:
                oldest = next(iter(self.timestamps))
                self.timestamps.pop(oldest)
                if not any(k[0] == oldest[0] for k in self.timestamps):
                    self.closed_subjects.forget_active(oldest[0])
            if self.closed_subjects.observe(subject_key, payload.get("subject") or {}):
                raise ValueError("closed_subject_capacity_reached")
            self.timestamps[key] = sample = _PointingSample(
                timestamp,
                epoch,
                evidence["sequence"],
                evidence["published_at"],
                now,
            )
            result.update(frame_age_seconds=freshness.age_seconds, freshness_basis=freshness.basis)
            record, ground = spatial.get("camera") or {}, spatial.get("person_ground") or {}
            if (
                record.get("status") != "ready"
                or record.get("frame_packet_id") != packet.packet_id
                or record.get("camera_id") != payload.get("camera_id")
                or record.get("source_stream_id") != packet.stream_id
            ):
                raise ValueError("current_metric_camera_required")
            camera = MetricCamera.from_dict(record["geometry"])
            if (
                ground.get("status") != "estimated"
                or ground.get("frame_packet_id") != packet.packet_id
                or ground.get("actor_subject_id") != actor
                or ground.get("timestamp") != timestamp
                or ground.get("calibration_digest") != camera.calibration_digest
                or ground.get("units") != "meters"
                or ground.get("world_axes") != "x_y_up_z"
                or ground.get("camera_id", camera_id) != camera_id
                or ground.get("source_id", resolve_source_id(packet)) != resolve_source_id(packet)
                or ground.get("physical_view_id", record.get("physical_view_id"))
                != record.get("physical_view_id")
            ):
                raise ValueError("current_person_ground_required")
            vision = payload.get("vision") or {}
            if reason := pose_frame_error(packet, timestamp):
                raise ValueError(reason)
            poses = [
                p
                for p in vision.get("poses", [])
                if isinstance(p, dict)
                and p.get("actor_subject_id") == actor
                and ("camera_id" not in p or p["camera_id"] == camera_id)
                and ("source_stream_id" not in p or p["source_stream_id"] == source_stream)
            ]
            if len(poses) != 1:
                raise ValueError("one_current_subject_pose_required")
            pose_artifact = _check_image_axes(packet, poses[0])
            if not isinstance(self.store, ConfigStore):
                raise ValueError("composition_store_required")
            config = await self.store.get_config()
            composition = next(
                (c for c in config.compositions if c.id == record.get("composition_id")), None
            )
            if composition is None:
                raise ValueError("calibrated_composition_required")
            _check_current_calibration(composition, record, camera, packet)
            revision = composition_revision(composition)
            arm = self.config.arm
            active = _current_pointing_gesture(
                vision, packet, actor=actor, camera=camera_id, stream=source_stream, timestamp=timestamp,
            ) if arm in ("gesture", "auto") else None
            if arm == "gesture":
                if not active or not isinstance(active.get("event_id"), str) or not active["event_id"]:
                    raise ValueError("pointing_gesture_required")
                arm = active["side"]
            side, origin, direction, alignment = aligned_pointing_ray(
                camera, poses[0], ground, self.config.minimum_model_score,
                self.config.maximum_reprojection_error, arm, self.config.ray_method,
                preferred_side=active["side"] if active else None, pose_artifact=pose_artifact,
            )
            selection = select_target(
                composition,
                origin,
                direction,
                self.config.cone_half_angle_degrees,
                alignment["origin_uncertainty_meters"],
                self.config.maximum_distance_meters,
                camera,
            )
            # Reading the composition and solving the ray consume the same frame budget.
            result["frame_age_seconds"] = age + (time.monotonic() - now)
            if result["frame_age_seconds"] * 1000 > self.config.maximum_frame_age_ms:
                raise ValueError("frame_too_old")
            if self.config.arm == "gesture" and selection["selected_entity_id"]:
                target = (active["event_id"], side, composition.id, revision, camera.calibration_digest,
                          record.get("physical_view_id"), selection["selected_entity_id"])
                if not sample.sustained(target, previous):
                    selection.update(status="pending", reason="target_dwell_pending", selected_entity_id=None)
            result.update(
                selection,
                origin=origin.tolist(),
                direction=direction.tolist(),
                arm=side,
                alignment=alignment,
                composition_id=composition.id,
                map_revision=revision,
                calibration_digest=camera.calibration_digest,
                provenance="image_3d_geometric_alignment",
                uncertainty={
                    "kind": "uncalibrated_cone",
                    "half_angle_degrees": self.config.cone_half_angle_degrees,
                    "origin_radius_meters": alignment["origin_uncertainty_meters"],
                    "calibrated": False,
                },
            )
        except (ValueError, TypeError, KeyError, ArithmeticError, np.linalg.LinAlgError) as error:
            result.update(status="unavailable", reason=str(error))
        self.closed_subjects.retain_active(k[0] for k in self.timestamps)
        spatial["pointing"] = result
        return [replace(packet, payload={**payload, "spatial": spatial})]


def register_pointing_operator(registry):
    registry.register_operator(
        operator_id="camera.pointing_target",
        description="Aligns image-derived 3D pointing with conditional support hypotheses and composition entities; observation only.",
        config_model=PointingTargetConfig,
        inputs=[{"name": "in", "required": True}],
        outputs=[{"name": "out"}],
        capabilities=["camera", "mapping", "pose", "metadata", "origin_only"],
        defaults=PointingTargetConfig().model_dump(),
        produces_payload_keys=["spatial"],
        state_kind="stateful_per_camera",
        ordering="strict",
        share_strategy="never",
        owner="com.toposync.cameras",
        runtime_factory=lambda config, dependencies: PointingTargetRuntime(config, dependencies),
    )
