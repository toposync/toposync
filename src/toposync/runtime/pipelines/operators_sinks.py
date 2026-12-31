from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
import time
import struct
import zlib
from collections import OrderedDict, deque
from copy import deepcopy
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from toposync.runtime.config_store import ConfigStore
from toposync.runtime.notifications.automatic_origin import automatic_rule_for_consumer, occurrence_digest
from toposync.runtime.notifications.occurrences import Scope, suppress_visit_notice

from .execution import PipelineRuntimeDependencies, SinkRuntime, TransformOperatorRuntime
from .images import (
    MAIN_ARTIFACT_NAME,
    add_stored_image_entry,
    normalize_artifact_name,
    resolve_image_artifact_for_reference,
)
from .operator_registry import OperatorRegistry
from .packet_contract import (
    get_media_descriptor,
    get_source_descriptor,
    resolve_media_dimensions,
    resolve_frame_freshness,
    resolve_media_ts,
    resolve_source_device_id,
    resolve_source_name,
    resolve_source_id,
)
from .runtime import Artifact, Lifecycle, Packet
from .spatial_history import SpatialHistory, world_observation
from .storage import (
    PipelineStorageLayerLimit,
    PipelineStorageLimits,
    PipelineStorageLowDiskError,
    PipelineStorageManager,
    build_storage_layer_key,
    normalize_layer_label,
)
from .telemetry import METRIC_STORE_IMAGE, capture_world
from .image_evidence import stored_image_evidence


_SAFE_COMPONENT_RE = re.compile(r"[^A-Za-z0-9_.-]+")
_TEMPLATE_RE = re.compile(r"\{\{\s*([A-Za-z0-9_.-]+)\s*\}\}")
_LEGACY_ACTIVE_DESCRIPTION_RE = re.compile(r"^(?:\d+\s+)?active(?:\s*-\s*.+)?$", re.IGNORECASE)
_GROUP_PRESENCE_IN_PROGRESS_RE = re.compile(
    r"^presence\s+in\s+progress(?:\s*-\s*.+)?$",
    re.IGNORECASE,
)

ImageStorageFormat = Literal["jpg", "png", "webp"]


def _safe_component(value: str | None, *, fallback: str = "unknown", max_len: int = 80) -> str:
    raw = str(value or "").strip()
    if not raw:
        raw = fallback
    cleaned = _SAFE_COMPONENT_RE.sub("_", raw).strip("._-")
    if not cleaned:
        cleaned = fallback
    return cleaned[:max_len]


def _resolve_files_dir(dependencies: PipelineRuntimeDependencies) -> Path:
    if dependencies.files_dir is not None:
        return Path(dependencies.files_dir)
    store = dependencies.config_store
    if isinstance(store, ConfigStore):
        return store.paths.files_dir
    raise RuntimeError(
        "files_dir is required (set PipelineRuntimeDependencies.files_dir or config_store)"
    )


def _resolve_logical_pipeline_name(context: Any) -> str:
    name = str(getattr(context, "pipeline_name", "") or "").strip()
    if not name:
        name = "pipeline"

    occurrences = getattr(context, "stats_node_occurrences", None)
    if isinstance(occurrences, tuple) and len(occurrences) == 1:
        first = occurrences[0]
        if isinstance(first, tuple) and len(first) >= 1:
            occ_name = str(first[0] or "").strip()
            if occ_name:
                return occ_name
    return name


def _resolve_logical_node_id(context: Any) -> str:
    node_id = str(getattr(context, "node_id", "") or "").strip()
    if node_id:
        return node_id

    occurrences = getattr(context, "stats_node_occurrences", None)
    if isinstance(occurrences, tuple) and len(occurrences) == 1:
        first = occurrences[0]
        if isinstance(first, tuple) and len(first) >= 2:
            occ_node = str(first[1] or "").strip()
            if occ_node:
                return occ_node
    return "store_images"


def _resolve_ts(packet: Packet, field: str) -> float:
    if field in {"frame_ts", "ts"}:
        return float(resolve_media_ts(packet))
    raw = packet.payload.get(field)
    try:
        value = float(raw)
    except Exception:
        value = 0.0
    if value and value == value:
        return value
    return float(packet.created_at)


def _as_finite_float(value: Any) -> float | None:
    try:
        parsed = float(value)
    except Exception:
        return None
    if not math.isfinite(parsed):
        return None
    return float(parsed)


def _positive_int_or_none(value: Any) -> int | None:
    try:
        parsed = int(value)
    except Exception:
        return None
    if parsed <= 0:
        return None
    return int(parsed)


def _resolve_image_confidence(packet: Packet, artifact: Artifact) -> float | None:
    meta = artifact.metadata if isinstance(artifact.metadata, dict) else {}
    for key in ("confidence", "best_score", "score"):
        parsed = _as_finite_float(meta.get(key))
        if parsed is not None and parsed >= 0.0:
            return float(parsed)

    subject = _resolve_subject(packet)
    parsed = _as_finite_float(subject.get("confidence"))
    if parsed is not None and parsed >= 0.0:
        return float(parsed)
    for annotation in _iter_vision_annotations(packet):
        parsed = _as_finite_float(annotation.get("score"))
        if parsed is not None and parsed >= 0.0:
            return float(parsed)
    return None


def _resolve_string(packet: Packet, field: str) -> str:
    if field == "camera_id":
        return resolve_source_device_id(packet)
    if field == "camera_name":
        return resolve_source_name(packet)
    value = str(packet.payload.get(field) or "").strip()
    if value:
        return value
    return str(packet.metadata.get(field) or "").strip()


def _resolve_subject(packet: Packet) -> dict[str, Any]:
    subject = packet.payload.get("subject")
    return dict(subject) if isinstance(subject, dict) else {}


def _resolve_subject_string(packet: Packet, field: str) -> str:
    subject = _resolve_subject(packet)
    value = str(subject.get(field) or "").strip()
    if value:
        return value
    return str(packet.metadata.get(f"subject_{field}") or "").strip()


def _iter_vision_annotations(packet: Packet) -> list[dict[str, Any]]:
    vision = packet.payload.get("vision")
    if not isinstance(vision, dict):
        return []
    annotations: list[dict[str, Any]] = []
    for key in ("tracks", "detections", "segmentations"):
        raw_items = vision.get(key)
        if not isinstance(raw_items, list):
            continue
        for raw_item in raw_items:
            if isinstance(raw_item, dict):
                annotations.append(raw_item)
    return annotations


def _resolve_payload_category(packet: Packet) -> str:
    subject = _resolve_subject(packet)
    value = str(subject.get("category") or "").strip()
    if value:
        return value
    for annotation in _iter_vision_annotations(packet):
        value = str(annotation.get("label") or "").strip()
        if value:
            return value
    return str(packet.metadata.get("subject_category") or "").strip()


def _resolve_packet_world_point(packet: Packet) -> dict[str, Any] | None:
    world, mapping = world_observation(packet)
    if not world:
        return None
    return {
        "x": world["x"],
        "z": world["z"],
        "composition_id": mapping.get("composition_id"),
        "area_label": world.get("area_label", packet.payload.get("area_label")),
    }


def _capture_matches_frame(packet: Packet, artifact: Artifact, frame_ts: float) -> bool:
    # A reused reference may predate this packet. A group center can also
    # include a member that hasn't been observed again in this frame.
    if artifact.data is None:
        return False
    geometry = artifact.metadata.get("image_geometry")
    evidence = packet.payload.get("capture_evidence")
    if isinstance(geometry, dict) and geometry.get("capture_evidence", evidence) != evidence:
        return False
    subject = _resolve_subject(packet)
    members = subject.get("members")
    if subject.get("type") == "group_event" and isinstance(members, list):
        for member in members:
            if not isinstance(member, dict) or member.get("active") is False:
                continue
            if member.get("frame_ts") not in (None, frame_ts):
                return False
            if member.get("capture_evidence") not in (None, evidence):
                return False
    return True


def _resolve_template_value(packet: Packet, key: str) -> Any:
    key = str(key or "").strip()
    if not key:
        return None
    if key.startswith("payload."):
        return _deep_get(packet.payload, key[len("payload.") :])
    if key.startswith("metadata."):
        return _deep_get(packet.metadata, key[len("metadata.") :])
    value = _deep_get(packet.payload, key)
    if value is not None:
        return value
    return _deep_get(packet.metadata, key)


def _deep_get(container: Any, dotted_key: str) -> Any:
    parts = [p for p in str(dotted_key or "").split(".") if p]
    cur: Any = container
    for part in parts:
        if not isinstance(cur, dict):
            return None
        if part not in cur:
            return None
        cur = cur.get(part)
    return cur


def _render_template(packet: Packet, template: str) -> str:
    raw = str(template or "")
    if not raw:
        return ""

    def _replace(match: re.Match[str]) -> str:
        value = _resolve_template_value(packet, match.group(1))
        if value is None:
            return ""
        try:
            return str(value)
        except Exception:
            return ""

    return _TEMPLATE_RE.sub(_replace, raw)


def _is_default_group_presence_description(value: str) -> bool:
    normalized = re.sub(r"\s+", " ", str(value or "").strip())
    if not normalized:
        return True
    return bool(
        _LEGACY_ACTIVE_DESCRIPTION_RE.match(normalized)
        or _GROUP_PRESENCE_IN_PROGRESS_RE.match(normalized)
    )


def _group_presence_description(packet: Packet, lifecycle: Lifecycle) -> str:
    camera = _resolve_string(packet, "camera_name")
    suffix = f" - {camera}" if camera else ""
    if lifecycle == Lifecycle.CLOSE:
        return f"Presence ended{suffix}"
    return f"Presence in progress{suffix}"


def _normalize_notify_description(
    packet: Packet,
    *,
    lifecycle: Lifecycle,
    subject_type: str,
    description: str,
) -> str:
    if subject_type.strip().lower() != "group_event":
        return description
    if not _is_default_group_presence_description(description):
        return description
    return _group_presence_description(packet, lifecycle)


def _image_ext_mime(fmt: ImageStorageFormat) -> tuple[str, str]:
    if fmt == "jpg":
        return ".jpg", "image/jpeg"
    if fmt == "webp":
        return ".webp", "image/webp"
    return ".png", "image/png"


def _sniff_encoded_image(blob: bytes) -> tuple[str, str] | None:
    if blob.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png", "image/png"
    if blob.startswith(b"\xff\xd8\xff"):
        return ".jpg", "image/jpeg"
    if len(blob) >= 12 and blob[:4] == b"RIFF" and blob[8:12] == b"WEBP":
        return ".webp", "image/webp"
    return None


def _pil_image_from_array(image: Any) -> Any:
    try:
        from PIL import Image  # type: ignore
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError("JPG/WebP encoding requires Pillow (pip install pillow)") from exc

    if isinstance(image, Image.Image):
        return image

    try:
        import numpy as np  # type: ignore
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError("JPG/WebP encoding requires numpy") from exc

    arr = np.asarray(image)
    if arr.dtype != np.uint8:
        arr = arr.astype(np.uint8, copy=False)
    if arr.ndim == 2:
        return Image.fromarray(np.ascontiguousarray(arr))
    if arr.ndim != 3 or arr.shape[2] not in (3, 4):
        raise ValueError("Unsupported image shape for JPG/WebP encoding")
    mode, raw_mode = ("RGB", "BGR") if arr.shape[2] == 3 else ("RGBA", "BGRA")
    return Image.frombytes(mode, (arr.shape[1], arr.shape[0]), arr.tobytes(), "raw", raw_mode)


def _encode_image_bytes(
    image: Any, *, fmt: ImageStorageFormat, jpeg_quality: int
) -> tuple[bytes, str, str]:
    ext, mime = _image_ext_mime(fmt)

    if isinstance(image, (bytes, bytearray, memoryview)):
        blob = bytes(image)
        sniffed = _sniff_encoded_image(blob)
        if sniffed is not None:
            return blob, sniffed[0], sniffed[1]
        return blob, ext, mime

    if fmt == "png":
        return _encode_png(image), ".png", "image/png"

    import io

    im = _pil_image_from_array(image)
    buf = io.BytesIO()
    quality = int(max(1, min(100, jpeg_quality)))
    if fmt == "jpg":
        if im.mode not in {"L", "RGB"}:
            im = im.convert("RGB")
        im.save(buf, format="JPEG", quality=quality)
        return buf.getvalue(), ".jpg", "image/jpeg"

    try:
        from PIL import features  # type: ignore
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError("WebP encoding requires Pillow with WebP support") from exc
    if not features.check("webp"):
        raise RuntimeError("WebP encoding requires Pillow with WebP support")

    im.save(buf, format="WEBP", quality=quality, method=4)
    return buf.getvalue(), ".webp", "image/webp"


def _encode_stored_image(
    image: Any, *, fmt: ImageStorageFormat, jpeg_quality: int
) -> tuple[bytes, str, str, int | None, int | None]:
    """Take the crop's display size while encoding, never the source packet's frame size."""
    encoded = _encode_image_bytes(image, fmt=fmt, jpeg_quality=jpeg_quality)
    if not isinstance(image, (bytes, bytearray, memoryview)):
        shape = getattr(image, "shape", ())
        if len(shape) >= 2:
            return *encoded, int(shape[1]), int(shape[0])

    # Pre-encoded artifacts keep their original bytes, including EXIF orientation.
    # Probe only the in-memory header, on the same worker that stored the image.
    try:
        from io import BytesIO
        from PIL import Image

        with Image.open(BytesIO(encoded[0]), formats=("JPEG", "PNG", "WEBP")) as stored:
            width, height = stored.size
            if "exif" in stored.info and stored.getexif().get(274) in (5, 6, 7, 8):
                width, height = height, width
            return *encoded, width, height
    except Exception:  # A missing codec or unreadable header must not block storage.
        return *encoded, None, None


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    chunk = tag + data
    crc = zlib.crc32(chunk) & 0xFFFFFFFF
    return struct.pack("!I", len(data)) + chunk + struct.pack("!I", crc)


def _encode_png(image: Any) -> bytes:
    try:
        import numpy as np  # type: ignore
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError("PNG encoding requires numpy") from exc

    arr = np.asarray(image)
    if arr.dtype != np.uint8:
        arr = arr.astype(np.uint8, copy=False)
    if arr.ndim == 2:
        height, width = int(arr.shape[0]), int(arr.shape[1])
        color_type = 0
    elif arr.ndim == 3 and int(arr.shape[2]) in {3, 4}:
        height, width = int(arr.shape[0]), int(arr.shape[1])
        channels = int(arr.shape[2])
        color_type = 2 if channels == 3 else 6
        # OpenCV uses BGR/BGRA; PNG expects RGB/RGBA.
        if channels == 3:
            arr = arr[..., ::-1]
        else:
            arr = arr[..., [2, 1, 0, 3]]
    else:
        raise ValueError("Unsupported image shape for PNG encoding")

    if height < 1 or width < 1:
        raise ValueError("Invalid image dimensions")

    arr = np.ascontiguousarray(arr)
    raw = bytearray()
    if arr.ndim == 2:
        for y in range(height):
            raw.append(0)
            raw.extend(arr[y].tobytes())
    else:
        for y in range(height):
            raw.append(0)
            raw.extend(arr[y].reshape(-1).tobytes())

    compressed = zlib.compress(bytes(raw), level=6)
    header = b"\x89PNG\r\n\x1a\n"
    ihdr = struct.pack("!IIBBBBB", width, height, 8, color_type, 0, 0, 0)
    return (
        header
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", compressed)
        + _png_chunk(b"IEND", b"")
    )


def _sanitize_for_json(value: Any, *, max_depth: int = 4) -> Any:
    if max_depth <= 0:
        return None
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return None
    if isinstance(value, (list, tuple)):
        return [_sanitize_for_json(item, max_depth=max_depth - 1) for item in value[:64]]
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in list(value.items())[:128]:
            key = str(k)
            out[key] = _sanitize_for_json(v, max_depth=max_depth - 1)
        return out
    if hasattr(value, "shape") and hasattr(value, "dtype"):
        return None
    return str(value)


async def _write_bytes(path: Path, blob: bytes, *, overwrite: bool) -> None:
    def _sync() -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and not overwrite:
            return
        path.write_bytes(blob)

    await asyncio.to_thread(_sync)


class NotificationPreviewConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    input_artifact_name: str = MAIN_ARTIFACT_NAME


class NotificationPreviewRuntime(TransformOperatorRuntime):
    def __init__(self, config: dict[str, Any]) -> None:
        self.name = normalize_artifact_name(NotificationPreviewConfig.model_validate(config).input_artifact_name)

    async def process_packet(self, packet: Packet, context) -> list[Packet]:  # noqa: ANN001
        from .notification_image import compact_notification_preview

        return [await context.run_blocking(compact_notification_preview, packet, self.name)]


class StoreImagesConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    input_artifact_name: str = ""
    layer_label: str = ""
    min_frame_width: int = Field(
        default=0,
        ge=0,
        le=16384,
        description="Optional minimum payload.frame_width required to store images. 0 disables the check.",
    )
    min_frame_height: int = Field(
        default=0,
        ge=0,
        le=16384,
        description="Optional minimum payload.frame_height required to store images. 0 disables the check.",
    )
    format: ImageStorageFormat = "webp"
    jpeg_quality: int = Field(default=85, ge=1, le=100)
    drop_data_after_store: bool = True
    max_bytes_per_layer: int = Field(default=0, ge=0)
    max_files_per_layer: int = Field(default=0, ge=0)

    @model_validator(mode="before")
    @classmethod
    def _normalize_fields(cls, values: Any) -> Any:
        if isinstance(values, dict):
            values = dict(values)
            fmt = str(values.get("format", "") or "").strip().lower()
            if fmt == "jpeg":
                values["format"] = "jpg"
        return values

    @field_validator("input_artifact_name", "layer_label")
    @classmethod
    def _trim_text(cls, value: str) -> str:
        return str(value or "").strip()


def _visit_control(packet: Packet, subject: dict) -> bool:
    """A coverage change carries no new observation, even if a frame was retained upstream."""
    if "visit_update_sequence" not in subject:
        return False
    activity = packet.payload.get("entity_activity")
    return subject.get("observation_state") == "interrupted" or (
        isinstance(activity, dict) and activity.get("reason") == "origins_changed"
    )


class StoreImagesRuntime(TransformOperatorRuntime):
    def __init__(self, config: dict[str, Any], dependencies: PipelineRuntimeDependencies) -> None:
        self._config = StoreImagesConfig.model_validate(config)
        self._dependencies = dependencies
        self._fallback_storage_manager: PipelineStorageManager | None = None

    async def process_packet(self, packet: Packet, context) -> list[Packet]:  # noqa: ANN001
        subject = _resolve_subject(packet)
        if _visit_control(packet, subject):
            return [packet]
        min_width = int(self._config.min_frame_width)
        min_height = int(self._config.min_frame_height)
        if min_width > 0 or min_height > 0:
            width_value, height_value = resolve_media_dimensions(packet)
            width = int(width_value or 0)
            height = int(height_value or 0)
            if (min_width > 0 and width < min_width) or (min_height > 0 and height < min_height):
                return [packet]

        files_dir = _resolve_files_dir(self._dependencies)

        pipeline_name = _resolve_logical_pipeline_name(context)
        node_id = _resolve_logical_node_id(context)
        camera_id = _resolve_string(packet, "camera_id") or "no_camera"
        subject_id = str(subject.get("id") or "").strip() or _resolve_subject_string(packet, "id")
        subject_type = str(subject.get("type") or "").strip() or _resolve_subject_string(packet, "type")
        subject_lifecycle = (
            str(subject.get("lifecycle") or "").strip()
            or _resolve_subject_string(packet, "lifecycle")
            or packet.lifecycle.value
        )
        event_id = _resolve_string(packet, "event_id")
        event_code = _resolve_string(packet, "event_code")
        group_event_id = _resolve_string(packet, "group_event_id")
        group_event_code = _resolve_string(packet, "group_event_code")
        tracking_id = _resolve_string(packet, "tracking_id")
        token = (
            subject_id
            or event_id
            or _resolve_string(packet, "correlation_id")
            or packet.stream_id
        )
        category = _resolve_payload_category(packet)

        ts = _resolve_ts(packet, "frame_ts")
        ts_ms = int(max(0.0, float(ts)) * 1000)
        record_marker = getattr(context, "record_telemetry_image_marker", None)

        artifact_name = normalize_artifact_name(self._config.input_artifact_name)
        artifact = packet.artifacts.get(artifact_name)
        if artifact is not None and artifact.private:
            return [packet]
        if artifact is not None:
            rel: str | None = str(artifact.reference) if artifact.reference else None
            mime: str | None = str(artifact.mime_type) if artifact.mime_type else None
            layer_label = normalize_layer_label(
                self._config.layer_label,
                artifact_name=artifact_name,
            )
            stored_size_bytes: int | None = None
            image_width = image_height = None

            should_write = bool(artifact.data is not None)
            if should_write:
                blob, ext, mime, image_width, image_height = await context.run_blocking(
                    _encode_stored_image,
                    artifact.data,
                    fmt=self._config.format,
                    jpeg_quality=int(self._config.jpeg_quality),
                )
                parts: list[str] = [str(ts_ms)]
                if camera_id:
                    parts.append(_safe_component(camera_id, max_len=40))
                if category:
                    parts.append(_safe_component(category, max_len=32))
                parts.append(_safe_component(artifact_name, max_len=32))
                if subject_type:
                    parts.append(_safe_component(subject_type, max_len=32))
                if subject_lifecycle:
                    parts.append(_safe_component(subject_lifecycle, max_len=32))
                if token:
                    parts.append(_safe_component(token, max_len=80))
                parts.append(_safe_component(packet.packet_id[:8], max_len=16))
                filename_hint = "__".join(parts)
                manager = self._storage_manager(files_dir)
                layer_key = build_storage_layer_key(
                    node_id=node_id,
                    layer_label=layer_label,
                    artifact_name=artifact_name,
                )
                limits = self._storage_limits_for_context(
                    context,
                    pipeline_name=pipeline_name,
                    layer_key=layer_key,
                )
                try:
                    stored = await context.run_blocking(
                        manager.store_blob,
                        pipeline_name=pipeline_name,
                        node_id=node_id,
                        artifact_name=artifact_name,
                        layer_label=layer_label,
                        filename_hint=filename_hint,
                        ext=ext,
                        mime_type=mime or "",
                        blob=blob,
                        frame_ts=ts,
                        limits=limits,
                        image_evidence=stored_image_evidence(packet, artifact),
                        concurrency_key="core.store_images.storage",
                    )
                except PipelineStorageLowDiskError as exc:
                    context.metrics.error_count += 1
                    context.logger.warning(
                        "Store Images skipped packet for pipeline=%s node=%s: %s",
                        pipeline_name,
                        node_id,
                        exc,
                    )
                    return [packet]
                except Exception as exc:  # noqa: BLE001
                    context.metrics.error_count += 1
                    context.logger.warning(
                        "Store Images failed for pipeline=%s node=%s: %s",
                        pipeline_name,
                        node_id,
                        exc,
                    )
                    return [packet]
                rel = stored.rel_path
                stored_size_bytes = int(stored.size_bytes)
                if stored.deleted_rel_paths:
                    self._remove_deleted_telemetry_markers(
                        pipeline_name=pipeline_name,
                        rel_paths=stored.deleted_rel_paths,
                    )

                meta = dict(artifact.metadata)
                meta["stored_rel_path"] = rel
                meta["stored_ts_ms"] = ts_ms
                meta.pop("published_at_ms", None)
                if resolve_frame_freshness(packet).age_seconds is not None:
                    meta["published_at_ms"] = float(packet.payload["capture_evidence"]["published_at"]) * 1000
                meta["stored_size_bytes"] = stored_size_bytes
                meta["storage_layer"] = stored.layer_label
                if subject_id:
                    meta["subject_id"] = subject_id
                if subject_type:
                    meta["subject_type"] = subject_type
                if subject_lifecycle:
                    meta["subject_lifecycle"] = subject_lifecycle
                if group_event_id:
                    meta["group_event_id"] = group_event_id
                if group_event_code:
                    meta["group_event_code"] = group_event_code
                member_event_ids = packet.payload.get("member_event_ids")
                if isinstance(member_event_ids, list):
                    meta["member_event_ids"] = [str(item) for item in member_event_ids]
                packet = packet.with_artifact(
                    Artifact(
                        name=artifact.name,
                        data=None if bool(self._config.drop_data_after_store) else artifact.data,
                        reference=rel,
                        mime_type=mime,
                        metadata=meta,
                    ),
                )

            if rel:
                stored_artifact = packet.artifacts.get(artifact_name) or artifact
                confidence = _resolve_image_confidence(packet, stored_artifact)
                frame_matches = _capture_matches_frame(packet, artifact, ts)
                world = capture_world(_resolve_packet_world_point(packet)) if frame_matches else None
                origin = camera_id if camera_id != "no_camera" else None
                packet = add_stored_image_entry(
                    packet,
                    key=artifact_name,
                    artifact=stored_artifact,
                    rel_path=rel,
                    stored_ts_ms=ts_ms,
                    confidence=confidence,
                    camera_id=origin if should_write else None,
                    world=world,
                    frame_matches=frame_matches,
                )
                if callable(record_marker):
                    try:
                        record_marker(
                            METRIC_STORE_IMAGE,
                            rel_path=rel,
                            ts_s=ts,
                            image_key=artifact_name,
                            confidence=confidence,
                            layer_label=layer_label,
                            size_bytes=stored_size_bytes,
                            image_width=image_width,
                            image_height=image_height,
                            event_id=event_id,
                            event_code=event_code,
                            tracking_id=tracking_id,
                            camera_id=origin,
                            world=world,
                            capture_evidence=packet.payload.get("capture_evidence"),
                        )
                    except Exception:
                        pass

        return [packet]

    def _storage_manager(self, files_dir: Path) -> PipelineStorageManager:
        manager = getattr(self._dependencies, "pipeline_storage_manager", None)
        if isinstance(manager, PipelineStorageManager):
            return manager
        if self._fallback_storage_manager is None:
            data_dir = files_dir.parent
            store = self._dependencies.config_store
            if isinstance(store, ConfigStore):
                data_dir = store.paths.data_dir
            self._fallback_storage_manager = PipelineStorageManager(
                data_dir=data_dir,
                files_dir=files_dir,
            )
        return self._fallback_storage_manager

    def _storage_limits_for_context(
        self,
        context,  # noqa: ANN001
        *,
        pipeline_name: str,
        layer_key: str,
    ) -> PipelineStorageLimits:
        manager = self._storage_manager(_resolve_files_dir(self._dependencies))
        raw_limits: dict[str, Any] = {}
        getter = getattr(context, "graph_limits_for_pipeline", None)
        if callable(getter):
            try:
                raw = getter(pipeline_name)
                if isinstance(raw, dict):
                    raw_limits = raw
            except Exception:
                raw_limits = {}
        pipeline_limit = _positive_int_or_none(raw_limits.get("storage_max_bytes"))
        if pipeline_limit is None:
            pipeline_limit = int(manager.settings.default_max_bytes_per_pipeline)
        layer_limit = PipelineStorageLayerLimit(
            max_bytes=_positive_int_or_none(self._config.max_bytes_per_layer),
            max_files=_positive_int_or_none(self._config.max_files_per_layer),
        )
        return PipelineStorageLimits(
            max_bytes_per_pipeline=pipeline_limit,
            cleanup_target_ratio=float(manager.settings.cleanup_target_ratio),
            min_free_bytes=int(manager.settings.min_free_bytes),
            layer_limits={layer_key: layer_limit},
        )

    def _remove_deleted_telemetry_markers(
        self,
        *,
        pipeline_name: str,
        rel_paths: tuple[str, ...],
    ) -> None:
        store = getattr(self._dependencies, "pipeline_telemetry_store", None)
        remove = getattr(store, "remove_image_markers_by_rel_paths", None)
        if not callable(remove):
            return
        try:
            remove(pipeline_name, rel_paths)
        except Exception:
            return


class NotifyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    notification_type: str = "pipelines.event"
    title: str = "{{subject.category}} detected"
    description: str = ""
    priority: Literal["silent", "low", "medium", "high"] = "medium"
    realtime: bool = True
    include_ephemeral_image: bool = Field(
        default=False,
        description=(
            "Opt-in current packet image delivered only to selected live notification streams, "
            "never persisted. Requires realtime; publication lifetime 750 ms, at most 256 KiB "
            "encoded and 2097152 pixels. Missing, transformed or stale images are omitted."
        ),
    )
    update_interval_seconds: float = Field(default=1.0, ge=0.0, le=60.0)
    input_artifact_name: str = ""
    stored_image_policy: Literal["legacy", "latest_for_input"] = Field(
        default="legacy",
        description="Use the latest stored image of the configured input only, or use legacy confidence on close.",
    )
    dedupe_key_template: str = "{{subject.id}}"
    localized_text_path: str | None = Field(default=None, min_length=1, max_length=256,
        pattern=r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$",
        description="Optional packet payload path containing localized notification titles and descriptions.")
    include_payload_paths: list[str] = Field(
        default_factory=list,
        max_length=16,
        description=(
            "Opt-in payload paths copied into notification data, preserving nesting. "
            "At most 16 paths of 256 characters; identifier tokens separated by dots, no wildcards. "
            "Projection and diagnostics are bounded to depth 16, 8192 JSON nodes and 128 KiB. "
            "Missing or invalid paths are omitted and reported in payload.data_projection. "
            "No image pixels are stored. Empty preserves legacy notification behavior."
        ),
    )

    historical_evidence_paths: list[str] = Field(default_factory=list, max_length=16,
        description="Retain the latest non-null value per selected path within this occurrence, separately from current data. Uses the same bounded projection as include_payload_paths.")

    @field_validator("include_payload_paths", "historical_evidence_paths")
    @classmethod
    def _validate_payload_paths(cls, paths: list[str]) -> list[str]:
        for path in paths:
            if (
                len(path) > 256
                or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*", path)
                is None
            ):
                raise ValueError("Payload paths must contain simple identifiers separated by dots")
        return list(dict.fromkeys(paths))
    dedupe_by_occurrence: bool = False
    suppress_initial_inventory: bool = False
    visit_scope: Scope | None = Field(
        default=None,
        description="Complete consumer authorization scope for a mapped multi-source visit.",
    )

    @field_validator(
        "notification_type", "title", "description", "input_artifact_name", "dedupe_key_template"
    )
    @classmethod
    def _trim_fields(cls, value: str) -> str:
        return str(value or "").strip()

    @model_validator(mode="after")
    def _require_realtime_image(self):
        if self.include_ephemeral_image and not self.realtime:
            raise ValueError("Ephemeral images require realtime notifications")
        return self


_NOTIFY_PRIORITIES = {"silent", "low", "medium", "high"}


def _copy_notification_projection(value: Any) -> Any:
    """Copy strict JSON atomically; never truncate coordinates or stringify objects.

    The root has depth zero. Dictionary keys count as nodes, and the byte budget
    is the compact ASCII-escaped JSON representation (including punctuation).
    """
    nodes = 0
    size = 0

    def charge(byte_count: int, node_count: int = 0) -> None:
        nonlocal nodes, size
        nodes += node_count
        size += byte_count
        if nodes > 8192:
            raise ValueError("node_limit")
        if size > 128 * 1024:
            raise ValueError("byte_limit")

    def scalar_size(item: Any) -> int:
        if isinstance(item, str) and len(item) > 128 * 1024:
            raise ValueError("byte_limit")
        if type(item) is int and item.bit_length() > 128 * 1024 * 4:
            raise ValueError("byte_limit")
        try:
            return len(json.dumps(item, ensure_ascii=True, allow_nan=False, separators=(",", ":")))
        except (ValueError, OverflowError):
            raise ValueError("invalid_json") from None

    def visit(item: Any, depth: int) -> Any:
        if depth > 16:
            raise ValueError("depth_limit")
        charge(0, 1)
        if item is None or type(item) in (str, bool, int, float):
            if type(item) is float and not math.isfinite(item):
                raise ValueError("non_finite_number")
            charge(scalar_size(item))
            return item
        if type(item) is list:
            if len(item) > 8192:
                raise ValueError("node_limit")
            charge(2 + max(0, len(item) - 1))
            return [visit(child, depth + 1) for child in item]
        if type(item) is dict:
            if len(item) > 8192:
                raise ValueError("node_limit")
            charge(2 + max(0, len(item) - 1))
            result = {}
            for key, child in item.items():
                if type(key) is not str:
                    raise ValueError("non_string_key")
                charge(scalar_size(key) + 1, 1)
                result[key] = visit(child, depth + 1)
            return result
        raise ValueError("unsupported_value_type")

    return visit(value, 0)


def _set_notification_path(target: dict, path: str, value: Any) -> None:
    current = target
    parts = path.split(".")
    for part in parts[:-1]:
        child = current.get(part)
        current[part] = dict(child) if isinstance(child, dict) else {}
        current = current[part]
    current[parts[-1]] = value


def _project_notification_payload(payload: dict, paths: list[str]) -> tuple[dict, dict]:
    # Initialize all diagnostics first so their space is reserved in every
    # cumulative budget check. A failed path contributes no partial subtree.
    statuses = {path: {"status": "unavailable", "reason": "missing_path"} for path in paths}
    selected: dict[str, Any] = {}
    for path in paths:
        value = payload
        for token in path.split("."):
            if not isinstance(value, dict) or token not in value:
                break
            value = value[token]
        else:
            candidate = dict(selected)
            _set_notification_path(candidate, path, value)
            try:
                # Unavailable diagnostics are longer than ready diagnostics;
                # reserve the largest reason before accepting another path.
                budget_statuses = {
                    key: {"status": "unavailable", "reason": "unsupported_value_type"}
                    for key in paths
                }
                copied = _copy_notification_projection(
                    {
                        "data": candidate,
                        "data_projection": {"status": "unavailable", "paths": budget_statuses},
                    }
                )
            except ValueError as error:
                statuses[path] = {"status": "unavailable", "reason": str(error)}
            else:
                selected = copied["data"]
                statuses[path] = {"status": "ready"}
    ready = sum(value["status"] == "ready" for value in statuses.values())
    status = "ready" if ready == len(paths) else "partial" if ready else "unavailable"
    return selected, {"status": status, "paths": statuses}


def _merge_notification_projection(data: dict, selected: dict, paths: list[str]) -> dict:
    # Explicitly selected paths replace legacy sanitized values, even when
    # unavailable. Otherwise a truncated legacy value could masquerade as valid.
    for path in paths:
        current = data
        parts = path.split(".")
        for part in parts[:-1]:
            current = current.get(part)
            if not isinstance(current, dict):
                break
        else:
            current.pop(parts[-1], None)

    def merge(target: dict, source: dict) -> None:
        for key, value in source.items():
            if isinstance(value, dict) and isinstance(target.get(key), dict):
                merge(target[key], value)
            else:
                target[key] = value

    merge(data, selected)
    return data


def _resolve_notify_priority(packet: Packet, default: str) -> str:
    for source in (packet.payload, packet.metadata):
        raw = source.get("priority")
        normalized = str(raw or "").strip().lower()
        if normalized in _NOTIFY_PRIORITIES:
            return normalized
    fallback = str(default or "").strip().lower()
    return fallback if fallback in _NOTIFY_PRIORITIES else "medium"


@dataclass(slots=True)
class _NotifyState:
    started_ts: float
    last_ts: float
    time_basis: str
    clock_scope: tuple[Any, ...]
    store_dedupe_key: str
    duration_valid: bool = True
    visit_update_sequence: int = 0
    observation_state: str | None = None
    active_origins: tuple[tuple[str, str], ...] = ()
    visit_duration: float | None = None
    had_gap: bool = False
    notification_occurrence_id: str | None = None
    pending_close: dict[str, Any] | None = None
    last_projection: dict[str, Any] = field(default_factory=dict)
    last_emit_monotonic: float = 0.0
    last_signature: str = ""
    last_title: str = ""
    last_description: str = ""
    last_image_path: str | None = None
    last_priority: str = "medium"
    revision: int = 0
    trail: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=512))
    stored_images: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    historical_evidence: dict[str, Any] = field(default_factory=dict)
    spatial_status: dict[str, Any] = field(default_factory=dict)
    mapping_gap: bool = False
    access_scope: dict[str, Any] = field(default_factory=lambda: {"camera_ids": [], "area_ids": [], "complete": True})
    spatial_history: SpatialHistory = field(default_factory=SpatialHistory)

    def public_scope(self) -> dict[str, Any]:
        return {
            **self.access_scope,
            "camera_ids": list(self.access_scope["camera_ids"]),
            "area_ids": list(self.access_scope["area_ids"]),
            "complete": self.access_scope["complete"] and bool(self.access_scope["camera_ids"]),
        }

    def observe_visit(self, subject: dict, activity: dict | None, *, control: bool) -> bool:
        """Coverage transitions bypass the ordinary update interval."""
        previous = (self.observation_state, self.active_origins, self.had_gap)
        self.observation_state = subject["observation_state"]
        if activity:
            self.active_origins = tuple(tuple(pair) for pair in activity.get("active_origins", []))
        if self.observation_state == "interrupted" or (not self.had_gap and subject.get("gap") is True):
            self.mapping_gap = self.had_gap = True
            self.spatial_history.ingest({
                "version": 1, "trails": [{"subject_id": subject["id"], "gap": True}],
            })
        duration = subject.get("duration_seconds")
        if not control and type(duration) in (int, float) and math.isfinite(duration) and duration >= 0:
            self.visit_duration = float(duration)
        return control or previous != (self.observation_state, self.active_origins, self.had_gap)

    def event(self) -> dict[str, Any]:
        duration = self.last_ts - self.started_ts
        status = "observed" if math.isfinite(duration) else "invalid_interval"
        if self.observation_state is not None:
            if self.had_gap:
                status = "interrupted"
            elif self.visit_duration is not None:
                duration = self.visit_duration
        if not self.duration_valid:
            status = "clock_changed"
        return {
            "started_ts": self.started_ts,
            "ts": self.last_ts,
            "duration_seconds": max(0.0, duration) if status == "observed" else None,
            "time_basis": self.time_basis,
            "duration_status": status,
            **({"observation_state": self.observation_state, "gap": self.had_gap}
               if self.observation_state is not None else {}),
        }


def _notify_media_time(packet: Packet) -> float | None:
    # Unlike resolve_media_ts, retain whether a timestamp is actually supplied.
    for raw in (get_media_descriptor(packet).get("ts"), packet.payload.get("frame_ts"), packet.payload.get("ts")):
        if not isinstance(raw, bool) and raw is not None:
            value = _as_finite_float(raw)
            if value is not None:
                return value
    return None


def _notify_clock_scope(packet: Packet, subject: dict, visit_scope: Scope | None) -> tuple[Any, ...]:
    capture = packet.payload.get("capture_evidence")
    capture = capture if isinstance(capture, dict) else {}
    stream = packet.stream_id
    domain = get_source_descriptor(packet).get("clock_domain")
    if "visit_update_sequence" in subject:
        # A projected result may carry the validated clock only on its observation.
        observation = packet.payload.get("activity_observation")
        if not domain and isinstance(observation, dict):
            domain = observation.get("clock_domain")
        if isinstance(domain, str) and domain:
            return (subject["id"], domain, None, None)
        if visit_scope and len(visit_scope.camera_ids) > 1:
            stream = _resolve_string(packet, "camera_id")
    return (stream, domain, capture.get("capture_instance"), capture.get("generation"))


def _visit_in_scope(packet: Packet, scope: Scope | None) -> bool:
    """A producer cannot select or shrink the set of cameras needed to read the notice."""
    activity = packet.payload.get("entity_activity")
    if scope is None:
        return activity is None
    camera, area = _resolve_string(packet, "camera_id"), _resolve_string(packet, "area_id")
    if (camera not in scope.camera_ids or packet.payload.get("camera_id", camera) != camera
            or (area and area not in scope.area_ids)):
        return False
    if activity is None:
        return len(scope.camera_ids) == 1
    if (not isinstance(activity, dict) or not scope.association_scope
            or activity.get("scope") != scope.association_scope):
        return False
    for name in ("origins", "active_origins"):
        origins = activity.get(name, [])
        if not isinstance(origins, (list, tuple)) or len(origins) > 128:
            return False
        if any(not isinstance(origin, (list, tuple)) or len(origin) != 2
               or not isinstance(origin[1], str) or not 0 < len(origin[1]) <= 256
               or origin[0] not in scope.camera_ids for origin in origins):
            return False
    return True


class NotifyRuntime(SinkRuntime):
    def __init__(self, config: dict[str, Any], dependencies: PipelineRuntimeDependencies) -> None:
        self._config = NotifyConfig.model_validate(config)
        self._dependencies = dependencies
        self._state: OrderedDict[str, _NotifyState] = OrderedDict()
        self._shutting_down = False

    async def process_packet(self, packet: Packet, context) -> list[Packet]:  # noqa: ANN001
        if self._shutting_down:
            return []
        upsert = getattr(self._dependencies, "notifications_upsert", None)
        if not callable(upsert):
            raise RuntimeError(
                "core.notify requires PipelineRuntimeDependencies.notifications_upsert"
            )

        subject = _resolve_subject(packet)
        sequence = subject.get("visit_update_sequence")
        visit = "visit_update_sequence" in subject
        activity = packet.payload.get("entity_activity")
        control = _visit_control(packet, subject)
        if self._config.visit_scope is not None and not visit:
            return []
        if visit and (
            type(sequence) is not int or sequence < 1
            or not isinstance(subject.get("id"), str) or not 0 < len(subject["id"]) <= 512
            or subject.get("type") != "event"
            or subject.get("observation_state") not in ("observing", "interrupted")
            or not _visit_in_scope(packet, self._config.visit_scope)
            or suppress_visit_notice(
                reason=activity.get("reason", "") if activity else "",
                continuity_uncertain=subject.get("continuity_uncertain") is True,
                initial_inventory=subject.get("initial_inventory") is True,
                suppress_initial_inventory=self._config.suppress_initial_inventory,
            )
        ):
            return []
        logical_dedupe_key = subject["id"] if visit else self._dedupe_key(packet, context)
        occurrence_id = self._occurrence_id(packet, context, logical_dedupe_key)
        dedupe_key = occurrence_id or logical_dedupe_key
        state = self._state.get(dedupe_key)
        if visit and (
            (state is None and (packet.lifecycle != Lifecycle.OPEN or control))
            or (state is not None and (packet.lifecycle == Lifecycle.OPEN or sequence <= state.visit_update_sequence))
        ):
            return []
        demand_id = packet.metadata.get("notification_demand_id")
        if visit and demand_id and not self._demand_allowed(demand_id):
            return []
        has_revision = "composition_evidence" in packet.payload or "composition_evidence" in packet.metadata
        if has_revision:
            from ..services import composition_evidence_current

            evidence = packet.payload.get("composition_evidence", packet.metadata.get("composition_evidence"))
            if not await composition_evidence_current(self._dependencies.services, {"composition_evidence": evidence}):
                if context is not None and callable(getattr(context, "inspect", None)):
                    context.inspect("filtered", packet, reason="composition_evidence_obsolete")
                state = self._state.get(dedupe_key)
                if packet.lifecycle == Lifecycle.CLOSE and state is not None and state.pending_close is not None:
                    # An OPEN already committed under the previous revision can finish with its accepted evidence.
                    await upsert(**state.pending_close)
                    self._state.pop(dedupe_key, None)
                return []

        now_monotonic = time.monotonic()
        ts = _resolve_ts(packet, "frame_ts")
        media_ts = _notify_media_time(packet)
        if visit and media_ts is None:
            last_evidence = subject.get("last_evidence_at")
            if type(last_evidence) in (int, float) and math.isfinite(last_evidence):
                media_ts = ts = float(last_evidence)
        time_basis = "media" if media_ts is not None else "packet_created_at"
        sample_ts = media_ts if media_ts is not None else float(packet.created_at)
        clock_scope = _notify_clock_scope(packet, subject, self._config.visit_scope)
        if visit and state and not control and packet.lifecycle == Lifecycle.UPDATE:
            observation = packet.payload.get("activity_observation")
            if packet.metadata.get("replay") or (isinstance(observation, dict) and observation.get("replay")):
                return []
            if clock_scope == state.clock_scope and (
                sample_ts < state.last_ts or (state.observation_state == "interrupted" and sample_ts == state.last_ts)
            ):
                return []

        if state is None:
            started_ts = subject.get("started_ts", sample_ts) if subject.get("type") in {"event", "group_event"} else sample_ts
            valid_start = type(started_ts) in (int, float) and math.isfinite(started_ts) and started_ts <= sample_ts
            if "started_ts" in subject and media_ts is None:
                valid_start = False
            state = _NotifyState(
                started_ts=float(started_ts) if valid_start else sample_ts,
                duration_valid=valid_start,
                last_ts=sample_ts,
                time_basis=time_basis,
                clock_scope=clock_scope,
                store_dedupe_key=(
                    f"pipeline:occurrence:{occurrence_id}"
                    if occurrence_id
                    else self._store_dedupe_key(dedupe_key, packet)
                ),
                notification_occurrence_id=occurrence_id,
                last_emit_monotonic=0.0,
            )
            if visit and self._config.visit_scope is not None:
                scope = self._config.visit_scope
                state.access_scope.update(camera_ids=list(scope.camera_ids), area_ids=list(scope.area_ids))
            self._state[dedupe_key] = state
        elif control:
            # Neither the arrival time of a control nor its retained frame advances the clock.
            pass
        elif state.time_basis == "media" and (
            media_ts is None
            or (packet.lifecycle == Lifecycle.CLOSE and clock_scope != state.clock_scope)
        ):
            # A terminal timestamp without the previous capture scope cannot
            # extend the interval, but missing provenance is not a clock change.
            # Keep the observed interval unless an explicit field conflicts.
            if any(value is not None and value != previous
                   for value, previous in zip(clock_scope, state.clock_scope, strict=True)):
                state.duration_valid = False
        else:
            # Missing media, including frame-less CLOSE, cannot advance a media
            # interval using the envelope's civil creation time. Track samples
            # before throttle/deduplication so terminal duration includes them.
            if state.time_basis != time_basis or state.clock_scope != clock_scope:
                state.duration_valid = False
            elif state.duration_valid:
                state.last_ts = max(state.last_ts, sample_ts)
        visit_changed = visit and state.observe_visit(subject, activity, control=control)
        self._state.move_to_end(dedupe_key)

        scope = packet.payload.get("access_scope")
        if (has_revision or packet.metadata.get("requires_composition_read")
                or (visit and (state.access_scope["area_ids"] or packet.payload.get("area_id")))
                or (isinstance(scope, dict) and scope.get("requires_composition_read"))):
            state.access_scope["requires_composition_read"] = True
        for key, identifier in (("camera_ids", _resolve_string(packet, "camera_id")),
                                ("area_ids", _resolve_string(packet, "area_id"))):
            if identifier and identifier not in state.access_scope[key]:
                if len(state.access_scope[key]) >= 128:
                    state.access_scope["complete"] = False
                else:
                    state.access_scope[key].append(identifier)
        if not visit and isinstance(activity, dict):
            origins = activity.get("origins")
            if not isinstance(origins, (list, tuple)) or len(origins) > 128:
                state.access_scope["complete"] = False
                origins = []
            for origin in origins:
                if not isinstance(origin, (list, tuple)) or len(origin) != 2 or not isinstance(origin[0], str):
                    state.access_scope["complete"] = False
                elif origin[0] not in state.access_scope["camera_ids"]:
                    if len(state.access_scope["camera_ids"]) >= 128:
                        state.access_scope["complete"] = False
                    else:
                        state.access_scope["camera_ids"].append(origin[0])

        changed = visit_changed
        if not control:
            previous_history = state.spatial_history.snapshot()
            state.spatial_history.observe(packet)
            changed |= previous_history != state.spatial_history.snapshot()
        world_point = None if control else _resolve_packet_world_point(packet)
        mapping = packet.payload.get("mapping")
        if not control and (isinstance(mapping, dict) or world_point is not None
                or state.spatial_history.had_mapping_gaps
                or (state.spatial_status and packet.lifecycle != Lifecycle.CLOSE)):
            mapping = mapping if isinstance(mapping, dict) else {}
            degraded = world_point is None or mapping.get("status") in {"unmapped", "partial"}
            failure_reasons = list(state.spatial_status.get("failure_reasons") or [])
            for reason in state.spatial_history.failure_reasons:
                if reason not in failure_reasons and len(failure_reasons) < 16:
                    failure_reasons.append(reason)
            if degraded:
                reasons = mapping.get("reasons")
                reasons = reasons if isinstance(reasons, list) and reasons else [mapping.get("reason") or "mapping_evidence_missing"]
                for reason in reasons[:16]:
                    reason = str(reason)[:256]
                    if reason not in failure_reasons and len(failure_reasons) < 16:
                        failure_reasons.append(reason)
            spatial_status = {
                "status": "degraded" if degraded else "ready",
                "reason": mapping.get("reason", "mapping_evidence_missing") if degraded else None,
                "composition_id": (world_point or {}).get("composition_id") or mapping.get("composition_id"),
                "had_mapping_gaps": bool(state.spatial_status.get("had_mapping_gaps") or degraded
                                         or state.spatial_history.had_mapping_gaps),
                "failure_reasons": failure_reasons,
            }
            if spatial_status != state.spatial_status:
                changed = True
                state.spatial_status = spatial_status
            if degraded:
                state.mapping_gap = True
        if world_point is not None:
            point = {
                "ts": float(ts),
                "x": float(world_point["x"]),
                "z": float(world_point["z"]),
                "composition_id": world_point.get("composition_id") or None,
                "area_label": world_point.get("area_label"),
                **({"gap_before": True} if state.mapping_gap else {}),
            }
            if state.trail:
                prev = state.trail[-1]
                try:
                    dx = float(point["x"]) - float(prev.get("x", 0.0))
                    dz = float(point["z"]) - float(prev.get("z", 0.0))
                    if prev.get("composition_id") != point["composition_id"]:
                        point["gap_before"] = True
                    if (dx * dx + dz * dz) > 0.000_001 or point.get("gap_before"):
                        state.trail.append(point)
                        changed = True
                except Exception:
                    state.trail.append(point)
                    changed = True
            else:
                state.trail.append(point)
                changed = True
            state.mapping_gap = False

        if control:
            packet = replace(packet, artifacts={}, payload={
                key: value for key, value in packet.payload.items() if key != "stored_images"
            })
        stored = packet.payload.get("stored_images")
        if not control and isinstance(stored, dict):
            for key_raw, entries_raw in stored.items():
                key = str(key_raw or "").strip()
                if not key:
                    continue
                entries = entries_raw if isinstance(entries_raw, list) else []
                if not entries:
                    continue
                current = state.stored_images.get(key, [])
                known_paths = {
                    str(item.get("rel_path") or "") for item in current if isinstance(item, dict)
                }
                next_list = list(current)
                for entry in entries:
                    if not isinstance(entry, dict):
                        continue
                    rel_path = str(entry.get("rel_path") or "").strip()
                    if not rel_path or rel_path in known_paths:
                        continue
                    origin = entry.get("camera_id")
                    if isinstance(origin, str) and origin and origin not in state.access_scope["camera_ids"]:
                        if len(state.access_scope["camera_ids"]) >= 128:
                            state.access_scope["complete"] = False
                        else:
                            state.access_scope["camera_ids"].append(origin)
                    if entry.get("world"):
                        state.access_scope["requires_composition_read"] = True
                    known_paths.add(rel_path)
                    next_list.append(entry)
                    changed = True
                if len(next_list) > 64:
                    if (
                        self._config.stored_image_policy == "latest_for_input"
                        and key == normalize_artifact_name(self._config.input_artifact_name)
                    ):
                        # Delayed saves cannot evict newer evidence. Stable ties keep arrival order.
                        next_list.sort(key=_stored_image_timestamp)
                    next_list = next_list[-64:]
                state.stored_images[key] = next_list

        history_status = None
        if self._config.historical_evidence_paths:
            selected, history_status = _project_notification_payload(packet.payload, self._config.historical_evidence_paths)
            candidate = dict(state.historical_evidence)
            for path in self._config.historical_evidence_paths:
                value = _deep_get(selected, path)
                if value is not None:
                    _set_notification_path(candidate, path, value)
            try:
                state.historical_evidence = _copy_notification_projection(candidate)
            except ValueError as error:
                history_status = {"status": "unavailable", "reason": str(error)}
            packet = replace(packet, payload={**packet.payload, "historical_evidence": state.historical_evidence})

        if changed:
            state.revision = int(state.revision) + 1

        interval = float(self._config.update_interval_seconds)
        lifecycle = packet.lifecycle
        if not visit_changed and lifecycle == Lifecycle.UPDATE and interval > 0.0 and state.last_emit_monotonic:
            if (now_monotonic - state.last_emit_monotonic) < interval:
                if visit:
                    state.visit_update_sequence = sequence
                if self._config.historical_evidence_paths:
                    state.last_description = _render_template(packet, self._config.description)
                return []

        subject_id = str(subject.get("id") or "").strip() or _resolve_subject_string(packet, "id")
        subject_type = str(subject.get("type") or "").strip() or _resolve_subject_string(packet, "type")

        title = _render_template(packet, self._config.title)
        priority = _resolve_notify_priority(packet, self._config.priority)
        description = _normalize_notify_description(
            packet,
            lifecycle=lifecycle,
            subject_type=subject_type,
            description=_render_template(packet, self._config.description),
        )

        image_path = self._select_stored_image(state, lifecycle)
        if not image_path and not control and self._config.stored_image_policy == "legacy":
            _, image_path = resolve_image_artifact_for_reference(
                packet, input_artifact_name=self._config.input_artifact_name
            )
        data = _select_notification_data(packet)
        if visit and isinstance(activity, dict):
            data["entity_activity"] = _sanitize_for_json({
                key: activity[key] for key in ("origins", "active_origins", "reason") if key in activity
            })
        if self._config.historical_evidence_paths:
            data["historical_evidence"] = state.historical_evidence
        projection_signature = {}
        projection_envelope = {}
        if self._config.include_payload_paths:
            selected, projection_status = _project_notification_payload(
                packet.payload, self._config.include_payload_paths
            )
            data = _merge_notification_projection(
                data, selected, self._config.include_payload_paths
            )
            projection_signature = {
                "selected_projection": selected,
                "projection_status": projection_status,
            }
            projection_envelope = {"data_projection": projection_status}
        if history_status is not None:
            projection_envelope["historical_evidence_projection"] = history_status
        localized_text = {}
        if self._config.localized_text_path:
            translations = _deep_get(packet.payload, self._config.localized_text_path)
            if isinstance(translations, dict):
                for locale in ("en", "pt-BR"):
                    content = translations.get(locale)
                    if isinstance(content, dict):
                        fields = {key: content[key] for key, limit in (("title", 512), ("description", 4096))
                                  if isinstance(content.get(key), str) and 0 < len(content[key]) <= limit}
                        if fields:
                            localized_text[locale] = fields
        if localized_text:
            projection_envelope["localized_text"] = localized_text
            projection_signature["localized_text"] = localized_text
        image_signature = {}
        if self._config.include_ephemeral_image and not control:
            image_capture, image_capture_status = _project_notification_payload(
                packet.payload, ["capture_evidence"]
            )
            image_signature = {"image_capture": image_capture, "image_capture_status": image_capture_status}
        signature = _signature_payload(
            {
                "title": title,
                "description": description,
                "image_path": image_path,
                "lifecycle": lifecycle.value,
                "priority": priority,
                "revision": int(state.revision),
                "access_scope": state.access_scope,
                "duration_status": state.event()["duration_status"],
                **({"last_evidence_at": state.last_ts} if visit else {}),
                **projection_signature,
                **({"historical_evidence": state.historical_evidence} if self._config.historical_evidence_paths else {}),
                **image_signature,
            },
        )
        if (
            lifecycle == Lifecycle.UPDATE
            and state.last_signature
            and signature == state.last_signature
        ):
            if visit:
                state.visit_update_sequence = sequence
            return []

        status = "closed" if lifecycle == Lifecycle.CLOSE else "open"
        payload = {
            "source": "pipelines",
            "access_scope": state.public_scope(),
            **(
                {"notification_occurrence_id": state.notification_occurrence_id}
                if state.notification_occurrence_id else {}
            ),
            "pipeline_name": _resolve_logical_pipeline_name(context),
            "node_id": getattr(context, "node_id", None),
            "stream_id": packet.stream_id,
            "packet_id": packet.packet_id,
            "parent_packet_id": packet.parent_packet_id,
            "lifecycle": lifecycle.value,
            "status": status,
            "priority": priority,
            "realtime": bool(self._config.realtime),
            "event": state.event(),
            "subject": subject or None,
            "subject_id": subject_id or None,
            "subject_type": subject_type or None,
            "event_id": _resolve_string(packet, "event_id") or None,
            "event_code": _resolve_string(packet, "event_code") or None,
            "tracking_id": _resolve_string(packet, "tracking_id") or None,
            "artifacts": {
                name: art.reference for name, art in packet.artifacts.items() if art.reference and not art.private
            },
            "trail": list(state.trail),
            "spatial_history": state.spatial_history.snapshot(),
            **({"spatial_status": dict(state.spatial_status)} if state.spatial_status else {}),
            "stored_images": state.stored_images,
            "data": data,
            **projection_envelope,
        }

        automatic_rule = automatic_rule_for_consumer(packet.metadata.get("notification_consumer"))
        if automatic_rule:
            payload["automatic_rule_id"] = automatic_rule
        derivative = packet.metadata.get("notification_derivative")
        if isinstance(derivative, dict):
            payload["derivative_source"] = _copy_notification_projection(derivative)

        image_arguments = {}
        if self._config.include_ephemeral_image and not control:
            from .notification_image import build_ephemeral_notification_image

            ephemeral_image, reason = await asyncio.to_thread(
                build_ephemeral_notification_image, packet, self._config.input_artifact_name
            )
            image_arguments["ephemeral_image"] = ephemeral_image
            payload["ephemeral_image_status"] = {
                "status": "ready" if ephemeral_image is not None else "unavailable",
                "reason": reason,
            }

        write = dict(type=self._config.notification_type, title=title, description=description,
                     image_path=image_path, payload=payload, dedupe_key=state.store_dedupe_key)
        if demand_id and not self._demand_allowed(demand_id):
            if not state.last_signature:
                self._state.pop(dedupe_key, None)
            return []
        if lifecycle == Lifecycle.CLOSE:
            # Keep terminal evidence for a retry or shutdown after a failed write.
            state.pending_close = write
        try:
            await upsert(**write, **image_arguments)
        except Exception:
            if not state.last_signature and lifecycle != Lifecycle.CLOSE:
                self._state.pop(dedupe_key, None)
            raise
        if visit:
            state.visit_update_sequence = sequence
        state.last_emit_monotonic = now_monotonic
        state.last_signature = signature
        state.last_title = title
        state.last_description = description
        state.last_priority = priority
        if image_path:
            state.last_image_path = image_path

        if lifecycle == Lifecycle.CLOSE:
            self._state.pop(dedupe_key, None)
        elif has_revision or isinstance(derivative, dict):
            state.pending_close = {**write, "payload": {**payload, "status": "closed",
                "lifecycle": Lifecycle.CLOSE.value, "reason": "last_confirmed_evidence"}}
        else:
            # A synthesized close replaces the stored payload. Keep the last
            # confirmed public projection, never the packet or ephemeral image.
            # Access, media and timing continue to accumulate during throttling.
            state.last_projection = deepcopy({
                key: value for key, value in payload.items()
                if key not in {"access_scope", "event", "trail", "spatial_history",
                               "spatial_status", "stored_images", "ephemeral_image_status"}
            })

        return []

    def _demand_allowed(self, demand_id: str) -> bool:
        registry = self._dependencies.demand_registry
        return registry is not None and registry.allowed(demand_id)

    async def shutdown(self) -> None:
        # Ensure the "close must happen" invariant for open notifications when the runtime shuts down.
        self._shutting_down = True
        upsert = getattr(self._dependencies, "notifications_upsert", None)
        if not callable(upsert):
            return
        if not self._state:
            return

        for dedupe_key, state in list(self._state.items()):
            try:
                if state.pending_close is not None:
                    await upsert(**state.pending_close)
                    continue
                await upsert(
                    type=self._config.notification_type,
                    title=state.last_title or "Pipeline event",
                    description=state.last_description or "",
                    image_path=self._select_stored_image(state, Lifecycle.CLOSE) or state.last_image_path,
                    payload={
                        **state.last_projection,
                        "source": "pipelines",
                        "access_scope": state.public_scope(),
                        **(
                            {"notification_occurrence_id": state.notification_occurrence_id}
                            if state.notification_occurrence_id else {}
                        ),
                        "lifecycle": Lifecycle.CLOSE.value,
                        "status": "closed",
                        "priority": state.last_priority or self._config.priority,
                        "realtime": bool(self._config.realtime),
                        "reason": "shutdown_synthesized",
                        "stored_images": state.stored_images,
                        "event": state.event(),
                        "trail": list(state.trail),
                        "spatial_history": state.spatial_history.snapshot(),
                        **({"spatial_status": dict(state.spatial_status)} if state.spatial_status else {}),
                        **({"data": {**state.last_projection.get("data", {}),
                                     "historical_evidence": state.historical_evidence}}
                           if self._config.historical_evidence_paths else {}),
                    },
                    dedupe_key=state.store_dedupe_key,
                )
            except Exception:
                # Best-effort: o pipeline pode estar encerrando por erro/cancel.
                continue
        self._state.clear()

    def _dedupe_key(self, packet: Packet, context) -> str:
        if self._config.dedupe_key_template:
            rendered = _render_template(packet, self._config.dedupe_key_template)
            rendered = rendered.strip()
            if rendered:
                return rendered[:512]

        node_id = getattr(context, "node_id", "") or "node"
        camera_id = _resolve_string(packet, "camera_id") or "-"
        token = (
            _resolve_subject_string(packet, "id")
            or _resolve_string(packet, "event_id")
            or _resolve_string(packet, "correlation_id")
            or packet.stream_id
        )
        raw = f"pipeline:{node_id}:camera:{camera_id}:token:{token}"
        if len(raw) <= 240:
            return raw
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]
        return f"pipeline:{node_id}:camera:{camera_id}:token:{digest}"

    def _occurrence_id(self, packet: Packet, context, logical_key: str) -> str | None:
        subject = _resolve_subject(packet)
        visit = "visit_update_sequence" in subject
        if not self._config.dedupe_by_occurrence and not visit:
            return None
        correlation = packet.payload.get("correlation_id") or packet.metadata.get("correlation_id")
        if (
            subject.get("type") not in {"event", "group_event"}
            or not subject.get("id")
            or (not correlation and not visit)
        ):
            return None
        # O produtor deve renovar a correlação por visita; nomes não definem ocorrências.
        consumer = packet.metadata.get("notification_consumer")
        scope = (["automatic_result", *consumer] if isinstance(consumer, list) and len(consumer) == 3
                 and all(isinstance(value, str) and value for value in consumer)
                 else [_resolve_logical_pipeline_name(context), _resolve_logical_node_id(context)])
        if visit:
            # The visit is already unique within the rule. Camera labels, source streams
            # and template values may all change during a handoff.
            origin = (self._config.visit_scope.model_dump(mode="json") if self._config.visit_scope
                      else [_resolve_string(packet, "camera_id"), resolve_source_id(packet)])
            return occurrence_digest([*scope, "visit", origin, subject["id"]])
        parts = [
            *scope,
            resolve_source_id(packet) or packet.payload.get("source_stream_id") or packet.stream_id,
            _resolve_string(packet, "camera_id"), str(subject["type"]), str(subject["id"]),
            str(correlation), logical_key,
        ]
        return occurrence_digest(parts)

    def _store_dedupe_key(self, logical_dedupe_key: str, packet: Packet) -> str:
        packet_id = str(packet.packet_id or "").strip()
        if not packet_id:
            packet_id = hashlib.sha256(
                f"{packet.stream_id}:{packet.created_at}".encode("utf-8")
            ).hexdigest()[:32]
        raw = f"{logical_dedupe_key}:instance:{packet_id}"
        if len(raw) <= 512:
            return raw
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]
        return f"{logical_dedupe_key[:450]}:instance:{digest}"

    def _select_stored_image(self, state: _NotifyState, lifecycle: Lifecycle) -> str | None:
        key = normalize_artifact_name(self._config.input_artifact_name)
        if self._config.stored_image_policy == "latest_for_input":
            # The legacy preference only breaks ties. Here other inputs must never compete.
            entries = state.stored_images.get(key, [])
            return _select_latest_stored_image({key: entries}, preferred_key=key) or state.last_image_path
        if lifecycle == Lifecycle.CLOSE:
            return _select_best_confidence_stored_image(state.stored_images, preferred_key=key)
        if self._config.realtime:
            return _select_latest_stored_image(state.stored_images, preferred_key=key)
        return None


def _signature_payload(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _stored_entry_key_rank(preferred_key: str, image_key: str) -> int:
    normalized = str(image_key or "").strip()
    return 0 if normalized == preferred_key else 1_000_000


def _iter_stored_image_entries(stored_images: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    out: list[tuple[str, dict[str, Any]]] = []
    for key_raw, entries_raw in stored_images.items():
        image_key = str(key_raw or "").strip()
        entries = entries_raw if isinstance(entries_raw, list) else []
        for entry in entries:
            if isinstance(entry, dict):
                out.append((image_key, entry))
    return out


def _stored_image_timestamp(entry: dict[str, Any]) -> int:
    try:
        return int(entry.get("stored_ts_ms") or 0)
    except (TypeError, ValueError, OverflowError):
        return 0


def _select_latest_stored_image(
    stored_images: dict[str, Any], *, preferred_key: str = MAIN_ARTIFACT_NAME
) -> str | None:
    best_rel: str | None = None
    best_ts = -1
    best_key_rank = 1_000_000
    best_idx = -1
    idx = 0
    normalized_preferred = normalize_artifact_name(preferred_key)
    for image_key, entry in _iter_stored_image_entries(stored_images):
        rel = str(entry.get("rel_path") or "").strip()
        if not rel:
            continue
        ts = _stored_image_timestamp(entry)
        idx += 1
        key_rank = _stored_entry_key_rank(normalized_preferred, image_key)
        if (
            ts > best_ts
            or (ts == best_ts and key_rank < best_key_rank)
            or (ts == best_ts and key_rank == best_key_rank and idx > best_idx)
        ):
            best_ts = ts
            best_key_rank = key_rank
            best_idx = idx
            best_rel = rel
    return best_rel


def _select_best_confidence_stored_image(
    stored_images: dict[str, Any],
    *,
    preferred_key: str = MAIN_ARTIFACT_NAME,
) -> str | None:
    best_rel: str | None = None
    best_conf: float | None = None
    best_key_rank = 1_000_000
    best_ts = -1
    best_idx = -1
    idx = 0
    normalized_preferred = normalize_artifact_name(preferred_key)
    for image_key, entry in _iter_stored_image_entries(stored_images):
        rel = str(entry.get("rel_path") or "").strip()
        if not rel:
            continue
        conf = _as_finite_float(entry.get("confidence"))
        if conf is None or conf < 0.0:
            continue
        ts = _stored_image_timestamp(entry)
        idx += 1
        key_rank = _stored_entry_key_rank(normalized_preferred, image_key)

        should_take = best_conf is None or conf > best_conf
        if not should_take and conf == best_conf:
            if key_rank != best_key_rank:
                should_take = key_rank < best_key_rank
            # When confidence and priority tie, prefer the earlier frame to avoid
            # CLOSE replacing the thumbnail with a late frame that has no object.
            elif ts != best_ts:
                should_take = ts < best_ts
            else:
                should_take = idx < best_idx
        if should_take:
            best_conf = conf
            best_key_rank = key_rank
            best_ts = ts
            best_idx = idx
            best_rel = rel

    return best_rel or _select_latest_stored_image(stored_images, preferred_key=preferred_key)


def _select_notification_data(packet: Packet) -> dict[str, Any]:
    payload = packet.payload
    allow = {
        "camera_id",
        "camera_name",
        "frame_ts",
        "frame_width",
        "frame_height",
        "capture",
        "motion",
        "event_id",
        "event_code",
        "group_event_id",
        "group_event_code",
        "subject",
        "member_event_id",
        "member_event_ids",
        "active_member_event_ids",
        "category_summary",
        "identity_id",
        "recognition",
        "tracklet_id",
        "tracklet_ids",
        "raw_tracking_id",
        "tracking_id",
        "tracker_track_id",
        "correlation_id",
        "source_stream_id",
        "world",
        "world_envelope",
        "mapping",
        "area_label",
        "area_labels",
        "velocity",
        "stationary_event",
        "stored_images",
        "frame_crop",
        "frame_warp",
    }
    selected = {k: v for k, v in payload.items() if k in allow}
    source = get_source_descriptor(packet)
    if source:
        selected["source"] = source
    media = get_media_descriptor(packet)
    if media:
        selected["media"] = media
    return _sanitize_for_json(selected)


def register_sink_operators(registry: OperatorRegistry) -> None:
    from .occurrence_sink import register_occurrence_sink

    register_occurrence_sink(registry)
    registry.register_operator(
        operator_id="core.notification_preview",
        description="Prepare a bounded image for a notification branch after pixel processing. Events continue when the selected image is unavailable.",
        config_model=NotificationPreviewConfig,
        inputs=[{"name": "in", "required": True}],
        outputs=[{"name": "out"}],
        capabilities=["artifacts", "origin_compatible"],
        defaults=NotificationPreviewConfig().model_dump(),
        execution_mode="thread_pool",
        max_concurrency=2,
        share_strategy="by_signature",
        owner="core",
        runtime_factory=lambda config, _deps: NotificationPreviewRuntime(config),
    )
    registry.register_operator(
        operator_id="core.store_images",
        description="Stores selected image artifacts to local /files storage as WebP/PNG/JPG and attaches references.",
        config_model=StoreImagesConfig,
        inputs=[{"name": "in", "required": True}],
        outputs=[{"name": "out"}],
        capabilities=["storage", "artifacts", "origin_only"],
        defaults=StoreImagesConfig().model_dump(),
        execution_mode="thread_pool",
        max_concurrency=2,
        state_kind="external_side_effect",
        resource_kind="storage",
        pressure_behavior="block",
        idempotency_key_hint="packet_id",
        share_strategy="never",
        owner="core",
        runtime_factory=lambda config, deps: StoreImagesRuntime(config, deps),
    )
    registry.register_operator(
        operator_id="core.notify",
        description="Registers notifications with lifecycle semantics (open/update/close) using dedupe keys and existing artifacts.",
        config_model=NotifyConfig,
        inputs=[{"name": "in", "required": True}],
        outputs=[],
        capabilities=["notifications", "origin_only", "sink"],
        defaults=NotifyConfig().model_dump(),
        state_kind="external_side_effect",
        pressure_behavior="block",
        idempotency_key_hint="payload.event_id",
        share_strategy="never",
        owner="core",
        runtime_factory=lambda config, deps: NotifyRuntime(config, deps),
    )
