"""Top-down BlazePose inference using the pinned OpenCV Zoo ONNX export.

The caller owns person detection. The backend neither detects people nor keeps
temporal state. Its hip-relative 3D prediction is not a world-map coordinate.
"""

from __future__ import annotations

import hashlib
import math
from pathlib import Path

import numpy as np

from ..contracts import DetectionObject, PoseObject
from .onnxruntime_backend import _OnnxRuntimeSessionBackend


MEDIAPIPE_NAMES = (
    "nose",
    "left_eye_inner",
    "left_eye",
    "left_eye_outer",
    "right_eye_inner",
    "right_eye",
    "right_eye_outer",
    "left_ear",
    "right_ear",
    "mouth_left",
    "mouth_right",
    "left_shoulder",
    "right_shoulder",
    "left_elbow",
    "right_elbow",
    "left_wrist",
    "right_wrist",
    "left_pinky",
    "right_pinky",
    "left_index",
    "right_index",
    "left_thumb",
    "right_thumb",
    "left_hip",
    "right_hip",
    "left_knee",
    "right_knee",
    "left_ankle",
    "right_ankle",
    "left_heel",
    "right_heel",
    "left_foot_index",
    "right_foot_index",
)


_CROP_SCALE = 1.25


def prepare_person_crop(frame, bbox01):
    """Square upright crop, equivalent to the reference with zero rotation.

    Padding is explicit and black. Output coordinates are allowed outside the
    image. Pixel coordinates follow the Zoo reference's edge convention.
    """
    import cv2

    image = np.asarray(frame)
    if image.ndim != 3 or image.shape[2] != 3 or min(image.shape[:2]) < 2:
        raise ValueError("Pose requires a BGR image with three channels and size >= 2")
    height, width = image.shape[:2]
    # Use pixel centres throughout the pipeline's normalized-image contract.
    x1, y1, x2, y2 = np.asarray(bbox01, dtype=float) * [
        width - 1,
        height - 1,
        width - 1,
        height - 1,
    ]
    if not np.isfinite([x1, y1, x2, y2]).all() or x2 <= x1 or y2 <= y1:
        raise ValueError("Pose person bounding box is empty or invalid")
    center = np.asarray([(x1 + x2) / 2, (y1 + y2) / 2])
    radius = max(x2 - x1, y2 - y1) * (_CROP_SCALE / 2)
    left, top = (center - radius).astype(int)
    right, bottom = (center + radius).astype(int)
    if right - left > 4 * max(width, height) or bottom - top > 4 * max(width, height):
        raise ValueError("Pose crop exceeds image support")
    ix1, iy1 = max(0, left), max(0, top)
    ix2, iy2 = min(width, right), min(height, bottom)
    if ix2 <= ix1 or iy2 <= iy1:
        raise ValueError("Pose person bounding box is outside the image")
    crop = cv2.copyMakeBorder(
        image[iy1:iy2, ix1:ix2],
        iy1 - top,
        bottom - iy2,
        ix1 - left,
        right - ix2,
        cv2.BORDER_CONSTANT,
        value=(0, 0, 0),
    )
    tensor = cv2.resize(crop, (256, 256), interpolation=cv2.INTER_AREA)
    tensor = cv2.cvtColor(tensor, cv2.COLOR_BGR2RGB).astype(np.float32) / 255.0
    return tensor[None], (int(left), int(top), int(right), int(bottom))


def _mask_neighbour_context(tensor, crop, bbox, people, height, width):
    # A square crop can show two side-by-side people at the same scale. Only
    # trim a side if each person's crop can include the other person's centre.
    left, _, right, _ = crop
    x1, y1, x2, y2 = bbox
    center = (x1 + x2) / 2
    margin = (x2 - x1) * ((_CROP_SCALE - 1) / 2)
    scale = tensor.shape[2] / (right - left)
    valid_left, valid_right = 0, tensor.shape[2]
    for other in people:
        nx1, ny1, nx2, ny2 = other
        if min(y2, ny2) <= max(y1, ny1):
            continue
        neighbour_center = (nx1 + nx2) / 2
        if not left <= neighbour_center * (width - 1) < right:
            continue
        neighbour_margin = (nx2 - nx1) * ((_CROP_SCALE - 1) / 2)
        if nx1 - neighbour_margin <= center <= nx2 + neighbour_margin:
            continue
        radius = max((nx2 - nx1) * (width - 1), (ny2 - ny1) * (height - 1)) * (_CROP_SCALE / 2)
        if abs(neighbour_center - center) * (width - 1) >= radius:
            continue
        if neighbour_center < x1 - margin:
            end = math.floor(((x1 - margin) * (width - 1) - left) * scale)
            valid_left = max(valid_left, end)
            tensor[:, :, :max(0, end)] = 0
        elif neighbour_center > x2 + margin:
            start = math.ceil(((x2 + margin) * (width - 1) - left) * scale)
            valid_right = min(valid_right, max(0, start))
            tensor[:, :, max(0, start):] = 0
    return valid_left, valid_right


_MASK_PATCH_RADIUS = 3


def _landmark_mask_patch(mask, columns, crop, x, y):
    """Sample registered logits around a landmark in the selected image's native pixels."""
    import cv2

    left, top, right, bottom = crop
    offsets = np.arange(-_MASK_PATCH_RADIUS, _MASK_PATCH_RADIUS + 1, dtype=np.float32)
    u = (round(x) + offsets - left + 0.5) * (256 / (right - left)) - 0.5
    v = (round(y) + offsets - top + 0.5) * (256 / (bottom - top)) - 0.5
    if u[0] < columns[0] or u[-1] > columns[1] - 1 or v[0] < 0 or v[-1] > 255:
        return None
    return cv2.remap(mask, *np.meshgrid(u, v), cv2.INTER_LINEAR)


def _mark_head_and_hand_background(pose, mask, columns, width, height):
    excluded = []
    for index in (7, 8, 19, 20):
        point = pose.landmarks[index]
        if point.position is None:
            continue
        x, y = np.asarray(point.position) * [width - 1, height - 1]
        margin = _MASK_PATCH_RADIUS
        if not (margin <= x <= width - 1 - margin and margin <= y <= height - 1 - margin):
            continue
        patch = _landmark_mask_patch(mask, columns, pose.metadata["crop_pixels"], x, y)
        if patch is not None and np.isfinite(patch).all() and np.all(patch < 0):
            excluded.append(point.name)
    if excluded:
        pose.metadata["landmarks_outside_person_mask"] = excluded


def _mark_foot_mask_conflicts(poses, masks, width, height):
    for pose, (mask, columns) in zip(poses, masks, strict=True):
        conflicts = []
        for point in pose.landmarks[29:33]:
            if point.position is None:
                continue
            u, v = point.position
            x, y = u * (width - 1), v * (height - 1)
            radius = _MASK_PATCH_RADIUS
            if not (radius <= x <= width - 1 - radius and radius <= y <= height - 1 - radius):
                continue
            others = [
                (other, other_mask)
                for other, other_mask in zip(poses, masks, strict=True)
                if other is not pose and other.bbox01[0] <= u <= other.bbox01[2]
                and other.bbox01[1] <= v <= other.bbox01[3]
            ]
            if not others:
                continue
            own = _landmark_mask_patch(mask, columns, pose.metadata["crop_pixels"], x, y)
            if own is None or not np.all(np.isfinite(own)):
                continue
            mixed = np.any(own > 0)
            if mixed:
                # A mixed edge alone does not identify the owner. Require the whole patch
                # outside this detection and fully inside the competing detection as well.
                left, right = (round(x) - radius) / (width - 1), (round(x) + radius) / (width - 1)
                top, bottom = (round(y) - radius) / (height - 1), (round(y) + radius) / (height - 1)
                x1, y1, x2, y2 = pose.bbox01
                outside = right < x1 or left > x2 or bottom < y1 or top > y2
                if not outside or own[radius, radius] >= 0 or np.count_nonzero(own < 0) <= own.size // 2:
                    continue
            for other, (other_mask, other_columns) in others:
                if mixed:
                    x1, y1, x2, y2 = other.bbox01
                    if not (x1 <= left and right <= x2 and y1 <= top and bottom <= y2):
                        continue
                patch = _landmark_mask_patch(other_mask, other_columns, other.metadata["crop_pixels"], x, y)
                if patch is not None and np.all(np.isfinite(patch) & (patch > 0)):
                    conflicts.append(point.name)
                    break
        if conflicts:
            pose.metadata["foot_mask_conflicts"] = conflicts


class MediaPipePoseBackend(_OnnxRuntimeSessionBackend):
    def __init__(self, manifest):
        spec = manifest.input
        expected_input = (
            spec.width == 256
            and spec.height == 256
            and spec.dtype == "float32"
            and spec.layout == "nhwc"
            and spec.color_order == "rgb"
            and spec.resize_mode == "stretch"
            and spec.pad_value == 0.0
            and np.isclose(spec.rescale_factor, 1 / 255, rtol=1e-9, atol=0)
            and spec.normalization.mean in ([], [0.0, 0.0, 0.0])
            and spec.normalization.std in ([], [1.0, 1.0, 1.0])
            and spec.tensor_name in ("", "input_1")
        )
        if manifest.artifact_format != "onnx" or not expected_input:
            raise ValueError(
                "Incompatible pose manifest: MediaPipe requires ONNX, float32 NHWC "
                "256x256 RGB, 1/255 rescaling, black square crop and no normalization"
            )
        if manifest.postprocess.output_name not in ("", "Identity"):
            raise ValueError("Incompatible pose manifest output: expected Identity")
        path = manifest.resolve_artifact_path()
        if not path.is_file():
            raise FileNotFoundError(
                f"Pose model missing: {path}. Install it on the selected processing server."
            )
        if manifest.sha256:
            with Path(path).open("rb") as handle:
                actual = hashlib.file_digest(handle, "sha256").hexdigest()
            if actual != manifest.sha256:
                raise ValueError("Pose model checksum mismatch. Reinstall the selected model.")
        try:
            super().__init__(manifest, task="pose", supported_postprocess={"mediapipe_pose_33"})
        except Exception as exc:
            raise ValueError(
                f"Pose model could not be opened. Verify the ONNX artifact and runtime: {exc}"
            ) from exc
        inputs = self._session.get_inputs()
        if (
            len(inputs) != 1
            or inputs[0].name != "input_1"
            or inputs[0].shape != [1, 256, 256, 3]
            or inputs[0].type != "tensor(float)"
        ):
            raise ValueError("Incompatible pose input: expected float32 NHWC [1,256,256,3]")
        outputs = {item.name: (item.shape, item.type) for item in self._session.get_outputs()}
        required = {"Identity": [1, 195], "Identity_1": [1, 1], "Identity_4": [1, 117]}
        if any(outputs.get(name) != (shape, "tensor(float)") for name, shape in required.items()):
            raise ValueError(
                "Incompatible pose outputs: expected the OpenCV Zoo MediaPipe 2023mar export"
            )
        self._has_person_mask = outputs.get("Identity_2") == ([1, 256, 256, 1], "tensor(float)")
        self._threshold = manifest.postprocess.confidence_threshold_default
        if self._threshold is None:
            self._threshold = 0.5

    def estimate_pose(self, frame, *, detections: list[DetectionObject] | None = None, neighbour_boxes=None):
        from ..pose_landmarks import PoseLandmark

        poses = []
        people = neighbour_boxes if neighbour_boxes is not None else [d.bbox01 for d in detections or [] if d.label == "person"]
        masks = []
        output_names = ["Identity", "Identity_1", "Identity_4"]
        if self._has_person_mask:
            output_names.append("Identity_2")
        for index, detection in enumerate(detections or []):
            if detection.label != "person":
                continue
            tensor, crop = prepare_person_crop(frame, detection.bbox01)
            height, width = np.asarray(frame).shape[:2]
            columns = (0, tensor.shape[2])
            if len(people) > 1:
                columns = _mask_neighbour_context(tensor, crop, detection.bbox01, people, height, width)
            outputs = self._session.run(
                output_names, {self._input_name: tensor}
            )
            score = float(outputs[1][0, 0])
            if not np.isfinite(score) or score < self._threshold:
                continue
            raw = np.asarray(outputs[0]).reshape(39, 5)[:33]
            relative = np.asarray(outputs[2]).reshape(39, 3)[:33]
            left, top, right, bottom = crop
            xy = raw[:, :2] / 256.0 * [right - left, bottom - top] + [left, top]
            xy /= [width - 1, height - 1]
            logits = raw[:, 3:5]
            visibility_presence = 1 / (1 + np.exp(-np.clip(logits, -80, 80)))
            # Clipping infinities must not turn missing evidence into a valid score.
            visibility_presence[~np.isfinite(logits)] = np.nan
            landmark_scores = visibility_presence.min(axis=1).tolist()
            # The square crop can include a neighbour. A confident torso outside
            # the requested person cannot inherit that person's detector identity.
            x1, y1, x2, y2 = detection.bbox01
            torso_centers = [
                xy[list(pair)].mean(axis=0)
                for pair in ((11, 12), (23, 24))
                if np.isfinite(visibility_presence[list(pair)]).all()
                and visibility_presence[list(pair)].min() >= self._threshold
            ]
            if any(not (x1 <= x <= x2 and y1 <= y <= y2) for x, y in torso_centers):
                continue
            keypoints = [
                (float(x), float(y), landmark_scores[i])
                for i, (x, y) in enumerate(xy)
            ]
            landmarks = [
                PoseLandmark(i, name, tuple(xy[i]), landmark_scores[i])
                for i, name in enumerate(MEDIAPIPE_NAMES)
            ]
            if "Identity_2" in output_names:
                masks.append((outputs[3][0, :, :, 0], columns))
            poses.append(
                PoseObject(
                    label="person",
                    score=score,
                    bbox01=detection.bbox01,
                    keypoints=keypoints,
                    model_id=self._manifest.model_id,
                    skeleton_id="mediapipe_pose_33",
                    landmarks=landmarks,
                    metadata={
                        "source_detection_index": detection.metadata.get(
                            "pose_detection_index", index
                        ),
                        **(
                            {"actor_subject_id": detection.metadata["actor_subject_id"]}
                            if isinstance(detection.metadata.get("actor_subject_id"), str)
                            and detection.metadata["actor_subject_id"]
                            else {}
                        ),
                        "crop_pixels": list(crop),
                        "visibility_scores": [
                            float(v) if np.isfinite(v) else None for v in visibility_presence[:, 0]
                        ],
                        "presence_scores": [
                            float(v) if np.isfinite(v) else None for v in visibility_presence[:, 1]
                        ],
                        "relative_landmarks_3d": {
                            "reference": "hip_center_camera_axes",
                            "units": "model_meters",
                            "axes": "x_right_y_down_z_away",
                            "provenance": "image_estimate",
                            "metric_calibrated": False,
                            "positions": [
                                p.tolist() if np.isfinite(p).all() else None for p in relative
                            ],
                    },
                },
            ))
        if masks:
            for pose, (mask, columns) in zip(poses, masks, strict=True):
                _mark_head_and_hand_background(pose, mask, columns, width, height)
        if len(masks) > 1:
            _mark_foot_mask_conflicts(poses, masks, width, height)
        return poses
