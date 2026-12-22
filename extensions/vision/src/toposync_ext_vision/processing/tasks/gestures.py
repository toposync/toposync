"""Conservative, body-relative 2D gesture heuristics with bounded temporal state.

These rules identify image candidates, not intent, calibrated probabilities, or
3D pointing targets. Event output is an explicit opt-in and performs no action.
"""

from __future__ import annotations

import math
import time
import uuid
from collections import deque
from dataclasses import dataclass, field, replace
from typing import Any, Literal, NamedTuple

from pydantic import BaseModel, ConfigDict, Field

from toposync.runtime.pipelines.subject_lifecycle import ClosedSubjectLedger, capture_accepts_close
from toposync.runtime.pipelines.execution import TransformOperatorRuntime
from toposync.runtime.pipelines.packet_contract import resolve_frame_freshness
from toposync.runtime.pipelines.runtime import Lifecycle, Packet
from toposync.runtime.pipelines.inspection import copy_inspection_frame, inspection_execution
from ..inspection import gesture_visuals
from ..wrist_motion import Motion, WristPatch, native_image, wrist_patches

_WAVE_EXCURSION = 0.2
_SIDE_GESTURES = ("hand_raised", "wave", "pointing_candidate")
_GESTURE_NAMES = {"both_hands_raised"} | {
    f"{name}:{side}" for name in _SIDE_GESTURES for side in ("left", "right")
}


class VisionGestureRecognizeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    enabled: bool = True
    output_mode: Literal["annotate", "events"] = "annotate"
    minimum_duration_seconds: float = Field(default=0.4, ge=0.05, le=10)
    release_seconds: float = Field(default=0.3, ge=0, le=10)
    cooldown_seconds: float = Field(default=1, ge=0, le=60)
    maximum_gap_seconds: float = Field(default=1, ge=0.1, le=30)
    maximum_frame_age_seconds: float = Field(default=2, ge=0.1, le=30)
    minimum_landmark_score: float = Field(default=0.6, ge=0, le=1)
    maximum_subjects: int = Field(default=256, ge=1, le=4096)
    wave_window_seconds: float = Field(default=2, ge=0.3, le=10)
    wave_minimum_reversals: int = Field(default=2, ge=2, le=6)


def _number(value: Any) -> float | None:
    if isinstance(value, (bool, str, bytes)):
        return None
    try:
        value = float(value)
        return value if math.isfinite(value) else None
    except (ValueError, TypeError, OverflowError):
        return None


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _subtract(left, right):
    return left[0] - right[0], left[1] - right[1]


def _dot(left, right):
    return left[0] * right[0] + left[1] * right[1]


def _length(vector):
    return math.hypot(*vector)


def _episode_clock(media, timestamp):
    """Only the producer can identify what its media timestamp measures."""
    if _number(media.get("ts")) != timestamp or timestamp is None or timestamp < 0:
        return None
    reference = _mapping(media.get("time_reference"))
    if reference.get("kind") == "host_observation" and 0 < timestamp < 253402300800:
        return {"kind": "host_observation"}
    recording = reference.get("recording_id")
    if reference.get("kind") == "video_position" and isinstance(recording, str) and recording.strip() and len(recording) <= 128 and timestamp <= 9_007_199_254_740:
        return {"kind": "video_position", "recording_id": recording}
    return None


class _WristSample(NamedTuple):
    timestamp: float
    lateral: float
    wrist: tuple[float, float]
    shoulder: tuple[float, float]
    across: tuple[float, float]
    scale: float
    motion: Motion | None

    def supports_stroke_from(self, anchor, direction):
        old, new = anchor.motion, self.motion
        if old is None or new is None or old.start is not new.start:
            return True
        endpoint = (anchor.wrist[0] + new.dx - old.dx, anchor.wrist[1] + new.dy - old.dy)
        lateral = _dot(_subtract(endpoint, self.shoulder), self.across) / self.scale
        return (lateral - anchor.lateral) * direction >= _WAVE_EXCURSION


@dataclass
class _Gesture:
    candidate_since: float | None = None
    started_at: float | None = None
    losing_since: float | None = None
    cooldown_until: float = -math.inf
    event_id: str = ""
    loss_has_unknown: bool = False


@dataclass
class _PalmMotion:
    """Only the reversal count uses the sliding window. Duration spans the current motion."""

    angles: deque[tuple[float, float]] = field(default_factory=lambda: deque(maxlen=128))
    since: float | None = None

    def reset(self) -> None:
        self.angles.clear()
        self.since = None

    def observe(self, timestamp: float, angle: float, cooldown_until: float,
                config: VisionGestureRecognizeConfig) -> float | None:
        if timestamp < cooldown_until:
            self.reset()
            return None
        history = self.angles
        if self.since is not None and self.since < cooldown_until:
            self.reset()
        # Downsample at high rates without losing the most recent observation.
        if len(history) >= 2 and history[-1][0] - history[-2][0] < config.wave_window_seconds / (history.maxlen - 2):
            history.pop()
        history.append((timestamp, angle))
        cutoff = max(timestamp - config.wave_window_seconds, cooldown_until)
        while history[0][0] < cutoff:
            history.popleft()

        anchor = history[0][1]
        direction = reversals = 0
        first_motion = last_motion = None
        for observed_at, current in history:
            delta = (current - anchor + 180) % 360 - 180
            if abs(delta) < 12:
                continue
            sign = 1 if delta > 0 else -1
            reversals += int(direction not in (0, sign))
            direction, anchor = sign, current
            if first_motion is None:
                first_motion = observed_at
            last_motion = observed_at

        paused = last_motion is not None and timestamp - last_motion > .5
        if paused or reversals < config.wave_minimum_reversals or last_motion is None:
            if paused or self.since is not None:
                self.reset()
                history.append((timestamp, angle))
            return None
        if self.since is None:
            self.since = first_motion
        if last_motion - self.since >= config.minimum_duration_seconds - 1e-9:
            return self.since
        return None


class _CaptureSample(NamedTuple):
    instance: str
    generation: int
    sequence: int
    published_at: float

    def transition_from(self, previous):
        if self.instance != previous.instance:
            # A delayed packet from the previous decoder cannot start a new episode.
            if self.published_at <= previous.published_at:
                return "out_of_order_frame"
            return "capture_restarted"
        if (self.generation, self.sequence) <= (previous.generation, previous.sequence):
            return "out_of_order_frame"
        return "capture_restarted" if self.generation != previous.generation else ""

    def accepts_close(self, evidence):
        return capture_accepts_close(evidence, self.instance, self.generation)


@dataclass
class _Actor:
    key: tuple[str, str, str]
    fingerprint: tuple[Any, ...]
    last_timestamp: float
    last_seen: float
    last_frame_id: str
    capture: _CaptureSample
    packet: Packet
    time_reference: dict[str, str] | None = None
    gestures: dict[str, _Gesture] = field(default_factory=dict)
    episodes: dict[str, dict] = field(default_factory=dict)
    interrupted_gestures: set[str] = field(default_factory=set)
    previous_shoulder_span: float = 0.0
    wrist_patches: dict[str, WristPatch] = field(default_factory=dict)
    palm_angles: dict[str, _PalmMotion] = field(default_factory=dict)
    wrists: dict[str, deque] = field(
        default_factory=lambda: {side: deque(maxlen=128) for side in ("left", "right")}
    )


class VisionGestureRecognizeRuntime(TransformOperatorRuntime):
    def __init__(self, config: dict[str, Any], *, operator_id="vision.gesture_recognize"):
        self._config = VisionGestureRecognizeConfig.model_validate(config)
        self._operator_id = operator_id
        # Each operator instance owns its state; no globals or shared tracker state.
        self._actors: dict[tuple[str, str, str], _Actor] = {}
        # Retired summaries survive gaps without preserving landmarks or active gestures.
        self._summaries: dict[tuple[str, str, str], _Actor] = {}
        # Bounded tombstones prevent late UPDATEs from reopening a closed actor.
        self._closed = ClosedSubjectLedger(source_index=1)

    async def shutdown(self) -> None:
        self._actors.clear()
        self._summaries.clear()
        self._closed.clear()

    def _remember_closed(self, key: tuple[str, str, str], subject=None) -> None:
        self._closed.close(key, subject)

    async def run(self, context) -> None:
        # Same bounded read/tick mechanism as the other finite-event operators.
        try:
            while not context.is_cancelled():
                packet = await context.read(port="in", timeout_s=0.2)
                started = time.monotonic_ns()
                try:
                    with inspection_execution(context, packet):
                        outputs = (
                            self._flush_due(time.monotonic())
                            if packet is None
                            else await self.process_packet(packet, context)
                        )
                    if packet is not None:
                        context.metrics.record_completion()
                    for output in outputs:
                        await context.emit(output, port="out")
                except Exception as exc:
                    context.metrics.record_error(exc)
                    context.logger.exception("Node '%s' failed to process packet", context.node_id)
                finally:
                    context.metrics.record_latency((time.monotonic_ns() - started) / 1_000_000)
        finally:
            # Best effort while the runtime output remains available. shutdown()
            # also frees memory when a cancelled graph no longer accepts output.
            try:
                for actor in list(self._actors.values()):
                    for output in self._retire(actor, "operator_stopped"):
                        await context.emit(output, port="out")
            finally:
                self._actors.clear()
                self._summaries.clear()
                self._closed.clear()

    def _identity(self, packet):
        payload = packet.payload
        subject = _mapping(payload.get("subject"))
        source = _mapping(payload.get("source"))
        camera = str(
            payload.get("camera_id")
            or packet.metadata.get("camera_id")
            or source.get("device_id")
            or ""
        )
        stream = str(
            payload.get("source_stream_id")
            or packet.metadata.get("source_stream_id")
            or packet.stream_id
        )
        actor = (
            str(subject.get("id") or "")
            if subject.get("type") not in ("gesture_event", "group_event")
            else ""
        )
        return camera, stream, actor

    def _fingerprint(self, packet):
        source = _mapping(packet.payload.get("source"))
        spatial = _mapping(packet.payload.get("spatial"))
        camera = _mapping(spatial.get("camera"))
        geometry = _mapping(camera.get("geometry"))
        ground = _mapping(spatial.get("person_ground"))
        return (
            str(source.get("view_id") or packet.payload.get("view_id") or ""),
            str(camera.get("physical_view_id") or ""),
            str(camera.get("composition_id") or ""),
            str(geometry.get("calibration_digest") or ground.get("calibration_digest") or ""),
            str(camera.get("status") or ""),
        )

    def _snapshot(self, packet):
        # No image, crops, poses, or unbounded user payload retained in history.
        keys = ("camera_id", "source_stream_id", "subject", "source", "frame_ts", "correlation_id")
        payload = {key: packet.payload[key] for key in keys if key in packet.payload}
        payload["subject"] = {
            key: value
            for key, value in _mapping(payload.get("subject")).items()
            if key in ("id", "type", "category", "lifecycle", "lifecycle_epoch", "lifecycle_sequence")
        }
        if isinstance(payload.get("source"), dict):
            payload["source"] = dict(payload["source"])
        metadata = {
            key: packet.metadata[key]
            for key in ("source_stream_id", "camera_id")
            if key in packet.metadata
        }
        return replace(packet, payload=payload, artifacts={}, metadata=metadata)

    def _annotation(
        self, packet, actor, *, status, reason, timestamp=None, candidates=(), observed=False,
        side_evidence=None,
    ):
        key = actor.key if actor else self._identity(packet)
        active = []
        if actor:
            for name, gesture in actor.gestures.items():
                if gesture.event_id:
                    label, _, side = name.partition(":")
                    active.append(
                        {
                            "name": label,
                            "side": side or "both",
                            "event_id": gesture.event_id,
                            "started_at": gesture.started_at,
                            "duration_seconds": max(
                                0, (timestamp or actor.last_timestamp) - gesture.started_at
                            ),
                            "evidence": "heuristic_2d",
                            "evidence_current": observed and name in candidates,
                        }
                    )
        result = {
            "schema_version": 1,
            "status": status,
            "reason": reason,
            "actor_subject_id": key[2] or None,
            "camera_id": key[0],
            "source_stream_id": key[1],
            "frame_ts": timestamp,
            "frame_packet_id": _mapping(packet.payload.get("vision")).get("pose_frame_packet_id") or packet.packet_id,
            "coordinate_basis": "body_relative_2d",
            "side_evidence": side_evidence or {
                side: {"status": "unknown", "reason": reason} for side in ("left", "right")
            },
            "active": active,
            "candidates": [
                {
                    "name": name.partition(":")[0],
                    "side": name.partition(":")[2] or "both",
                    "evidence": "heuristic_2d",
                }
                for name in sorted(candidates)
            ],
        }
        if actor and actor.episodes:
            # One latest confirmed episode per class and side; never retain images or landmarks.
            result["episode_history"] = {
                "actor_subject_id": key[2], "camera_id": key[0], "source_stream_id": key[1],
                "episodes": [dict(value) for value in actor.episodes.values()],
            }
        freshness = resolve_frame_freshness(packet)
        result["frame_freshness"] = {
            "age_seconds": freshness.age_seconds,
            "reason": freshness.reason,
            "basis": freshness.basis,
        }
        payload = dict(packet.payload)
        payload["vision"] = {**_mapping(payload.get("vision")), "gestures": result}
        return replace(packet, payload=payload)

    def _event(self, actor, name, gesture, lifecycle, reason, timestamp):
        label, _, side = name.partition(":")
        subject = {
            "type": "gesture_event",
            "id": gesture.event_id,
            "lifecycle": lifecycle.value,
            "category": label,
            "actor_subject_id": actor.key[2],
        }
        details = {
            "event_id": gesture.event_id,
            "name": label,
            "side": side or "both",
            "actor_subject_id": actor.key[2],
            "started_at": gesture.started_at,
            "ended_at": timestamp if lifecycle == Lifecycle.CLOSE else None,
            "duration_seconds": max(0, timestamp - gesture.started_at),
            "reason": reason,
            "coordinate_basis": "body_relative_2d",
            "evidence": "heuristic_2d",
        }
        payload = {
            **actor.packet.payload,
            "subject": subject,
            "event_id": gesture.event_id,
            "actor_subject_id": actor.key[2],
            "camera_id": actor.key[0],
            "source_stream_id": actor.key[1],
            "correlation_id": gesture.event_id,
            "gesture_event": details,
            "vision": {"task": "gesture_recognize", "gesture_event": details},
        }
        metadata = {
            "operator_id": self._operator_id,
            "event_id": gesture.event_id,
            "subject_id": gesture.event_id,
            "subject_type": "gesture_event",
            "subject_lifecycle": lifecycle.value,
            "actor_subject_id": actor.key[2],
            "source_stream_id": actor.key[1],
            "camera_id": actor.key[0],
            "correlation_id": gesture.event_id,
        }
        return Packet.create(
            stream_id=gesture.event_id,
            lifecycle=lifecycle,
            payload=payload,
            metadata=metadata,
            parent_packet_id=actor.packet.packet_id,
        )

    def _retire(self, actor, reason, timestamp=None, *, annotation_lifecycle=Lifecycle.UPDATE):
        outputs = []
        timestamp = actor.last_timestamp if timestamp is None else timestamp
        for name, gesture in actor.gestures.items():
            if gesture.event_id and name in actor.episodes:
                actor.episodes[name]["ended_at"] = timestamp
            if gesture.event_id and self._config.output_mode == "events":
                outputs.append(
                    self._event(actor, name, gesture, Lifecycle.CLOSE, reason, timestamp)
                )
        actor.palm_angles.clear()
        actor.wrist_patches.clear()
        actor.gestures.clear()
        actor.interrupted_gestures.clear()
        for history in actor.wrists.values():
            history.clear()
        self._actors.pop(actor.key, None)
        self._summaries.pop(actor.key, None)
        if actor.episodes and reason not in {
            "disabled", "source_closed", "capture_restarted", "operator_stopped",
            "closed_subject_capacity_reached", "capacity_limit",
        }:
            if len(self._summaries) >= self._config.maximum_subjects:
                self._summaries.pop(next(iter(self._summaries)))
            self._summaries[actor.key] = actor
        self._closed.forget_active(actor.key)
        if self._config.output_mode == "annotate" and annotation_lifecycle is not None:
            payload = dict(actor.packet.payload)
            payload["subject"] = {**_mapping(payload.get("subject")), "lifecycle": annotation_lifecycle.value}
            outputs.append(
                self._annotation(
                    replace(actor.packet, lifecycle=annotation_lifecycle, payload=payload),
                    actor,
                    status="unknown",
                    reason=reason,
                    timestamp=timestamp,
                )
            )
        return outputs

    def _flush_due(self, now):
        outputs = []
        for actor in list(self._actors.values()):
            if not self._config.enabled:
                outputs.extend(self._retire(actor, "disabled"))
            elif now - actor.last_seen >= self._config.maximum_gap_seconds:
                outputs.extend(self._retire(actor, "stale_timeout"))
        return outputs

    def _actor_pose(self, packet, key):
        vision = _mapping(packet.payload.get("vision"))
        poses = vision.get("poses")
        if not isinstance(poses, list):
            return None, "pose_missing"
        matches = [
            pose
            for pose in poses
            if isinstance(pose, dict)
            and pose.get("actor_subject_id") == key[2]
            and pose.get("camera_id") in (None, "", key[0])
            and pose.get("source_stream_id") in (None, "", key[1])
        ]
        if len(matches) != 1:
            return None, "pose_identity_unavailable"
        return matches[0], ""

    def _points(self, packet, key):
        pose, reason = self._actor_pose(packet, key)
        if pose is None:
            return None, reason
        vision = packet.payload["vision"]
        if (
            pose.get("landmark_reference") != "stream_image"
            or pose.get("landmark_units") != "image_fraction"
            or not pose.get("skeleton_id")
        ):
            return None, "pose_reference_unsupported"
        if _number(vision.get("pose_media_ts")) is None or not vision.get("pose_frame_packet_id"):
            return None, "pose_frame_identity_missing"
        size = vision.get("pose_source_size")
        if not isinstance(size, (list, tuple)) or len(size) != 2:
            return None, "source_image_size_missing"
        width, height = (_number(value) for value in size)
        if width is None or height is None or min(width, height) < 2:
            return None, "source_image_size_invalid"
        rows = pose.get("landmarks")
        if not isinstance(rows, list) or len(rows) > 256:
            return None, "landmarks_invalid"
        # Halpe26's explicitly declared SimCC response is not a probability.
        # Preserve its finite raw domain and the configured minimum; legacy
        # models without this exact contract retain the unit-interval guard.
        raw_simcc_score = (
            pose.get("skeleton_id") == "halpe26"
            and _mapping(pose.get("metadata")).get("landmark_score_semantics")
            == "simcc_min_axis_maximum"
        )
        points = {}
        names = set()
        for point in rows:
            if not isinstance(point, dict):
                continue
            name = point.get("name")
            if isinstance(name, str):
                if name in names:
                    return None, "landmarks_ambiguous"
                names.add(name)
            score = _number(point.get("model_score"))
            position = point.get("position")
            if (
                not isinstance(name, str)
                or name in points
                or point.get("invalid_reason")
                or point.get("provenance") != "image_estimate"
                or point.get("visibility") in ("occluded", "outside_image")
                or score is None
                or score < self._config.minimum_landmark_score
                or (score > 1 and not raw_simcc_score)
                or not isinstance(position, (list, tuple))
                or len(position) != 2
            ):
                continue
            x, y = (_number(value) for value in position)
            if x is not None and y is not None and 0 <= x <= 1 and 0 <= y <= 1:
                points[name] = x * (width - 1), y * (height - 1)
        required = {
            f"{side}_{joint}"
            for side in ("left", "right")
            for joint in ("shoulder", "hip")
        }
        return (points, "") if required <= points.keys() else (None, "landmarks_insufficient")

    def _can_retain_episode(self, actor, name, timestamp):
        gesture = actor.gestures.get(name)
        return bool(
            gesture and gesture.event_id and (
                gesture.losing_since is None
                or timestamp - gesture.losing_since < self._config.release_seconds - 1e-9
            )
        )

    def _candidates(self, points, actor, timestamp):
        shoulders = tuple(
            (points["left_shoulder"][i] + points["right_shoulder"][i]) / 2 for i in range(2)
        )
        hips = tuple((points["left_hip"][i] + points["right_hip"][i]) / 2 for i in range(2))
        torso = _subtract(shoulders, hips)
        scale = _length(torso)
        if scale < 4:
            return None
        up = torso[0] / scale, torso[1] / scale
        across = -up[1], up[0]
        # A side swap or a turn through profile breaks the correspondence
        # between the current wrist and the earlier lateral strokes.
        shoulder_span = _dot(_subtract(points["left_shoulder"], points["right_shoulder"]), across)
        if shoulder_span * actor.previous_shoulder_span <= 0:
            actor.palm_angles.clear()
            for history in actor.wrists.values():
                history.clear()
        actor.previous_shoulder_span = shoulder_span
        head = points.get(
            "nose", (shoulders[0] + up[0] * scale * 0.5, shoulders[1] + up[1] * scale * 0.5)
        )
        raised = {}
        entering = set()
        maintained = set()
        retaining_both = self._can_retain_episode(actor, "both_hands_raised", timestamp)
        candidates = set()
        unknown = set()
        side_evidence = {}
        for side in ("left", "right"):
            required = [f"{side}_{joint}" for joint in ("shoulder", "elbow", "wrist")]
            if any(name not in points for name in required):
                raised[side] = None
                unknown.update(f"{name}:{side}" for name in _SIDE_GESTURES)
                side_evidence[side] = {"status": "unknown", "reason": "landmarks_insufficient"}
                actor.wrists[side].clear()
                continue
            shoulder, elbow, wrist = (
                points[name] for name in required
            )
            upper, forearm = _subtract(elbow, shoulder), _subtract(wrist, elbow)
            reach = _subtract(wrist, shoulder)
            upper_length, forearm_length = _length(upper), _length(forearm)
            # A long segment cannot resolve the direction of a subpixel neighbour.
            if min(upper_length, forearm_length) < 1:
                raised[side] = None
                unknown.update(f"{name}:{side}" for name in _SIDE_GESTURES)
                side_evidence[side] = {"status": "unknown", "reason": "body_geometry_insufficient"}
                actor.wrists[side].clear()
                continue
            side_evidence[side] = {"status": "available", "reason": "evaluated"}
            straight = _dot(upper, forearm) / (upper_length * forearm_length)
            height = _dot(reach, up) / scale
            single = f"hand_raised:{side}"
            retaining_single = self._can_retain_episode(actor, single, timestamp)
            retained = single not in actor.interrupted_gestures and (retaining_both or retaining_single)
            above_head = height > 0.4 and _dot(_subtract(wrist, head), up) > 0
            raised[side] = (
                (above_head or (retained and height > 0.25))
                and _dot(forearm, up) / scale > 0.15
                and _length(_subtract(wrist, head)) / scale > 0.3
                and _length(reach) / scale > 0.65
            )
            if raised[side]:
                if above_head:
                    entering.add(single)
                if retaining_single:
                    maintained.add(single)
                # After occlusion the entry threshold must be met again, even
                # while an earlier bilateral episode remains in release grace.
                actor.interrupted_gestures.discard(f"hand_raised:{side}")
            history = actor.wrists[side]
            # A wave can stay near shoulder/face height with a bent elbow;
            # it does not require the separate overhead hand-raise posture.
            bent_forearm_up = _dot(forearm, up) / scale > 0.15 and straight < 0.85
            wave_posture = raised[side] or (height > -0.15 and bent_forearm_up)
            if wave_posture and (
                not history or timestamp - history[-1][0] >= self._config.wave_window_seconds / 126
            ):
                # Keep a time window, not merely the last N frames. The bounded
                # buffer must not shrink to milliseconds on a high-rate input.
                patch = actor.wrist_patches.get(side)
                history.append(_WristSample(timestamp, _dot(reach, across) / scale, wrist, shoulder,
                                           across, scale, patch.motion if patch else None))
            # A measured, bent forearm can dip briefly during a lateral swing.
            # Retain earlier reversals during release, without counting the dip.
            elif not wave_posture and (
                not bent_forearm_up
                or not history
                or timestamp - history[-1][0] >= min(self._config.release_seconds, 0.5)
            ):
                history.clear()
            cutoff = timestamp - self._config.wave_window_seconds
            wave = actor.gestures.get(f"wave:{side}")
            if wave is not None:
                cutoff = max(cutoff, wave.cooldown_until)
            while history and history[0].timestamp < cutoff:
                history.popleft()
            if len(history) >= 3:
                anchor = history[0]
                direction = 0
                reversals = 0
                last_motion = history[0][0]
                for sample in list(history)[1:]:
                    delta = sample.lateral - anchor.lateral
                    if abs(delta) < _WAVE_EXCURSION:
                        continue
                    new_direction = 1 if delta > 0 else -1
                    if not sample.supports_stroke_from(anchor, new_direction):
                        continue
                    reversals += int(direction != 0 and new_direction != direction)
                    direction, anchor, last_motion = new_direction, sample, sample.timestamp
                if (
                    reversals >= self._config.wave_minimum_reversals
                    and timestamp - last_motion <= 0.5
                ):
                    candidates.add(f"wave:{side}")
            pointing = (
                f"pointing_candidate:{side}" not in actor.interrupted_gestures
                and self._can_retain_episode(actor, f"pointing_candidate:{side}", timestamp)
            )
            if (
                straight > (0.85 if pointing else 0.92)
                and abs(_dot(reach, across)) / scale > 0.8
                and abs(height) < 0.5
            ):
                candidates.add(f"pointing_candidate:{side}")
        # During release grace both sides can still have an episode. Only the
        # latest can be maintained without a fresh entry above the head.
        if len(maintained) > 1:
            maintained = {max(maintained, key=lambda key: actor.gestures[key].started_at)}
        if len(entering) == 2 or (retaining_both and all(raised.values())):
            candidates.add("both_hands_raised")
            if not retaining_both:
                candidates.update(maintained)
        else:
            candidates.update(entering or maintained)
            # An observed lowered hand rules out both raised; an unavailable
            # hand does not. Unilateral positives say nothing about the other arm.
            if None in raised.values() and False not in raised.values():
                unknown.add("both_hands_raised")
        return candidates, unknown, side_evidence

    def _palm_waves(self, pose, actor, timestamp, unknown, side_evidence=None):
        confirmed = {}
        hands = pose.get("hands", [])
        if not hands and not actor.palm_angles:
            return confirmed
        if not isinstance(hands, list) or len(hands) > 2:
            actor.palm_angles.clear()
            return confirmed
        for side in ("left", "right"):
            name = f"wave:{side}"
            motion = actor.palm_angles.setdefault(side, _PalmMotion())
            sampling_gap = bool(motion.angles and timestamp - motion.angles[-1][0] > .2 + 1e-9)
            if sampling_gap:
                motion.reset()
            angles = [_number(h.get("open_palm_angle_degrees")) for h in hands
                      if isinstance(h, dict) and h.get("landmark_reference") == "stream_image"
                      and h.get("skeleton_id") == "mediapipe_hand_21"
                      and _mapping(h.get("association")).get("status") == "matched"
                      and h["association"].get("side") == side]
            if name in unknown or len(angles) != 1 or angles[0] is None or abs(angles[0]) > 180:
                continue
            if sampling_gap and side_evidence is not None:
                side_evidence[side]["palm_sampling_gap"] = True
            gesture = actor.gestures.get(name)
            onset = motion.observe(timestamp, angles[0], gesture.cooldown_until if gesture else -math.inf, self._config)
            if onset is not None:
                confirmed[name] = onset
        return confirmed

    def _advance(self, actor, candidates, timestamp, unknown, palm_onsets):
        outputs = []
        actor.interrupted_gestures.update(unknown)
        actor.interrupted_gestures.difference_update(candidates)
        # Resolve the bilateral dwell before deciding whether it replaces a raised hand.
        names = set(actor.gestures) | candidates
        for name in sorted(names, key=lambda key: (key != "both_hands_raised", key)):
            gesture = actor.gestures.setdefault(name, _Gesture())
            replaced = (
                name.startswith("hand_raised:") and "both_hands_raised" in candidates
                and bool(actor.gestures["both_hands_raised"].event_id)
            )
            if replaced:
                candidates.discard(name)
            if name not in candidates:
                gesture.candidate_since = None
                gesture.loss_has_unknown = gesture.loss_has_unknown or name in unknown
                if gesture.event_id and gesture.losing_since is None:
                    gesture.losing_since = timestamp
            # A returning positive cannot erase an already elapsed release
            # deadline. Expire the old episode before applying the new sample.
            if (
                gesture.event_id
                and gesture.losing_since is not None
                and (replaced or timestamp - gesture.losing_since >= self._config.release_seconds - 1e-9)
            ):
                if self._config.output_mode == "events":
                    reason = "evidence_unavailable" if gesture.loss_has_unknown else "evidence_lost"
                    closed = self._event(
                        actor, name, gesture, Lifecycle.CLOSE,
                        "superseded_by_both_hands" if replaced else reason, timestamp,
                    )
                    if replaced:
                        outputs.insert(0, closed)
                    else:
                        outputs.append(closed)
                if name in actor.episodes:
                    actor.episodes[name]["ended_at"] = timestamp
                gesture.event_id = ""
                gesture.started_at = None
                gesture.losing_since = None
                gesture.candidate_since = None
                gesture.cooldown_until = timestamp + self._config.cooldown_seconds
            if name in candidates:
                gesture.losing_since = None
                gesture.loss_has_unknown = False
                if gesture.event_id or timestamp < gesture.cooldown_until:
                    continue
                if gesture.candidate_since is None:
                    gesture.candidate_since = timestamp
                onset = palm_onsets.get(name)
                palm_confirmed = onset is not None and onset >= gesture.cooldown_until
                if (
                    palm_confirmed or timestamp - gesture.candidate_since
                    >= self._config.minimum_duration_seconds - 1e-9
                ):
                    gesture.started_at = min(gesture.candidate_since, onset) if palm_confirmed else gesture.candidate_since
                    gesture.event_id = f"gesture:{uuid.uuid4().hex}"
                    if self._config.output_mode == "annotate":
                        label, _, side = name.partition(":")
                        order = max((item["confirmation_order"] for item in actor.episodes.values()), default=0) + 1
                        actor.episodes[name] = {
                            "name": label, "side": side or "both", "event_id": gesture.event_id,
                            "started_at": gesture.started_at, "ended_at": None, "confirmation_order": order,
                        }
                        if actor.time_reference:
                            actor.episodes[name]["time_reference"] = actor.time_reference
                    if self._config.output_mode == "events":
                        outputs.append(
                            self._event(
                                actor, name, gesture, Lifecycle.OPEN, "confirmed", timestamp
                            )
                        )
        return outputs

    async def process_packet(self, packet: Packet, context) -> list[Packet]:
        now = time.monotonic()
        outputs = self._flush_due(now)

        async def annotate(actor, *, points=None, **values):
            active = getattr(context, "inspection_active", lambda: False)()
            if self._config.output_mode != "annotate" and not active:
                return
            annotated = self._annotation(packet, actor, **values)
            if self._config.output_mode == "annotate":
                outputs.append(annotated)
            if active:
                try:
                    artifact = packet.artifacts.get("main")
                    frame = await copy_inspection_frame(context, getattr(artifact, "data", None))
                    context.inspect("analyzed", packet, frame=frame,
                        geometry=artifact.metadata.get("image_geometry") if artifact else None,
                        visuals=gesture_visuals(packet, annotated.payload["vision"]["gestures"], points))
                except Exception:
                    pass  # Inspection must not change gesture lifecycle or outputs.

        key = self._identity(packet)
        actor = self._actors.get(key)
        subject = _mapping(packet.payload.get("subject"))
        evidence = _mapping(packet.payload.get("capture_evidence"))
        subject_closed = self._closed.observe(key, subject, retain=False)
        if self._config.enabled and key[2] and subject_closed and (
            packet.lifecycle == Lifecycle.CLOSE or subject.get("lifecycle") == "close"
        ):
            if actor is None or actor.capture.accepts_close(evidence):
                await annotate(None, status="unknown", reason="source_closed")
            return outputs
        if (
            not self._config.enabled
            or packet.lifecycle == Lifecycle.CLOSE
            or subject.get("lifecycle") == "close"
        ):
            reason = "disabled" if not self._config.enabled else "source_closed"
            known = {**self._summaries, **self._actors}
            actor = known.get(key)
            targets = (
                list(known.values())
                if not self._config.enabled
                else [
                    value
                    for value in known.values()
                    if value.key == key or (not key[2] and value.key[:2] == key[:2])
                ]
            )
            closing = (
                [target for target in targets if target.capture.accepts_close(evidence)]
                if reason == "source_closed" else targets
            )
            partial_close = len(closing) != len(targets)
            # A source-wide CLOSE could terminate actors already on the next capture.
            lifecycle = Lifecycle.CLOSE if partial_close else Lifecycle.UPDATE
            for target in closing:
                outputs.extend(self._retire(
                    target, reason, annotation_lifecycle=lifecycle if target.key != key else None
                ))
                if reason == "source_closed":
                    self._remember_closed(target.key, _mapping(target.packet.payload.get("subject")))
            if (
                reason == "source_closed" and key[2] and not subject_closed
                and not any(target.key == key for target in targets)
            ):
                self._remember_closed(key, subject)
            if self._closed.capacity_reached:
                for remaining in list(self._actors.values()):
                    outputs.extend(self._retire(remaining, "closed_subject_capacity_reached"))
            if not partial_close:
                await annotate(actor, status="unknown", reason=reason)
            return outputs
        if not key[1] or not key[2]:
            await annotate(None, status="unknown", reason="actor_identity_missing")
            return outputs
        if self._closed.capacity_reached or subject_closed:
            await annotate(None, status="unknown", reason="closed_subject_capacity_reached"
                if self._closed.capacity_reached else "actor_closed")
            return outputs
        vision = _mapping(packet.payload.get("vision"))
        timestamp = _number(_mapping(packet.payload.get("media")).get("ts"))
        if timestamp is None:
            timestamp = _number(packet.payload.get("frame_ts"))
        if timestamp is None:
            timestamp = _number(vision.get("pose_media_ts"))
        clock = _episode_clock(_mapping(packet.payload.get("media")), timestamp)
        fingerprint = self._fingerprint(packet)
        frame_id = str(vision.get("pose_frame_packet_id") or packet.packet_id)
        reason = ""
        pose_timestamp = _number(vision.get("pose_media_ts"))
        freshness = resolve_frame_freshness(packet)
        summary = self._summaries.get(key)
        if summary is not None:
            old_subject = _mapping(summary.packet.payload.get("subject"))
            if (packet.payload.get("correlation_id") != summary.packet.payload.get("correlation_id")
                or any(subject.get(field) != old_subject.get(field)
                       for field in ("lifecycle_epoch", "lifecycle_sequence"))):
                self._summaries.pop(key)
                summary = None
        previous = actor or summary
        capture = None
        transition = ""
        if freshness.age_seconds is not None:
            # resolve_frame_freshness validated these fields, even when the image is too old.
            capture = _CaptureSample(
                evidence["capture_instance"], evidence["generation"], evidence["sequence"],
                float(evidence["published_at"]),
            )
            if previous:
                transition = capture.transition_from(previous.capture)
                if transition == "out_of_order_frame":
                    await annotate(None, status="unknown", reason=transition, timestamp=timestamp)
                    return outputs
        if timestamp is None:
            reason = "frame_timestamp_missing"
        elif freshness.age_seconds is None:
            reason = freshness.reason
        elif (
            packet.age_ms() / 1000 > self._config.maximum_frame_age_seconds
            or freshness.age_seconds > self._config.maximum_frame_age_seconds
        ):
            reason = "stale_frame"
        elif vision.get("pose_frame_packet_id") and frame_id not in (packet.packet_id, packet.parent_packet_id):
            reason = "pose_frame_identity_mismatch"
        elif pose_timestamp is not None and abs(pose_timestamp - timestamp) > 0.001:
            reason = "pose_timestamp_mismatch"
        elif transition == "capture_restarted":
            # Close on the old media clock; the first new frame can start its own dwell.
            outputs.extend(self._retire(previous, transition, annotation_lifecycle=None))
            actor = None
        elif actor and clock != actor.time_reference:
            outputs.extend(self._retire(actor, "time_reference_changed", annotation_lifecycle=None))
            actor = None
        elif actor and (timestamp <= actor.last_timestamp or frame_id == actor.last_frame_id):
            reason = "out_of_order_frame"
        elif actor and (
            fingerprint[:2] != actor.fingerprint[:2]
            or (actor.fingerprint[3] and fingerprint[2:] != actor.fingerprint[2:])
        ):
            reason = "view_or_calibration_changed"
        elif actor and timestamp - actor.last_timestamp > self._config.maximum_gap_seconds:
            reason = "frame_gap"
        if reason:
            if actor:
                outputs.extend(self._retire(actor, reason, annotation_lifecycle=None))
                # Keep a bounded watermark for rejection, without joint/event history.
                if reason == "out_of_order_frame":
                    self._summaries.pop(key, None)
                    self._actors[key] = actor
            await annotate(actor, status="unknown", reason=reason, timestamp=timestamp)
            return outputs
        if actor is None and len(self._actors) >= self._config.maximum_subjects:
            oldest = min(self._actors.values(), key=lambda value: value.last_seen)
            outputs.extend(self._retire(oldest, "capacity_limit"))
        if self._closed.observe(key, subject):
            await annotate(None, status="unknown", reason="closed_subject_capacity_reached")
            return outputs
        if actor is None:
            actor = _Actor(key, fingerprint, timestamp, now, frame_id, capture, self._snapshot(packet))
            summary = self._summaries.pop(key, None)
            if summary and summary.capture[:2] == capture[:2]:
                actor.episodes = summary.episodes
            self._actors[key] = actor
        actor.last_timestamp, actor.last_seen, actor.last_frame_id = timestamp, now, frame_id
        actor.time_reference = clock
        actor.capture = capture
        actor.fingerprint = fingerprint
        actor.packet = self._snapshot(packet)
        points, reason = self._points(packet, key)
        source = native_image(packet) if points and pose_timestamp == timestamp else None
        actor.wrist_patches = (
            await context.run_blocking(wrist_patches, source, points, actor.wrist_patches,
                                       mode="thread_pool")
            if source is not None and context is not None else {}
        )
        evaluation = self._candidates(points, actor, timestamp) if points else None
        palm_waves = {}
        if evaluation is None:
            actor.palm_angles.clear()
            reason = reason or "body_geometry_insufficient"
            for history in actor.wrists.values():
                history.clear()
            candidates, unknown, side_evidence = set(), _GESTURE_NAMES, None
        else:
            candidates, unknown, side_evidence = evaluation
            pose, _ = self._actor_pose(packet, key)
            palm_waves = self._palm_waves(pose, actor, timestamp, unknown, side_evidence)
            candidates.update(palm_waves)
            if unknown:
                reason = "partial_landmarks"
        outputs.extend(self._advance(actor, candidates, timestamp, unknown, palm_waves))
        status = (
            "active" if any(value.event_id and name in candidates for name, value in actor.gestures.items())
            else "unknown" if unknown else "none"
        )
        await annotate(actor, points=points, status=status, reason=reason or "evaluated",
            timestamp=timestamp, candidates=candidates, observed=evaluation is not None, side_evidence=side_evidence)
        return outputs
