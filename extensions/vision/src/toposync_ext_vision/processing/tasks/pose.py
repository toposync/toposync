from __future__ import annotations

from dataclasses import replace
import math
from typing import Any

from toposync.runtime.pipelines.execution import (
    PipelineRuntimeDependencies,
    TransformOperatorRuntime,
)
from toposync.runtime.pipelines.images import resolve_image_artifact_for_data
from toposync.runtime.pipelines.packet_contract import resolve_media_dimensions, resolve_media_ts
from toposync.runtime.pipelines.runtime import Lifecycle, Packet

from ...pipelines.schemas import VisionPoseEstimateConfig
from ...registry.manifests import ModelManifest, ModelRegistry, build_default_model_registry
from ..artifact_helpers import (
    project_detection_bbox_to_stream_space,
    project_keypoints_to_stream_space,
)
from ..contracts import DetectionObject, PoseBackend, PoseObject, normalize_bbox01
from ..pose_landmarks import project_pose_landmarks, selected_image_to_stream_matrix
from toposync.runtime.pipelines.inspection import copy_inspection_frame
from ..hand_association import associate_hands
from ..inspection import pose_visuals
from ..runtime_backends import build_pose_backend
from .event_assembler import _bbox_iou


def _project_estimates(landmarks, packet, artifact_name):
    # Inverting a crop can put an extrapolated point back inside the stream.
    # Preserve its coordinates without treating unseen pixels as evidence.
    estimates = [
        replace(point, visibility="outside_image")
        if point.position is not None and any(v < 0 or v > 1 for v in point.position)
        else point
        for point in landmarks
    ]
    return project_pose_landmarks(estimates, packet, selected_artifact_name=artifact_name)


def _unique_best(scores):
    if not scores:
        return None
    best = max(scores.values())
    tied = [key for key, score in scores.items() if math.isclose(score, best, abs_tol=1e-9)]
    return tied[0] if len(tied) == 1 else None


class VisionPoseEstimateRuntime(TransformOperatorRuntime):
    def __init__(
        self,
        config: dict[str, Any],
        dependencies: PipelineRuntimeDependencies,
        *,
        operator_id: str = "vision.pose_estimate",
    ) -> None:
        self._parsed = VisionPoseEstimateConfig.model_validate(config)
        self._dependencies = dependencies
        self._operator_id = str(operator_id or "").strip() or "vision.pose_estimate"
        self._backend: PoseBackend | None = None
        self._hands_backend = None
        self._invalid_hand_artifacts = None
        self._manifest: ModelManifest | None = None

    def _model_registry(self) -> ModelRegistry:
        registry = getattr(self._dependencies, "vision_model_registry", None)
        if isinstance(registry, ModelRegistry):
            return registry
        return build_default_model_registry()

    def _ensure_manifest(self) -> ModelManifest:
        if self._manifest is not None:
            return self._manifest
        self._manifest = self._model_registry().resolve_pose_manifest(self._parsed.model_id)
        return self._manifest

    def _ensure_backend(self) -> PoseBackend:
        if self._backend is not None:
            return self._backend
        backend_factory = getattr(self._dependencies, "pose_backend_factory", None)
        manifest = self._ensure_manifest()
        backend = (
            build_pose_backend(manifest) if backend_factory is None else backend_factory(manifest)
        )
        if backend is None or not hasattr(backend, "estimate_pose"):
            raise TypeError(
                "pose_backend_factory must return an object that implements estimate_pose()"
            )
        self._backend = backend
        return backend

    def _collect_detection_hints(
        self,
        packet: Packet,
        *,
        selected_artifact_name: str | None = None,
    ) -> tuple[list[DetectionObject], list[tuple[float, float, float, float]]]:
        import numpy as np
        from toposync.runtime.pipelines.image_geometry import source_pixels

        vision = packet.payload.get("vision")
        raw_items = vision.get("detections") if isinstance(vision, dict) else None
        subject = packet.payload.get("subject")
        scoped = isinstance(subject, dict) and subject.get("id") and "bbox01" in subject
        if scoped:
            raw_items = [
                {
                    "label": subject.get("category") or "person",
                    "label_id": None,
                    "score": subject.get("confidence", 1.0),
                    "bbox01": subject["bbox01"],
                    "model_id": str(vision.get("model_id") or "")
                    if isinstance(vision, dict)
                    else "",
                    "metadata": {
                        "actor_subject_id": subject["id"],
                        "tracking_id": packet.payload.get("tracking_id"),
                    },
                },
                *(raw_items if isinstance(raw_items, list) else []),
            ]
        if not isinstance(raw_items, list):
            return [], []
        try:
            inverse = np.linalg.inv(
                selected_image_to_stream_matrix(
                    packet,
                    selected_artifact_name=selected_artifact_name,
                )
            )
        except (
            ValueError,
            TypeError,
            AttributeError,
            IndexError,
            OverflowError,
            np.linalg.LinAlgError,
        ):
            return [], []
        neighbour_boxes = []
        detections: list[DetectionObject] = []
        for index, raw in enumerate(raw_items):
            try:
                bbox = raw.bbox01 if isinstance(raw, DetectionObject) else raw.get("bbox01")
                if len(bbox) != 4 or not all(math.isfinite(float(value)) for value in bbox):
                    continue
                detection = raw if isinstance(raw, DetectionObject) else DetectionObject(**raw)
                if detection.label != "person":
                    continue
                x1, y1, x2, y2 = detection.bbox01
                if x2 <= x1 or y2 <= y1:
                    continue
                corners = source_pixels([(x1, y1), (x2, y1), (x2, y2), (x1, y2)], inverse)
                selected_bbox = normalize_bbox01(
                    (
                        float(corners[:, 0].min()),
                        float(corners[:, 1].min()),
                        float(corners[:, 0].max()),
                        float(corners[:, 1].max()),
                    )
                )
                if selected_bbox[2] <= selected_bbox[0] or selected_bbox[3] <= selected_bbox[1]:
                    continue
                neighbour_boxes.append(selected_bbox)
                if scoped and index != 0:
                    continue
                metadata = {**detection.metadata, "pose_detection_index": index}
                detections.append(replace(detection, bbox01=selected_bbox, metadata=metadata))
            except (ValueError, TypeError, AttributeError, OverflowError):
                continue
        detections.sort(key=lambda detection: detection.score, reverse=True)
        return detections[:self._parsed.max_poses_per_frame], neighbour_boxes

    def _collect_track_hints(self, packet: Packet) -> list[dict[str, Any]]:
        vision = packet.payload.get("vision")
        raw_items = vision.get("tracks") if isinstance(vision, dict) else None
        if not isinstance(raw_items, list):
            return []
        tracks: list[dict[str, Any]] = []
        for raw in raw_items:
            if not isinstance(raw, dict):
                continue
            raw_bbox = raw.get("bbox01")
            if not isinstance(raw_bbox, (list, tuple)) or len(raw_bbox) < 4:
                continue
            try:
                bbox01 = normalize_bbox01(
                    (
                        float(raw_bbox[0]),
                        float(raw_bbox[1]),
                        float(raw_bbox[2]),
                        float(raw_bbox[3]),
                    )
                )
            except Exception:
                continue
            tracks.append(
                {
                    "tracking_id": str(raw.get("tracking_id") or "").strip() or None,
                    "label": str(raw.get("label", raw.get("category")) or "").strip().lower(),
                    "bbox01": bbox01,
                }
            )
        return tracks

    def _assign_tracking_ids(self, poses, track_hints):
        # Honor explicit identities first, including when no track hints were supplied.
        assigned = {}
        reserved = set()
        for index, pose in enumerate(poses):
            if pose.tracking_id and pose.tracking_id not in reserved:
                assigned[index] = pose.tracking_id
                reserved.add(pose.tracking_id)

        proposals = {}
        for index, pose in enumerate(poses):
            if pose.tracking_id:
                continue
            scores = {}
            for hint in track_hints:
                identifier = hint["tracking_id"]
                if not identifier or identifier in reserved or hint["label"] not in ("", pose.label):
                    continue
                score = _bbox_iou(pose.bbox01, hint["bbox01"])
                if score >= 0.3:
                    scores[identifier] = max(score, scores.get(identifier, 0))
            identifier = _unique_best(scores)
            if identifier is not None:
                proposals.setdefault(identifier, {})[index] = scores[identifier]

        for identifier, scores in proposals.items():
            index = _unique_best(scores)
            if index is not None:
                assigned[index] = identifier
        return [replace(pose, tracking_id=assigned.get(index)) for index, pose in enumerate(poses)]

    def _normalize_poses(
        self,
        raw_poses: list[PoseObject] | list[dict[str, Any]] | None,
        *,
        packet: Packet,
        manifest: ModelManifest,
        track_hints: list[dict[str, Any]],
        selected_artifact_name: str | None,
    ) -> list[PoseObject]:
        poses: list[PoseObject] = []
        for raw_item in list(raw_poses or []):
            if isinstance(raw_item, PoseObject):
                pose = raw_item
            elif isinstance(raw_item, dict):
                pose = PoseObject(**raw_item)
            else:
                continue
            if not pose.label or not pose.landmarks:
                continue
            already_stream = pose.landmark_reference == "stream_image"
            bbox01 = (
                pose.bbox01
                if already_stream
                else project_detection_bbox_to_stream_space(
                    pose.bbox01,
                    packet,
                    selected_artifact_name=selected_artifact_name,
                )
            )
            keypoints = (
                pose.keypoints
                if already_stream
                else project_keypoints_to_stream_space(
                    pose.keypoints,
                    packet,
                    selected_artifact_name=selected_artifact_name,
                )
            )
            if bbox01 is None:
                continue
            landmarks = (
                pose.landmarks
                if already_stream
                else _project_estimates(pose.landmarks, packet, selected_artifact_name)
            )
            metadata = dict(pose.metadata)
            metadata["image_estimate"] = {
                "reference": pose.landmark_reference,
                "units": "image_fraction",
                "artifact_name": selected_artifact_name,
                "landmarks": [point.to_dict() for point in pose.landmarks],
            }
            poses.append(
                replace(
                    pose,
                    bbox01=bbox01,
                    keypoints=keypoints or [],
                    landmarks=landmarks,
                    landmark_reference="stream_image",
                    metadata=metadata,
                    model_id=str(pose.model_id or "").strip() or manifest.model_id,
                )
            )
        poses.sort(key=lambda item: item.score, reverse=True)
        # Both sides now use the original stream coordinates. One track cannot
        # identify two people in a frame, even when their boxes overlap.
        selected_poses = poses[: int(self._parsed.max_poses_per_frame)]
        return self._assign_tracking_ids(selected_poses, track_hints)

    def _serialize_contract_pose(self, pose: PoseObject) -> dict[str, Any]:
        item: dict[str, Any] = {
            "label": pose.label,
            "score": float(pose.score),
            "bbox01": [float(value) for value in pose.bbox01],
            "keypoints": [
                [float(point[0]), float(point[1]), float(point[2])] for point in pose.keypoints
            ],
            "model_id": pose.model_id,
            "schema_version": 1,
            "skeleton_id": pose.skeleton_id,
            "landmark_reference": pose.landmark_reference,
            "landmark_units": "image_fraction",
            "landmarks": [point.to_dict() for point in pose.landmarks],
        }
        if pose.tracking_id:
            item["tracking_id"] = pose.tracking_id
        if pose.metadata:
            item["metadata"] = dict(pose.metadata)
        return item

    def _annotate_packet(
        self,
        packet: Packet,
        *,
        manifest: ModelManifest,
        backend: PoseBackend,
        poses: list[PoseObject],
        selected_artifact_name: str,
    ) -> Packet:
        pose_payloads = [self._serialize_contract_pose(item) for item in poses]
        subject = packet.payload.get("subject")
        actor = subject.get("id") if isinstance(subject, dict) else None
        if isinstance(actor, str) and actor and "bbox01" in subject:
            for item in pose_payloads:
                if item.get("metadata", {}).get("actor_subject_id") == actor:
                    item["actor_subject_id"] = actor
        top_pose = pose_payloads[0] if pose_payloads else None

        payload = dict(packet.payload)
        vision = dict(payload.get("vision")) if isinstance(payload.get("vision"), dict) else {}
        vision.update(
            {
                "task": "pose",
                "model_id": manifest.model_id,
                "runtime": str(getattr(backend, "backend_id", "") or manifest.runtime),
                "poses": pose_payloads,
                "pose_status": "ready" if pose_payloads else "empty",
                "pose_frame_packet_id": packet.packet_id,
                "pose_media_ts": resolve_media_ts(packet),
            }
        )
        artifact = packet.artifacts[selected_artifact_name]
        geometry = artifact.metadata.get("image_geometry")
        source_size = geometry.get("source_size") if isinstance(geometry, dict) else None
        if geometry is None:
            transformed = any(
                isinstance(transform, dict) and transform.get("output_artifact_name", "main") == selected_artifact_name
                for transform in (packet.payload.get("frame_crop"), packet.payload.get("frame_warp"))
            )
            original = packet.artifacts.get("original") if transformed or selected_artifact_name == "main" else None
            if original is not None and getattr(original.data, "shape", None) is not None:
                source_size = [original.data.shape[1], original.data.shape[0]]
            elif not transformed:
                shape = getattr(artifact.data, "shape", ())
                if len(shape) >= 2:
                    source_size = [shape[1], shape[0]]
                elif selected_artifact_name == "main":
                    source_size = resolve_media_dimensions(packet)
        vision["pose_source_size"] = (
            list(source_size)
            if isinstance(source_size, (list, tuple)) and len(source_size) == 2 and all(isinstance(v, int) and v > 1 for v in source_size)
            else None
        )
        payload["vision"] = vision
        payload.setdefault("source_stream_id", packet.stream_id)
        if "tracking_id" not in payload and not payload.get("subject") and len(poses) == 1:
            payload["tracking_id"] = top_pose.get("tracking_id")

        metadata = dict(packet.metadata)
        metadata.update(
            {
                "operator_id": self._operator_id,
                "vision_task": "pose",
                "vision_model_id": manifest.model_id,
                "vision_runtime": vision.get("runtime"),
            }
        )
        metadata.setdefault("source_stream_id", payload["source_stream_id"])
        if "tracking_id" in payload:
            metadata.setdefault("tracking_id", payload["tracking_id"])
        return replace(packet, payload=payload, metadata=metadata)

    def _attach_hands(self, packet, frame, artifact_name, detections, poses):
        from ..runtime_backends.mediapipe_hands import MediaPipeHandsBackend

        vision = packet.payload["vision"]
        size = vision.get("pose_source_size")
        if not size:
            return "geometry_unavailable"
        if not poses or not detections:
            return "empty"
        if self._hands_backend is None:
            registry = self._model_registry()
            palm = registry.get_manifest("mediapipe_palm_detection")
            hand = registry.get_manifest("mediapipe_hand_21")
            if palm is None or hand is None:
                return "models_unavailable"
            try:
                signature = []
                for manifest in (palm, hand):
                    path = manifest.resolve_artifact_path()
                    stat = path.stat()
                    signature.append((path, manifest.sha256, stat.st_size, stat.st_ctime_ns, stat.st_mtime_ns))
                if signature == self._invalid_hand_artifacts:
                    return "models_invalid"
                self._hands_backend = MediaPipeHandsBackend(palm, hand)
            except OSError:
                return "models_unavailable"
            except ValueError:
                # Retry validation after a file is repaired, including atomic replacement.
                self._invalid_hand_artifacts = signature
                return "models_invalid"
            self._invalid_hand_artifacts = None
        hands = [
            replace(hand, landmark_reference="stream_image", landmarks=tuple(
                _project_estimates(hand.landmarks, packet, artifact_name)
            ))
            for hand in self._hands_backend.estimate_person_hands(frame, detections)
        ]
        matched = False
        for assignment in associate_hands(poses, hands, image_size=size):
            if assignment.status != "matched":
                continue
            item = hands[assignment.hand_index].to_dict()
            item["open_palm_angle_degrees"] = hands[assignment.hand_index].open_palm_angle(size)
            item["association"] = {"status": "matched", "side": assignment.side,
                                   "distance_forearm_lengths": assignment.distance_forearm_lengths}
            vision["poses"][assignment.pose_index].setdefault("hands", []).append(item)
            matched = True
        return "matched" if matched else "empty"

    async def shutdown(self):
        self._hands_backend = None
        self._invalid_hand_artifacts = None
        self._backend = None
        await super().shutdown()

    async def process_packet(self, packet: Packet, context) -> list[Packet]:  # noqa: ANN001
        if packet.lifecycle == Lifecycle.CLOSE:
            return [packet]
        artifact_name, frame = resolve_image_artifact_for_data(
            packet,
            input_artifact_name=self._parsed.input_artifact_name,
        )
        if frame is None:
            # Preserve lifecycle and identity even when the image is unavailable.
            # Clear this frame's pose evidence instead of replaying stale joints.
            vision = dict(packet.payload.get("vision") or {})
            vision.update({"poses": [], "pose_status": "image_unavailable"})
            if self._parsed.estimate_hands:
                vision["hand_status"] = "image_unavailable"
            return [replace(packet, payload={**packet.payload, "vision": vision})]

        manifest = self._ensure_manifest()
        backend = self._ensure_backend()
        selected, neighbour_boxes = self._collect_detection_hints(
            packet, selected_artifact_name=artifact_name
        )
        track_hints = self._collect_track_hints(packet)
        inspection_frame = await copy_inspection_frame(context, frame)
        concurrency_key = f"vision.pose_estimate:{manifest.runtime}:{manifest.model_id}"
        options = {}
        if len(selected) < len(neighbour_boxes):
            from ..runtime_backends.mediapipe_pose import MediaPipePoseBackend
            from ..runtime_backends.rtmpose_halpe26 import RTMPoseHalpe26Backend

            if isinstance(backend, (MediaPipePoseBackend, RTMPoseHalpe26Backend)):
                options["neighbour_boxes"] = neighbour_boxes
        raw_poses = await context.run_blocking(
            backend.estimate_pose,
            frame,
            detections=selected,
            **options,
            concurrency_key=concurrency_key,
        )
        poses = self._normalize_poses(
            raw_poses,
            packet=packet,
            manifest=manifest,
            track_hints=track_hints,
            selected_artifact_name=artifact_name,
        )
        if inspection_frame is not None:
            try:
                context.inspect("analyzed", packet, frame=inspection_frame, model_id=manifest.model_id,
                                geometry=packet.artifacts[artifact_name].metadata.get("image_geometry"),
                                visuals=pose_visuals(packet, artifact_name, poses))
            except Exception:
                pass  # Diagnostic projection must not change the functional pose output.
        result = self._annotate_packet(
            packet, manifest=manifest, backend=backend, poses=poses, selected_artifact_name=artifact_name,
        )
        if self._parsed.estimate_hands:
            try:
                status = await context.run_blocking(
                    self._attach_hands, result, frame, artifact_name, selected, poses,
                    concurrency_key=concurrency_key,
                )
            except Exception as error:
                # Native hand inference is optional. Discard any partial assignments.
                for pose in result.payload["vision"]["poses"]:
                    pose.pop("hands", None)
                metrics = getattr(context, "metrics", None)
                if metrics is not None:
                    metrics.record_error(error)
                status = "inference_failed"
            result.payload["vision"]["hand_status"] = status
        else:
            result.payload["vision"].pop("hand_status", None)
        return [result]
