from __future__ import annotations

from toposync.runtime.pipelines.inspection import inspection_execution

import math
import os
import time
import uuid
from dataclasses import dataclass, replace
from typing import Any

from toposync.runtime.pipelines.execution import (
    PipelineRuntimeDependencies,
    TransformOperatorRuntime,
)
from toposync.runtime.pipelines.images import resolve_image_artifact_for_data
from toposync.runtime.pipelines.packet_contract import resolve_frame_freshness, resolve_media_ts
from toposync.runtime.pipelines.runtime import Lifecycle, Packet
from toposync.runtime.pipelines.telemetry import METRIC_VISION_CONFIDENCE

from ...pipelines.schemas import VisionTrackConfig
from ..contracts import DetectionObject, TrackedObject, TrackerBackend, normalize_identifier
from ..trackers import build_tracker_backend
from toposync.runtime.pipelines.inspection import copy_inspection_frame
from ..inspection import InspectionTrackSamples
from .event_assembler import TrackEventAssembler, _bbox_iou, _normalize_bbox


def _read_env_int(name: str, fallback: int, *, min_value: int, max_value: int) -> int:
    raw = str(os.getenv(name, "") or "").strip()
    if not raw:
        return int(fallback)
    try:
        value = int(raw)
    except Exception:
        return int(fallback)
    return max(int(min_value), min(int(max_value), value))


def _packet_ts_seconds(packet: Packet, *, fallback: float | None = None) -> float:
    parsed = float(resolve_media_ts(packet))
    if math.isfinite(parsed):
        return parsed
    if fallback is None:
        return time.time()
    return float(fallback)


@dataclass(slots=True)
class _LifecycleState:
    correlation_id: str
    stream_id: str
    source_stream_id: str
    opened: bool = False
    last_seen_monotonic: float = 0.0
    last_seen_packet_ts: float | None = None
    last_seen_pause_total: float = 0.0
    last_emit_monotonic: float = 0.0
    last_emit_packet_ts: float | None = None
    tracked_object: TrackedObject | None = None


class VisionTrackRuntime(TransformOperatorRuntime):
    def __init__(
        self,
        config: dict[str, Any],
        dependencies: PipelineRuntimeDependencies,
        *,
        operator_id: str = "vision.track",
    ) -> None:
        self._parsed = VisionTrackConfig.model_validate(config)
        self._dependencies = dependencies
        self._operator_id = str(operator_id or "").strip() or "vision.track"
        self._backend: TrackerBackend | None = None
        self._event_assembler = TrackEventAssembler(self._parsed, operator_id=self._operator_id)
        self._state_by_tracking_key: dict[tuple[str, str], _LifecycleState] = {}
        self._pause_started_by_source_stream: dict[str, float] = {}
        self._pause_accumulated_by_source_stream: dict[str, float] = {}
        self._last_packet_by_source_stream: dict[str, Packet] = {}
        self._capture_by_source_stream: dict[str, tuple[str, int, int, float]] = {}
        self._first_frame_by_source_stream: dict[str, float] = {}
        self._inspection_samples = InspectionTrackSamples()
        self._telemetry_top_k = _read_env_int(
            "TOPOSYNC_TELEMETRY_VISION_TOP_K", 3, min_value=1, max_value=16
        )

    def _camera_id_for_packet(self, packet: Packet) -> str:
        return (
            normalize_identifier(
                packet.payload.get("camera_id") or packet.metadata.get("camera_id"),
                fallback=packet.stream_id,
            )
            or packet.stream_id
        )

    def _world_anchor_for_packet(self, packet: Packet) -> dict[str, float] | None:
        if self._parsed.use_world_anchor == "never":
            return None
        vision = packet.payload.get("vision")
        detections = vision.get("detections") if isinstance(vision, dict) else None
        # A frame's representative position cannot locate its other detections.
        if isinstance(detections, list) and len(detections) != 1:
            return None
        world = packet.payload.get("world_anchor")
        if not isinstance(world, dict):
            world = packet.payload.get("world")
        if not isinstance(world, dict):
            return None
        out: dict[str, float] = {}
        for key in ("x", "y", "z", "confidence"):
            raw = world.get(key)
            if raw is None:
                continue
            try:
                value = float(raw)
            except Exception:
                continue
            if not math.isfinite(value):
                continue
            out[key] = max(0.0, min(1.0, value)) if key == "confidence" else value
        mapping = packet.payload.get("mapping")
        if "confidence" not in out and isinstance(mapping, dict):
            try:
                confidence = float(mapping.get("confidence"))
            except Exception:
                confidence = float("nan")
            if math.isfinite(confidence):
                out["confidence"] = max(0.0, min(1.0, confidence))
        return out or None

    def _appearance_embedding_artifact_name_for_packet(self, packet: Packet) -> str | None:
        explicit = normalize_identifier(
            packet.payload.get("appearance_embedding_artifact_name")
            or packet.metadata.get("appearance_embedding_artifact_name")
        )
        if explicit:
            return explicit
        if "appearance_embedding" in packet.artifacts:
            return "appearance_embedding"
        return None

    def _normalize_track_from_packet(
        self,
        tracked: TrackedObject,
        *,
        packet: Packet,
    ) -> TrackedObject:
        camera_id = normalize_identifier(
            tracked.camera_id, fallback=self._camera_id_for_packet(packet)
        )
        world_anchor = tracked.world_anchor or self._world_anchor_for_packet(packet)
        appearance_embedding_artifact_name = (
            tracked.appearance_embedding_artifact_name
            or self._appearance_embedding_artifact_name_for_packet(packet)
        )
        if (
            camera_id == tracked.camera_id
            and world_anchor == tracked.world_anchor
            and appearance_embedding_artifact_name == tracked.appearance_embedding_artifact_name
        ):
            return tracked
        return replace(
            tracked,
            camera_id=camera_id,
            world_anchor=world_anchor,
            appearance_embedding_artifact_name=appearance_embedding_artifact_name,
        )

    def _ensure_backend(self) -> TrackerBackend:
        if self._backend is not None:
            return self._backend
        backend_factory = getattr(self._dependencies, "tracker_backend_factory", None)
        if backend_factory is not None:
            backend = backend_factory(self._parsed)
        else:
            backend = build_tracker_backend(
                self._parsed.tracker_id,
                close_after_seconds=float(self._parsed.close_after_seconds),
                open_confidence_threshold=float(self._parsed.open_confidence_threshold),
                continue_confidence_threshold=float(self._parsed.continue_confidence_threshold),
                use_world_anchor=self._parsed.use_world_anchor,
                world_match_distance_meters=float(self._parsed.world_match_distance_meters),
            )
        if (
            backend is None
            or not hasattr(backend, "update")
            or not hasattr(backend, "reset_stream")
        ):
            raise TypeError(
                "tracker_backend_factory must return an object that implements reset_stream() and update()"
            )
        self._backend = backend
        return backend

    def _extract_detections(self, packet: Packet) -> list[DetectionObject]:
        vision = packet.payload.get("vision")
        if not isinstance(vision, dict):
            return []
        raw = vision.get("detections")
        if not isinstance(raw, list):
            return []
        detections: list[DetectionObject] = []
        for index, item in enumerate(raw):
            if not isinstance(item, (DetectionObject, dict)):
                continue
            try:
                detection = item if isinstance(item, DetectionObject) else DetectionObject(**item)
                if isinstance(vision.get("poses"), list):
                    detection = replace(
                        detection,
                        metadata={
                            **detection.metadata,
                            "pose_source_detection_index": index,
                            "pose_source_packet_id": packet.packet_id,
                        },
                    )
                if self._parsed.motion_reference != "off":
                    detection = replace(detection, metadata={**detection.metadata,
                        "_motion_sample": (packet.packet_id, detection.bbox01)})
                detections.append(detection)
            except Exception:
                continue
        detections.sort(key=lambda detection: detection.score, reverse=True)
        return detections

    def _associate_frame_poses(
        self, packet: Packet, tracks: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Link only this frame's stream-space poses, without temporal reuse."""
        vision = packet.payload.get("vision")
        raw_poses = vision.get("poses") if isinstance(vision, dict) else None
        if not isinstance(raw_poses, list):
            return []
        poses = [
            pose
            for pose in raw_poses
            if isinstance(pose, dict)
            and pose.get("landmark_reference", "stream_image") == "stream_image"
        ]
        candidates: dict[int, list[tuple[int, float]]] = {}
        # Explicit detection/track lineage outranks geometry even if a filtered
        # tracker box differs from its measurement or people overlap exactly.
        explicit: set[int] = set()
        for pose_index, pose in enumerate(poses):
            metadata = pose.get("metadata") if isinstance(pose.get("metadata"), dict) else {}
            detection_index = metadata.get("source_detection_index")
            tracking_id = str(pose.get("tracking_id") or "")
            has_detection_index = "source_detection_index" in metadata
            if has_detection_index or tracking_id:
                explicit.add(pose_index)
            for track_index, track in enumerate(tracks):
                if str(pose.get("label") or "").lower() != str(track.get("label") or "").lower():
                    continue
                if pose.get("source_stream_id") not in (None, "", packet.stream_id):
                    continue
                if pose.get("camera_id") not in (None, "", track.get("camera_id")):
                    continue
                track_metadata = (
                    track.get("metadata") if isinstance(track.get("metadata"), dict) else {}
                )
                # A predicted track carrying an earlier frame's detection cannot
                # claim an image estimate from this frame.
                stamp = track_metadata.get("pose_source_packet_id")
                if stamp is not None and stamp != packet.packet_id:
                    continue
                if tracking_id and tracking_id != track.get("tracking_id"):
                    continue
                if has_detection_index:
                    if (
                        type(detection_index) is int
                        and stamp == packet.packet_id
                        and track_metadata.get("pose_source_detection_index") == detection_index
                    ):
                        candidates.setdefault(pose_index, []).append((track_index, 2.0))
                    continue
                if tracking_id:
                    candidates.setdefault(pose_index, []).append((track_index, 2.0))
                    continue
                pose_bbox, track_bbox = (
                    _normalize_bbox(pose.get("bbox01")),
                    _normalize_bbox(track.get("bbox01")),
                )
                if pose_bbox is not None and track_bbox is not None:
                    overlap = _bbox_iou(pose_bbox, track_bbox)
                    if overlap >= 0.3:
                        candidates.setdefault(pose_index, []).append((track_index, overlap))
        assigned: dict[int, int] = {}
        used_tracks: set[int] = set()
        reserved_tracks = {
            track_index
            for pose_index in explicit
            for track_index, _ in candidates.get(pose_index, [])
        }
        pairs = sorted(
            (
                (score, pose_index, track_index)
                for pose_index, matches in candidates.items()
                for track_index, score in matches
            ),
            reverse=True,
        )
        for score, pose_index, track_index in pairs:
            if pose_index in assigned or track_index in used_tracks:
                continue
            if pose_index not in explicit and track_index in reserved_tracks:
                continue
            # Equal alternatives are ambiguous; never choose by array order.
            if any(
                other_track != track_index
                and other_track not in used_tracks
                and abs(other_score - score) < 1e-9
                for other_track, other_score in candidates[pose_index]
            ):
                continue
            if any(
                other_pose != pose_index
                and other_pose not in assigned
                and abs(other_score - score) < 1e-9
                for other_pose, matches in candidates.items()
                for other_track, other_score in matches
                if other_track == track_index
            ):
                continue
            assigned[pose_index] = track_index
            used_tracks.add(track_index)
        return [
            {
                **poses[pose_index],
                "tracking_id": tracks[track_index]["tracking_id"],
                "source_stream_id": packet.stream_id,
                "camera_id": tracks[track_index].get("camera_id"),
            }
            for pose_index, track_index in sorted(assigned.items())
        ]

    def _motion_gate_open(self, packet: Packet) -> bool:
        value = packet.metadata.get("motion_gate_open")
        if isinstance(value, bool):
            return value
        return True

    def _pause_total_for_stream(self, source_stream_id: str, *, now_monotonic: float) -> float:
        total = float(self._pause_accumulated_by_source_stream.get(source_stream_id, 0.0))
        started = self._pause_started_by_source_stream.get(source_stream_id)
        if started is not None:
            total += max(0.0, now_monotonic - float(started))
        return total

    def _mark_paused(self, source_stream_id: str, *, now_monotonic: float) -> float:
        started = self._pause_started_by_source_stream.get(source_stream_id)
        if started is None:
            self._pause_started_by_source_stream[source_stream_id] = now_monotonic
            return 0.0
        return max(0.0, now_monotonic - float(started))

    def _mark_resumed(self, source_stream_id: str, *, now_monotonic: float) -> None:
        started = self._pause_started_by_source_stream.pop(source_stream_id, None)
        if started is None:
            return
        delta = max(0.0, now_monotonic - float(started))
        self._pause_accumulated_by_source_stream[source_stream_id] = (
            float(self._pause_accumulated_by_source_stream.get(source_stream_id, 0.0)) + delta
        )

    def _effective_age_seconds(
        self,
        state: _LifecycleState,
        *,
        now_monotonic: float,
        now_packet_ts: float | None = None,
    ) -> float:
        if (
            now_packet_ts is not None
            and state.last_seen_packet_ts is not None
            and math.isfinite(float(now_packet_ts))
            and math.isfinite(float(state.last_seen_packet_ts))
            and state.source_stream_id not in self._pause_started_by_source_stream
        ):
            return max(0.0, float(now_packet_ts) - float(state.last_seen_packet_ts))
        pause_total = self._pause_total_for_stream(
            state.source_stream_id, now_monotonic=now_monotonic
        )
        paused_since_seen = max(0.0, pause_total - float(state.last_seen_pause_total))
        return max(0.0, (now_monotonic - float(state.last_seen_monotonic)) - paused_since_seen)

    def _serialize_contract_track(self, tracked: TrackedObject) -> dict[str, Any]:
        tracklet_id = tracked.tracking_id
        raw_tracking_id = tracked.source_tracking_id or tracked.tracking_id
        item: dict[str, Any] = {
            "tracklet_id": tracklet_id,
            "raw_tracking_id": raw_tracking_id,
            "tracking_id": tracked.tracking_id,
            "source_tracking_id": tracked.source_tracking_id,
            "camera_id": tracked.camera_id,
            "label": tracked.label,
            "label_id": tracked.label_id,
            "score": float(tracked.score),
            "bbox01": [float(value) for value in tracked.bbox01],
            "model_id": tracked.model_id,
            "tracker_id": tracked.tracker_id,
        }
        if tracked.mask_artifact_name:
            item["mask_artifact_name"] = tracked.mask_artifact_name
        if tracked.keypoints:
            item["keypoints"] = [
                [float(point[0]), float(point[1]), float(point[2])] for point in tracked.keypoints
            ]
        if tracked.world_anchor:
            item["world_anchor"] = dict(tracked.world_anchor)
        if tracked.appearance_embedding_artifact_name:
            item["appearance_embedding_artifact_name"] = tracked.appearance_embedding_artifact_name
        if tracked.metadata:
            item["metadata"] = dict(tracked.metadata)
        return item

    def _serialize_tracking_candidate(
        self,
        tracked: TrackedObject,
        *,
        correlation_id: str,
        source_stream_id: str,
    ) -> dict[str, Any]:
        item = self._serialize_contract_track(tracked)
        item.update(
            {
                "tracker_track_id": tracked.source_tracking_id,
                "tracklet_id": tracked.tracking_id,
                "raw_tracking_id": tracked.source_tracking_id or tracked.tracking_id,
                "correlation_id": correlation_id,
                "source_stream_id": source_stream_id,
                "camera_id": tracked.camera_id,
            }
        )
        return item

    def _vision_payload(
        self,
        packet: Packet,
        *,
        tracks: list[dict[str, Any]],
    ) -> dict[str, Any]:
        payload = packet.payload.get("vision")
        vision = dict(payload) if isinstance(payload, dict) else {}
        vision["task"] = "tracking"
        vision["tracker_id"] = self._parsed.tracker_id
        vision["runtime"] = self._ensure_backend().tracker_id
        vision["tracks"] = tracks
        if "poses" in vision:
            vision["poses"] = self._associate_frame_poses(packet, tracks)
        if tracks and not vision.get("model_id"):
            vision["model_id"] = tracks[0].get("model_id", "")
        return vision

    def _annotate_packet(
        self,
        packet: Packet,
        *,
        objects: list[dict[str, Any]],
    ) -> Packet:
        top_object = objects[0] if objects else None
        payload = dict(packet.payload)
        payload["vision"] = self._vision_payload(
            packet,
            tracks=[dict(item) for item in objects],
        )
        payload.update(
            {
                "event_id": None,
                "event_code": None,
                "tracklet_id": None,
                "raw_tracking_id": None,
                "identity_id": None,
                "tracking_id": None,
                "tracker_track_id": None,
                "correlation_id": None,
                "source_stream_id": packet.stream_id,
                "camera_id": top_object.get("camera_id")
                if isinstance(top_object, dict)
                else self._camera_id_for_packet(packet),
            }
        )
        metadata = dict(packet.metadata)
        metadata.update(
            {
                "operator_id": self._operator_id,
                "source_stream_id": packet.stream_id,
                "event_id": None,
                "event_code": None,
                "tracklet_id": None,
                "raw_tracking_id": None,
                "identity_id": None,
                "tracking_id": None,
                "tracker_track_id": None,
                "correlation_id": None,
                "vision_task": "tracking",
                "vision_model_id": payload["vision"].get("model_id", ""),
                "vision_runtime": payload["vision"].get("runtime"),
                "vision_tracker_id": payload["vision"].get("tracker_id"),
                "camera_id": packet.payload.get("camera_id"),
            }
        )
        return replace(packet, payload=payload, metadata=metadata)

    def _record_confidence_telemetry(
        self,
        *,
        packet: Packet,
        context: Any,
        tracks: list[TrackedObject],
    ) -> None:
        if not tracks:
            return
        observe_numeric = getattr(context, "observe_telemetry_numeric", None)
        if not callable(observe_numeric):
            return
        ts_s = _packet_ts_seconds(packet)
        sample_count = min(len(tracks), max(1, int(self._telemetry_top_k)))
        for index in range(sample_count):
            try:
                observe_numeric(METRIC_VISION_CONFIDENCE, float(tracks[index].score), now_s=ts_s)
            except Exception:
                continue

    def _clear_state_for_stream(self, source_stream_id: str) -> None:
        self._inspection_samples.clear(source_stream_id)
        for tracking_key, state in list(self._state_by_tracking_key.items()):
            if state.source_stream_id != source_stream_id:
                continue
            self._state_by_tracking_key.pop(tracking_key, None)
        self._pause_started_by_source_stream.pop(source_stream_id, None)
        self._pause_accumulated_by_source_stream.pop(source_stream_id, None)
        self._first_frame_by_source_stream.pop(source_stream_id, None)
        if self._backend is not None:
            self._backend.reset_stream(source_stream_id)

    def _idle_flush_packet(self, packet: Packet) -> Packet:
        payload = dict(packet.payload)
        # Idle expiry uses the monotonic clock; it is not a new media observation.
        vision = payload.get("vision")
        next_vision = dict(vision) if isinstance(vision, dict) else {}
        next_vision["task"] = "tracking"
        next_vision["tracker_id"] = self._parsed.tracker_id
        next_vision["tracks"] = []
        if "poses" in next_vision:
            next_vision["poses"] = []
        payload["vision"] = next_vision
        metadata = dict(packet.metadata)
        metadata["source_stream_id"] = packet.stream_id
        metadata["vision_track_idle_flush"] = True
        return Packet.create(
            stream_id=packet.stream_id,
            lifecycle=Lifecycle.UPDATE,
            payload=payload,
            artifacts={},
            metadata=metadata,
            parent_packet_id=packet.packet_id,
        )

    async def _flush_idle_events(self, context) -> list[Packet]:  # noqa: ANN001
        outputs: list[Packet] = []
        for source_stream_id, packet in list(self._last_packet_by_source_stream.items()):
            out = await self._event_assembler.process_packet(
                self._idle_flush_packet(packet), context
            )
            if not out:
                continue
            outputs.extend(out)
            # A single expired event must not reset the other tracks or their IDs.
            for key, state in list(self._state_by_tracking_key.items()):
                if (state.source_stream_id == source_stream_id
                        and self._effective_age_seconds(state, now_monotonic=time.monotonic())
                        >= self._parsed.close_after_seconds):
                    self._state_by_tracking_key.pop(key, None)
        return outputs

    def _reset_stream(self, packet: Packet, context, *, reason: str) -> list[Packet]:
        outputs = self._event_assembler.close_stream(packet)
        for output in outputs:
            output.metadata["vision_track_end_reason"] = reason
        self._clear_state_for_stream(packet.stream_id)
        logger = getattr(context, "logger", None)
        if logger is not None:
            logger.info("Tracking reset: source=%s reason=%s capture=%s closed_events=%s",
                        packet.stream_id, reason, self._capture_by_source_stream.get(packet.stream_id),
                        len(outputs))
        return outputs

    async def run(self, context) -> None:  # noqa: ANN001
        while not context.is_cancelled():
            packet = await context.read(port=self.input_port, timeout_s=self.read_timeout_s)
            started_ns = time.monotonic_ns()
            try:
                with inspection_execution(context, packet):
                    out_packets = (
                        await self._flush_idle_events(context)
                        if packet is None
                        else await self.process_packet(packet, context)
                    )
            except Exception as exc:
                context.metrics.record_error(exc)
                context.logger.exception("Node '%s' failed to process packet", context.node_id)
                continue
            context.metrics.record_latency(
                max(0.0, (time.monotonic_ns() - started_ns) / 1_000_000.0)
            )
            if packet is not None:
                context.metrics.record_completion()
            for out_packet in out_packets:
                await context.emit(out_packet, port=self.output_port)

    def _run_backend_update(
        self,
        packet: Packet,
        context: Any,
        *,
        detections: list[DetectionObject],
        frame_ts: float,
    ):
        _artifact_name, frame = resolve_image_artifact_for_data(packet)
        backend = self._ensure_backend()
        concurrency_key = f"vision.track:{backend.tracker_id}"
        runtime_metadata = dict(packet.metadata)
        runtime_metadata["camera_id"] = self._camera_id_for_packet(packet)
        runtime_metadata.pop("world_anchor", None)
        if (world_anchor := self._world_anchor_for_packet(packet)) is not None:
            runtime_metadata["world_anchor"] = world_anchor
        if (
            appearance_embedding_artifact_name
            := self._appearance_embedding_artifact_name_for_packet(packet)
        ) is not None:
            runtime_metadata["appearance_embedding_artifact_name"] = (
                appearance_embedding_artifact_name
            )
        return context.run_blocking(
            backend.update,
            packet.stream_id,
            frame,
            detections,
            frame_ts=frame_ts,
            metadata=runtime_metadata,
            concurrency_key=concurrency_key,
        )

    async def process_packet(self, packet: Packet, context) -> list[Packet]:  # noqa: ANN001
        now_monotonic = time.monotonic()
        source_stream_id = packet.stream_id
        outputs: list[Packet] = []
        evidence = packet.payload.get("capture_evidence")
        previous = self._capture_by_source_stream.get(source_stream_id)
        if evidence is not None:
            if resolve_frame_freshness(packet).age_seconds is None:
                return []
            capture = (evidence["capture_instance"], evidence["generation"],
                       evidence["sequence"], evidence["published_at"])
            if previous is not None:
                same_instance = capture[0] == previous[0]
                same_generation = capture[:2] == previous[:2]
                older_sequence = capture[2] < previous[2] or (
                    capture[2] == previous[2] and packet.lifecycle != Lifecycle.CLOSE
                )
                if (capture[3] < previous[3]
                        or (not same_instance and capture[3] == previous[3])
                        or (same_instance and capture[1] < previous[1])
                        or (same_generation and older_sequence)):
                    return []
                if capture[:2] != previous[:2]:
                    if packet.lifecycle == Lifecycle.CLOSE:
                        return []
                    outputs.extend(self._reset_stream(packet, context, reason="capture_changed"))
            self._capture_by_source_stream[source_stream_id] = capture
        if packet.lifecycle == Lifecycle.CLOSE:
            outputs.extend(self._reset_stream(packet, context, reason="source_closed"))
            self._last_packet_by_source_stream.pop(source_stream_id, None)
            return outputs
        if previous is not None and evidence is None:
            return []
        self._last_packet_by_source_stream[source_stream_id] = replace(packet, artifacts={})

        if bool(self._parsed.pause_when_gate_closed) and not self._motion_gate_open(packet):
            self._inspection_samples.clear(source_stream_id)
            paused_for = self._mark_paused(source_stream_id, now_monotonic=now_monotonic)
            max_paused = float(self._parsed.max_paused_seconds)
            if max_paused > 0.0 and paused_for >= max_paused and any(
                state.source_stream_id == source_stream_id for state in self._state_by_tracking_key.values()
            ):
                outputs.extend(self._reset_stream(packet, context, reason="pause_timeout"))
            annotated = self._annotate_packet(packet, objects=[])
            return outputs + await self._event_assembler.process_packet(annotated, context)

        self._mark_resumed(source_stream_id, now_monotonic=now_monotonic)
        detections = self._extract_detections(packet)
        frame_ts = _packet_ts_seconds(packet)
        artifact_name, frame = resolve_image_artifact_for_data(packet)
        inspection_frame = await copy_inspection_frame(context, frame)
        if inspection_frame is None:
            self._inspection_samples.clear()
        tracked_objects = await self._run_backend_update(
            packet,
            context,
            detections=detections,
            frame_ts=frame_ts,
        )
        if tracked_objects is None:
            tracked_objects = []
        tracks: list[TrackedObject] = []
        for item in list(tracked_objects):
            if isinstance(item, TrackedObject):
                tracks.append(self._normalize_track_from_packet(item, packet=packet))
                continue
            if not isinstance(item, dict):
                continue
            normalized = dict(item)
            normalized["camera_id"] = normalize_identifier(
                normalized.get("camera_id"),
                fallback=self._camera_id_for_packet(packet),
            )
            if (
                normalized.get("world_anchor") is None
                and (world_anchor := self._world_anchor_for_packet(packet)) is not None
            ):
                normalized["world_anchor"] = world_anchor
            if (
                normalized.get("appearance_embedding_artifact_name") is None
                and (
                    appearance_embedding_artifact_name
                    := self._appearance_embedding_artifact_name_for_packet(packet)
                )
                is not None
            ):
                normalized["appearance_embedding_artifact_name"] = (
                    appearance_embedding_artifact_name
                )
            try:
                tracks.append(TrackedObject(**normalized))
            except Exception:
                continue
        tracks.sort(key=lambda tracked: tracked.score, reverse=True)
        self._record_confidence_telemetry(packet=packet, context=context, tracks=tracks)

        annotated_packets = self._process_packet_annotate(
            packet,
            tracks=tracks,
            now_monotonic=now_monotonic,
            packet_ts=frame_ts if math.isfinite(frame_ts) else None,
        )
        if not annotated_packets:
            return outputs
        # Even an empty processed frame starts coverage. Pauses and idle polls bypass this path.
        if evidence is not None and math.isfinite(frame_ts):
            annotated_packets[0].metadata["tracking_started_at"] = self._first_frame_by_source_stream.setdefault(
                source_stream_id, frame_ts
            )
        events = await self._event_assembler.process_packet(annotated_packets[0], context)
        if inspection_frame is not None:
            try:
                segments = {track.tracking_id: state.correlation_id for track in tracks[:16]
                            if (state := self._state_by_tracking_key.get((source_stream_id, track.tracking_id))) is not None}
                context.inspect("analyzed", packet, frame=inspection_frame, model_id=self._parsed.tracker_id,
                    reason="inspection_capacity" if len(tracks) > 16 else None,
                    geometry=packet.artifacts[artifact_name].metadata.get("image_geometry"),
                    visuals=self._inspection_samples.project(packet, artifact_name, tracks, segments,
                        motion=self._event_assembler.frame_motion))
            except Exception:
                pass  # Inspection cannot change functional tracking or event assembly.
        return outputs + events

    def _process_packet_annotate(
        self,
        packet: Packet,
        *,
        tracks: list[TrackedObject],
        now_monotonic: float,
        packet_ts: float | None,
    ) -> list[Packet]:
        source_stream_id = packet.stream_id
        pause_total_now = self._pause_total_for_stream(
            source_stream_id, now_monotonic=now_monotonic
        )
        active_keys: set[tuple[str, str]] = set()
        objects: list[dict[str, Any]] = []

        for tracked in tracks:
            tracking_key = (source_stream_id, tracked.tracking_id)
            active_keys.add(tracking_key)
            state = self._state_by_tracking_key.get(tracking_key)
            if state is None:
                state = _LifecycleState(
                    correlation_id=uuid.uuid4().hex,
                    stream_id=f"obj:{source_stream_id}:{tracked.tracking_id}",
                    source_stream_id=source_stream_id,
                    opened=True,
                    last_seen_monotonic=now_monotonic,
                    last_seen_packet_ts=packet_ts,
                    last_seen_pause_total=pause_total_now,
                    last_emit_monotonic=now_monotonic,
                    last_emit_packet_ts=packet_ts,
                    tracked_object=tracked,
                )
                self._state_by_tracking_key[tracking_key] = state
            else:
                state.opened = True
                state.last_seen_monotonic = now_monotonic
                state.last_seen_packet_ts = packet_ts
                state.last_seen_pause_total = pause_total_now
                state.last_emit_monotonic = now_monotonic
                state.last_emit_packet_ts = packet_ts
                state.tracked_object = tracked

            objects.append(
                self._serialize_tracking_candidate(
                    tracked,
                    correlation_id=state.correlation_id,
                    source_stream_id=source_stream_id,
                )
            )

        close_after_seconds = float(self._parsed.close_after_seconds)
        for tracking_key, state in list(self._state_by_tracking_key.items()):
            if state.source_stream_id != source_stream_id:
                continue
            if tracking_key in active_keys:
                continue
            if (
                self._effective_age_seconds(
                    state,
                    now_monotonic=now_monotonic,
                    now_packet_ts=packet_ts,
                )
                < close_after_seconds
            ):
                continue
            self._state_by_tracking_key.pop(tracking_key, None)

        out = self._annotate_packet(packet, objects=objects)
        return [out]
