from __future__ import annotations

import math
from dataclasses import dataclass, replace
from typing import Any

from toposync.runtime.pipelines.execution import TransformOperatorRuntime
from toposync.runtime.pipelines.image_geometry import transformed_geometry
from toposync.runtime.pipelines.images import (
    MAIN_ARTIFACT_NAME,
    resolve_image_artifact_for_data,
)
from toposync.runtime.pipelines.runtime import Artifact, Lifecycle, Packet

from ...pipelines.schemas import VisionCropObjectsConfig
from ..artifact_helpers import (
    project_stream_bbox_to_crop,
    project_stream_bbox_to_warp,
    read_frame_crop_bbox01,
    read_frame_warp,
    uncrop_bbox01,
)
from ..contracts import normalize_bbox01


_Box = tuple[float, float, float, float]


@dataclass(frozen=True, slots=True)
class ObjectCropPlan:
    original: _Box
    selected: _Box
    source: str
    crop: _Box | None
    warp: dict[str, Any] | None
    bounds: tuple[int, int, int, int] | None


def plan_object_crop(
    packet: Packet, selected_name: str, image: Any, config: VisionCropObjectsConfig
) -> ObjectCropPlan | None:
    """Resolve the exact padded pixel bounds without copying pixels or applying masks."""
    annotation = _read_annotation_bbox01(
        packet, bbox_field=config.bbox_field, fallback_to_detections=config.fallback_to_detections
    )
    if annotation is None:
        return None
    original, source = annotation
    selected = original
    crop = read_frame_crop_bbox01(packet, selected_artifact_name=selected_name)
    if crop is not None:
        projected = project_stream_bbox_to_crop(selected, crop)
        if projected is None:
            return None
        selected = normalize_bbox01(projected)
        source += "|reproject:frame_crop"

    warp = read_frame_warp(packet, selected_artifact_name=selected_name, forward=True)
    if warp is not None:
        projected = project_stream_bbox_to_warp(selected, warp)
        if projected is None:
            return None
        selected = normalize_bbox01(projected)
        source += "|reproject:frame_warp"

    bounds = None
    if not config.preserve_scene:
        bounds = _object_crop_bounds(
            image=image, bbox01=selected, padding_ratio=config.padding_ratio,
            min_crop_size_px=config.min_crop_size_px,
        )
    return ObjectCropPlan(original, selected, source, crop, warp, bounds)


class VisionCropObjectsRuntime(TransformOperatorRuntime):
    def __init__(
        self,
        config: dict[str, Any],
        *,
        operator_id: str = "vision.crop_objects",
    ) -> None:
        self._config = VisionCropObjectsConfig.model_validate(config)
        self.input_requirement = self._config.model_copy()
        self._operator_id = str(operator_id or "").strip() or "vision.crop_objects"

    async def process_packet(self, packet: Packet, context) -> list[Packet]:  # noqa: ANN001, ARG002
        if packet.lifecycle == Lifecycle.CLOSE and not bool(self._config.crop_close_frames):
            return [self._close_without_crop(packet)]

        selected_name, image = resolve_image_artifact_for_data(
            packet,
            input_artifact_name=self._config.input_artifact_name,
        )
        if image is None or isinstance(image, (bytes, bytearray, memoryview)):
            return self._missing_crop(packet)

        plan = plan_object_crop(packet, selected_name, image, self._config)
        if plan is None or (not self._config.preserve_scene and plan.bounds is None):
            return self._missing_crop(packet)
        bbox01_input, bbox01_selected = plan.original, plan.selected
        bbox_source = plan.source
        crop_bbox01, frame_warp = plan.crop, plan.warp

        mask = None
        if self._config.use_segmentation and crop_bbox01 is None and frame_warp is None:
            mask = _subject_mask(packet, image)
        if mask is not None:
            import numpy as np
            image = np.concatenate((image[..., :3], np.where(mask[..., None], 255, 0).astype('uint8')), axis=2)
            image[~mask, :3] = 0

        cropped = (
            _crop_bbox01(image, plan.bounds)
            if plan.bounds is not None
            else (image, (0.0, 0.0, 1.0, 1.0))
        )
        if cropped is None:
            return self._missing_crop(packet)
        crop, pixel_bbox01 = cropped
        source = packet.artifacts[selected_name or MAIN_ARTIFACT_NAME]
        left = round(pixel_bbox01[0] * image.shape[1])
        top = round(pixel_bbox01[1] * image.shape[0])
        geometry = transformed_geometry(
            source, [[1, 0, -left], [0, 1, -top], [0, 0, 1]], crop.shape[1], crop.shape[0]
        )
        # Legacy rectangular crops use normalized edges. A perspective warp
        # cannot be represented by a single enclosing rectangle.
        if frame_warp is None and (crop_bbox01 is not None or not self._config.preserve_scene):
            total = uncrop_bbox01(pixel_bbox01, crop_bbox01) if crop_bbox01 else pixel_bbox01
            geometry["bbox01_total"] = list(total)
        subject_context = None
        subject = packet.payload.get("subject")
        if isinstance(subject, dict) and subject.get("id") and bbox_source.split("|")[0] == "payload:subject.bbox01":
            projected = project_stream_bbox_to_crop(bbox01_selected, pixel_bbox01)
            capture = packet.payload.get("capture_evidence")
            if projected is not None and isinstance(capture, dict):
                subject_context = {"subject_id": subject["id"], "bbox01": list(normalize_bbox01(projected)),
                                   "source_bbox01": list(bbox01_input),
                                   "capture_evidence": dict(capture)}

        output_artifact_name = self._config.output_artifact_name
        out = packet.with_artifact(
            Artifact(
                name=output_artifact_name,
                data=crop,
                private=source.private,
                mime_type="image/raw",
                metadata={
                    **geometry,
                    "source": self._operator_id,
                    "subject_context": subject_context,
                    "source_artifact_name": selected_name or MAIN_ARTIFACT_NAME,
                    "bbox01": list(pixel_bbox01),
                    "bbox01_original": list(bbox01_input),
                    "bbox01_selected": list(bbox01_selected),
                    "bbox_source": bbox_source,
                    "padding_ratio": float(self._config.padding_ratio),
                    "kind": "segmentation" if mask is not None else "rectangle",
                    "anchor": [max(0.0, min(1.0, ((bbox01_selected[0] + bbox01_selected[2]) / 2 - pixel_bbox01[0]) / max(1e-9, pixel_bbox01[2] - pixel_bbox01[0]))),
                               max(0.0, min(1.0, (bbox01_selected[3] - pixel_bbox01[1]) / max(1e-9, pixel_bbox01[3] - pixel_bbox01[1])))],
                    "members": list(((packet.payload.get("association") or {}).get("group") or {}).get("members", [])),
                },
            )
        )
        payload = dict(out.payload)
        if output_artifact_name == MAIN_ARTIFACT_NAME:
            shape = getattr(crop, "shape", None)
            if shape and len(shape) >= 2:
                try:
                    payload["frame_height"] = int(shape[0])
                    payload["frame_width"] = int(shape[1])
                except Exception:
                    pass
        return [replace(out, payload=payload)]

    def _missing_crop(self, packet: Packet) -> list[Packet]:
        if self._config.missing_policy == "drop":
            return []
        artifacts = dict(packet.artifacts)
        artifacts.pop(self._config.output_artifact_name, None)
        return [replace(packet, artifacts=artifacts)]

    def _close_without_crop(self, packet: Packet) -> Packet:
        return replace(packet, artifacts={})


def _subject_mask(packet, image):
    import numpy as np
    subject = packet.payload.get("subject") or {}
    capture = packet.payload.get("capture_evidence")
    if not capture or getattr(image, "ndim", 0) != 3:
        return None
    masks = []
    for instance in (packet.payload.get("vision") or {}).get("segmentations", []):
        if instance.get("actor_subject_id") != subject.get("id"):
            continue
        artifact = packet.artifacts.get(instance.get("mask_artifact_name"))
        if artifact is None or artifact.private or artifact.data is None or artifact.metadata.get("capture_evidence") != capture:
            continue
        mask = np.asarray(artifact.data)
        if mask.shape == image.shape[:2] and np.any(mask > 0):
            masks.append(mask > 0)
    return np.logical_or.reduce(masks) if masks else None


def _read_annotation_bbox01(
    packet: Packet,
    *,
    bbox_field: str,
    fallback_to_detections: bool = True,
) -> tuple[tuple[float, float, float, float], str] | None:
    field = str(bbox_field or "").strip()
    if field:
        bbox01 = _normalize_raw_bbox01(_deep_get(packet.payload, field))
        if bbox01 is not None:
            return bbox01, f"payload:{field}"

    if not fallback_to_detections:
        return None

    subject = packet.payload.get("subject")
    if isinstance(subject, dict):
        bbox01 = _normalize_raw_bbox01(subject.get("bbox01"))
        if bbox01 is not None:
            return bbox01, "payload:subject.bbox01"

    vision = packet.payload.get("vision")
    if isinstance(vision, dict):
        for key in ("tracks", "detections", "segmentations"):
            raw_items = vision.get(key)
            if not isinstance(raw_items, list):
                continue
            for index, raw_item in enumerate(raw_items):
                if not isinstance(raw_item, dict):
                    continue
                bbox01 = _normalize_raw_bbox01(raw_item.get("bbox01"))
                if bbox01 is not None:
                    return bbox01, f"payload:vision.{key}[{index}].bbox01"
    return None


def _deep_get(value: Any, path: str) -> Any:
    current = value
    for part in str(path or "").split("."):
        key = part.strip()
        if not key:
            return None
        if isinstance(current, dict):
            current = current.get(key)
            continue
        return None
    return current


def _normalize_raw_bbox01(raw: Any) -> tuple[float, float, float, float] | None:
    if not isinstance(raw, (list, tuple)) or len(raw) < 4:
        return None
    try:
        values = (float(raw[0]), float(raw[1]), float(raw[2]), float(raw[3]))
    except Exception:
        return None
    if not all(math.isfinite(value) for value in values):
        return None
    return normalize_bbox01(values)


def _expand_bbox01(
    bbox01: tuple[float, float, float, float],
    *,
    padding_ratio: float,
) -> tuple[float, float, float, float]:
    ratio = float(padding_ratio)
    if ratio <= 0.0:
        return bbox01
    x1, y1, x2, y2 = bbox01
    width = max(0.0, float(x2) - float(x1))
    height = max(0.0, float(y2) - float(y1))
    return normalize_bbox01(
        (
            x1 - (width * ratio),
            y1 - (height * ratio),
            x2 + (width * ratio),
            y2 + (height * ratio),
        )
    )


def _object_crop_bounds(
    *,
    image: Any,
    bbox01: tuple[float, float, float, float],
    padding_ratio: float,
    min_crop_size_px: int,
) -> tuple[int, int, int, int] | None:
    """Compute the actual crop extent before allocating pixels or ranking a subject."""
    shape = getattr(image, "shape", None)
    if not shape or len(shape) < 2:
        return None
    try:
        height = int(shape[0])
        width = int(shape[1])
    except Exception:
        return None
    if width <= 1 or height <= 1:
        return None

    x1, y1, x2, y2 = _expand_bbox01(bbox01, padding_ratio=padding_ratio)
    px1 = max(0, min(width - 1, int(float(x1) * width)))
    py1 = max(0, min(height - 1, int(float(y1) * height)))
    px2 = max(px1 + 1, min(width, int(math.ceil(float(x2) * width))))
    py2 = max(py1 + 1, min(height, int(math.ceil(float(y2) * height))))
    if (px2 - px1) < int(min_crop_size_px) or (py2 - py1) < int(min_crop_size_px):
        return None
    return px1, py1, px2, py2


def _crop_bbox01(
    image: Any, bounds: tuple[int, int, int, int]
) -> Any | None:
    px1, py1, px2, py2 = bounds
    height, width = image.shape[:2]
    try:
        crop = image[py1:py2, px1:px2]
    except Exception:
        return None
    pixel_bbox01 = (px1 / width, py1 / height, px2 / width, py2 / height)
    try:
        return crop.copy(), pixel_bbox01
    except Exception:
        return crop, pixel_bbox01
