from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import math
import os
import time
import uuid
from dataclasses import dataclass, replace
from typing import Any, Callable, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from toposync.runtime.config_store import ConfigStore
from toposync.runtime.pipelines.execution import (
    PipelineRuntimeDependencies,
    SourceOperatorRuntime,
    TransformOperatorRuntime,
)
from toposync.runtime.pipelines.images import (
    MAIN_ARTIFACT_NAME,
    normalize_artifact_name,
    resolve_image_artifact_for_data,
)
from toposync.runtime.pipelines.packet_contract import (
    build_media_descriptor,
    build_source_descriptor,
    resolve_frame_freshness,
    resolve_media_ts,
    resolve_source_device_id,
    resolve_source_id,
)
from toposync.runtime.pipelines.subject_lifecycle import ClosedSubjectLedger
from toposync.runtime.pipelines.operator_registry import (
    OperatorDiagnostic,
    OperatorRegistry,
    artifact_name_hint,
    metadata_path_hint,
    payload_path_hint,
)
from toposync.runtime.pipelines.runtime import Artifact, Lifecycle, Packet
from toposync.runtime.pipelines.telemetry import (
    METRIC_MOTION_SCORE,
    METRIC_ONVIF_GATE_OPEN,
    METRIC_VISION_CONFIDENCE,
)

from ..capture_service import (
    CameraCaptureRequest,
    CameraCaptureService,
    CameraCaptureTransientError,
)
from ..processing.frame_grabber import FrameGrabber
from ..processing.camera_hub import get_global_camera_hub
from ..processing.motion import MotionDetector
from ..processing.motion_bgsub import AdaptiveBackgroundMotionDetector
from ..processing.motion_sample_bg import SampleBackgroundMotionDetector
from ..source_health import get_global_source_health_store, source_health_source_id
from ..observation_window import get_global_observation_window_store
from ..onvif import OnvifClient, OnvifError, OnvifProfile
from ..settings import (
    camera_source_has_ptz,
    get_camera_device,
    get_camera_onvif_credentials,
    get_camera_source,
    get_camera_source_credentials,
    get_camera_source_ingest_settings,
    get_camera_source_origin,
    get_camera_source_origin_type,
    normalize_cameras_settings,
)
from .postprocess import register_camera_postprocess_operators


def _exception_detail(exc: Exception) -> str:
    detail = str(exc).strip()
    if detail:
        return detail
    return exc.__class__.__name__


def _camera_hub_key(*, camera_id: str, source_id: str, rtsp_url: str, backend: str) -> str:
    cid = str(camera_id or "").strip()
    sid = str(source_id or "").strip()
    backend_key = str(backend or "").strip().lower() or "auto"
    # The same optical source can be reached through a relay or directly.
    # Sharing by camera/source alone silently reuses the relay during failover.
    # Hash the authenticated transport identity to avoid exposing credentials.
    raw = str(rtsp_url or "").strip().encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()[:16]
    if cid and sid:
        return f"camera:{cid}:source:{sid}:{digest}:{backend_key}"
    if cid:
        return f"camera:{cid}:source:default:{digest}:{backend_key}"
    return f"camera:adhoc:{digest}:{backend_key}"


def _frame_grabber_factory(rtsp_url: str, *, target_fps: float, backend: str) -> FrameGrabber:
    return FrameGrabber(rtsp_url, target_fps=float(target_fps), backend=str(backend))


def _read_env_float(name: str, fallback: float, *, min_value: float, max_value: float) -> float:
    raw = str(os.getenv(name, "") or "").strip()
    if not raw:
        return float(fallback)
    try:
        value = float(raw)
    except Exception:
        return float(fallback)
    if not math.isfinite(value):
        return float(fallback)
    return max(float(min_value), min(float(max_value), float(value)))


def _read_env_int(name: str, fallback: int, *, min_value: int, max_value: int) -> int:
    raw = str(os.getenv(name, "") or "").strip()
    if not raw:
        return int(fallback)
    try:
        value = int(raw)
    except Exception:
        return int(fallback)
    return max(int(min_value), min(int(max_value), int(value)))


def _camera_source_expression_hints() -> list[Any]:
    return [
        payload_path_hint(
            "payload.camera_id",
            value_type="string",
            description="Camera identifier attached to the packet.",
        ),
        payload_path_hint(
            "payload.camera_name", value_type="string", description="Display name of the camera."
        ),
        payload_path_hint(
            "payload.frame_ts", value_type="number", description="Capture timestamp for the frame."
        ),
        payload_path_hint(
            "payload.frame_width", value_type="number", description="Frame width in pixels."
        ),
        payload_path_hint(
            "payload.frame_height", value_type="number", description="Frame height in pixels."
        ),
        payload_path_hint(
            "payload.capture",
            value_type="object",
            description="Capture runtime diagnostics for the source.",
        ),
        payload_path_hint(
            "payload.source",
            value_type="object",
            description="Source descriptor published for the stream.",
        ),
        payload_path_hint(
            "payload.source.device_id",
            value_type="string",
            description="Device identifier from the source descriptor.",
        ),
        payload_path_hint(
            "payload.source.source_id", value_type="string", description="Camera source identifier."
        ),
        payload_path_hint(
            "payload.source.source_name",
            value_type="string",
            description="Camera source display name.",
        ),
        payload_path_hint(
            "payload.source.view_id",
            value_type="string",
            description="Camera physical view identifier.",
        ),
        payload_path_hint(
            "payload.source.role", value_type="string", description="Camera source role."
        ),
        payload_path_hint(
            "payload.source.kind",
            value_type="string",
            description="Source kind published by the descriptor.",
        ),
        payload_path_hint(
            "payload.source.modality",
            value_type="string",
            description="Stream modality published by the source descriptor.",
            enum_values=["video"],
        ),
        payload_path_hint(
            "payload.source.name",
            value_type="string",
            description="Source display name published by the descriptor.",
        ),
        payload_path_hint(
            "payload.source.transport",
            value_type="string",
            description="Transport used by the source.",
        ),
        payload_path_hint(
            "payload.source.clock_domain",
            value_type="string",
            description="Clock domain used by the source.",
        ),
        payload_path_hint(
            "payload.media", value_type="object", description="Media descriptor for the packet."
        ),
        payload_path_hint(
            "payload.media.modality",
            value_type="string",
            description="Packet modality from the media descriptor.",
            enum_values=["video"],
        ),
        payload_path_hint(
            "payload.media.ts",
            value_type="number",
            description="Timestamp published by the media descriptor.",
        ),
        payload_path_hint(
            "payload.media.width", value_type="number", description="Media width in pixels."
        ),
        payload_path_hint(
            "payload.media.height", value_type="number", description="Media height in pixels."
        ),
        payload_path_hint(
            "payload.media.frame_rate",
            value_type="number",
            description="Configured frame rate for the source stream.",
        ),
        metadata_path_hint(
            "metadata.camera_id",
            value_type="string",
            description="Camera identifier copied into metadata.",
        ),
        metadata_path_hint(
            "metadata.camera_name",
            value_type="string",
            description="Camera display name copied into metadata.",
        ),
        metadata_path_hint(
            "metadata.event_gate_open",
            value_type="boolean",
            description="Effective window of the connected gate, including minimum observation time.",
        ),
        metadata_path_hint(
            "metadata.capture_backend",
            value_type="string",
            description="Frame grabber backend used by the source.",
        ),
        artifact_name_hint(MAIN_ARTIFACT_NAME, description="Primary image/frame artifact."),
    ]


def _motion_gate_expression_hints() -> list[Any]:
    return [
        payload_path_hint(
            "payload.motion",
            value_type="object",
            description="Motion summary generated by the gate.",
        ),
        payload_path_hint(
            "payload.motion.active",
            value_type="boolean",
            description="Whether motion is currently active.",
        ),
        payload_path_hint(
            "payload.motion.score",
            value_type="number",
            description="Motion score used by the gate.",
        ),
        payload_path_hint(
            "payload.motion.bboxes01",
            value_type="array",
            description="Normalized motion bounding boxes.",
        ),
        payload_path_hint(
            "payload.motion.bboxes_truncated",
            value_type="boolean",
            description="Whether the motion region limit discarded additional regions.",
        ),
        payload_path_hint(
            "payload.motion.latency_ms",
            value_type="number",
            description="Motion detector latency in milliseconds.",
        ),
        payload_path_hint(
            "payload.motion.fps", value_type="number", description="Estimated motion detector FPS."
        ),
        payload_path_hint(
            "payload.motion.hold_active",
            value_type="boolean",
            description="Whether the hold window keeps the stream open.",
        ),
        metadata_path_hint(
            "metadata.motion_gate_open",
            value_type="boolean",
            description="Current gate-open state copied into metadata.",
        ),
    ]


def _motion_detector_expression_hints(path: str, *, description: str) -> list[Any]:
    return [payload_path_hint(path, value_type="object", description=description)]


def _clamp01(value: float) -> float:
    try:
        v = float(value)
    except Exception:
        return 0.0
    if not math.isfinite(v):
        return 0.0
    return max(0.0, min(1.0, v))


def _packet_ts_seconds(packet: Packet, *, fallback: float | None = None) -> float:
    parsed = float(resolve_media_ts(packet))
    if math.isfinite(parsed) and parsed > 0.0:
        return parsed
    if fallback is None:
        return time.time()
    return float(fallback)


_GLOBAL_CAMERA_HUB = get_global_camera_hub(frame_grabber_factory=_frame_grabber_factory)
_GLOBAL_CAMERA_CAPTURE_SERVICE: CameraCaptureService | None = None
_GLOBAL_CAMERA_CAPTURE_SERVICE_HUB: Any | None = None


def get_global_camera_capture_service() -> CameraCaptureService:
    global _GLOBAL_CAMERA_CAPTURE_SERVICE, _GLOBAL_CAMERA_CAPTURE_SERVICE_HUB
    if (
        _GLOBAL_CAMERA_CAPTURE_SERVICE is None
        or _GLOBAL_CAMERA_CAPTURE_SERVICE_HUB is not _GLOBAL_CAMERA_HUB
    ):
        _GLOBAL_CAMERA_CAPTURE_SERVICE = CameraCaptureService(
            config_factory=lambda request: CameraSourceConfig(
                camera_id=request.camera_id,
                source_id=request.source_id,
                rtsp_url=request.rtsp_url,
                username=request.username,
                password=request.password,
                backend=request.backend,
                fps=request.fps,
            ),
            resolve_source=_resolve_camera_source,
            hub=_GLOBAL_CAMERA_HUB,
            hub_key_builder=_camera_hub_key,
            health_store=get_global_source_health_store(),
            source_health_id_factory=source_health_source_id,
            exception_detail=_exception_detail,
            start_failure_backoff_s=_read_env_float(
                "TOPOSYNC_CAMERA_SOURCE_START_BACKOFF_S",
                10.0,
                min_value=1.0,
                max_value=300.0,
            ),
            backend_failover_s=_read_env_float(
                "TOPOSYNC_CAMERA_SOURCE_BACKEND_FAILOVER_S",
                180.0,
                min_value=5.0,
                max_value=900.0,
            ),
            backend_failover_cooldown_s=_read_env_float(
                "TOPOSYNC_CAMERA_SOURCE_BACKEND_FAILOVER_COOLDOWN_S",
                120.0,
                min_value=5.0,
                max_value=1_800.0,
            ),
            reacquire_after_s=_read_env_float(
                "TOPOSYNC_CAMERA_SOURCE_REACQUIRE_AFTER_S",
                15.0,
                min_value=5.0,
                max_value=300.0,
            ),
            reacquire_cooldown_s=_read_env_float(
                "TOPOSYNC_CAMERA_SOURCE_REACQUIRE_COOLDOWN_S",
                5.0,
                min_value=1.0,
                max_value=120.0,
            ),
        )
        _GLOBAL_CAMERA_CAPTURE_SERVICE_HUB = _GLOBAL_CAMERA_HUB
    return _GLOBAL_CAMERA_CAPTURE_SERVICE


@dataclass(frozen=True, slots=True)
class _OnvifStreamCacheEntry:
    rtsp_url: str
    signature: str
    created_ts: float


_ONVIF_STREAM_CACHE: dict[str, _OnvifStreamCacheEntry] = {}
_ONVIF_STREAM_LOCKS: dict[str, asyncio.Lock] = {}
_ONVIF_STREAM_TTL_S = _read_env_float(
    "TOPOSYNC_CAMERA_ONVIF_STREAM_TTL_S",
    600.0,
    min_value=10.0,
    max_value=86_400.0,
)
_ONVIF_GATE_TELEMETRY_INTERVAL_S = 1.0


class OnvifEventFilterConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    topic: str = ""
    item_name: str = ""
    qualified_topic: str = ""
    source: dict[str, str] | None = None
    key: dict[str, str] | None = None

    @field_validator("topic", "item_name", mode="after")
    @classmethod
    def _trim(cls, value: str) -> str:
        return str(value or "").strip()


class OnvifStateGateConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    camera_id: str = ""
    topic: str = ""
    item_name: str = ""
    qualified_topic: str = ""
    source: dict[str, str] | None = None
    key: dict[str, str] | None = None
    open_when: bool = True
    mode: Literal["state", "pulse"] = "state"
    fail_open: bool = False
    hold_seconds: float = Field(default=5.0, ge=0.0, le=300.0, allow_inf_nan=False)
    poll_interval_ms: int = Field(default=500, ge=100, le=60_000)
    stream_id: str = ""
    activation_events: list[OnvifEventFilterConfig] = Field(default_factory=list, max_length=16)

    @field_validator("camera_id", "topic", "item_name", "stream_id", mode="after")
    @classmethod
    def _trim(cls, value: str) -> str:
        return str(value or "").strip()


    @model_validator(mode="after")
    def _validate_activation_events(self):
        if self.activation_events and (self.mode != "state" or self.hold_seconds <= 0):
            raise ValueError("Complementary activation events require state mode and a positive window")
        for event in self.activation_events:
            if not event.topic or not event.qualified_topic or not event.item_name or event.source is None or event.key is None:
                raise ValueError("Activation hints require an explicit topic, namespace, item, source and key")
        return self


class OnvifEventSourceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    camera_id: str = ""
    event_filters: list[OnvifEventFilterConfig] = Field(default_factory=list)
    poll_interval_ms: int = Field(default=500, ge=100, le=60_000)
    stream_id: str = ""

    @field_validator("camera_id", "stream_id", mode="after")
    @classmethod
    def _trim(cls, value: str) -> str:
        return str(value or "").strip()

    @field_validator("event_filters", mode="after")
    @classmethod
    def _limit_filters(cls, value: list[OnvifEventFilterConfig]) -> list[OnvifEventFilterConfig]:
        out: list[OnvifEventFilterConfig] = []
        seen: set[tuple[str, str]] = set()
        for item in value:
            topic = str(item.topic or "").strip()
            item_name = str(item.item_name or "").strip()
            key = (topic, item_name)
            if key in seen:
                continue
            seen.add(key)
            out.append(item)
            if len(out) >= 64:
                break
        return out


def _get_onvif_lock(key: str) -> asyncio.Lock:
    lock = _ONVIF_STREAM_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _ONVIF_STREAM_LOCKS[key] = lock
    return lock


def _onvif_stream_signature(
    *,
    xaddr: str,
    media_xaddr: str,
    profile_token: str,
    username: str,
) -> str:
    # Use placeholders when fields aren't set yet. This allows caching even when the user didn't
    # pick a profile in the UI and we auto-select one at runtime.
    parts = [
        str(xaddr or "").strip(),
        str(media_xaddr or "").strip() or "<auto-media>",
        str(profile_token or "").strip() or "<auto-profile>",
        str(username or "").strip(),
    ]
    raw = "\n".join(parts).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _pick_best_onvif_profile(profiles: list[OnvifProfile]) -> OnvifProfile | None:
    if not profiles:
        return None

    def score(item: OnvifProfile) -> tuple[int, int, int, int, str]:
        encoding = str(item.encoding or "").strip().upper()
        enc_score = 0
        if encoding in {"H264", "H.264"}:
            enc_score = 3
        elif encoding in {"H265", "HEVC", "H.265"}:
            enc_score = 2
        elif encoding:
            enc_score = 1
        pixels = int(item.width or 0) * int(item.height or 0)
        fps = int(item.fps or 0)
        has_name = 1 if str(item.name or "").strip() else 0
        return (pixels, fps, enc_score, has_name, str(item.token or ""))

    return max(profiles, key=score)


async def _resolve_onvif_rtsp_url_cached(
    *,
    camera_id: str,
    source_id: str,
    camera: dict[str, Any],
    source: dict[str, Any],
) -> str:
    cid = str(camera_id or "").strip()
    if not cid:
        raise OnvifError("Missing camera_id")
    sid = str(source_id or "").strip() or "default"

    onvif_raw = camera.get("onvif")
    onvif = onvif_raw if isinstance(onvif_raw, dict) else {}
    xaddr = str(onvif.get("xaddr") or "").strip()
    if not xaddr:
        raise OnvifError("Missing ONVIF xaddr")

    username, password = get_camera_onvif_credentials(camera)
    media_xaddr = str(onvif.get("media_xaddr") or "").strip()
    origin = get_camera_source_origin(source)
    profile_token = str(origin.get("profile_token") or "").strip()
    signature = _onvif_stream_signature(
        xaddr=xaddr,
        media_xaddr=media_xaddr,
        profile_token=profile_token,
        username=username,
    )

    now = time.time()
    cache_key = f"{cid}:{sid}"
    cached = _ONVIF_STREAM_CACHE.get(cache_key)
    if (
        cached is not None
        and cached.signature == signature
        and cached.rtsp_url
        and (now - float(cached.created_ts)) <= _ONVIF_STREAM_TTL_S
    ):
        return cached.rtsp_url

    async with _get_onvif_lock(cache_key):
        now = time.time()
        cached = _ONVIF_STREAM_CACHE.get(cache_key)
        if (
            cached is not None
            and cached.signature == signature
            and cached.rtsp_url
            and (now - float(cached.created_ts)) <= _ONVIF_STREAM_TTL_S
        ):
            return cached.rtsp_url

        timeout_s = _read_env_float(
            "TOPOSYNC_CAMERA_ONVIF_TIMEOUT_S",
            3.5,
            min_value=0.5,
            max_value=20.0,
        )
        client = OnvifClient(
            xaddr=xaddr,
            username=username,
            password=password,
            timeout_s=timeout_s,
            auth_mode="auto",
        )

        if not media_xaddr:
            media_xaddr, _ptz_xaddr = await client.get_capabilities()
            media_xaddr = str(media_xaddr or "").strip()
        if not media_xaddr:
            raise OnvifError("ONVIF did not return a media service address (media_xaddr)")

        if not profile_token:
            profiles = await client.get_profiles(media_xaddr)
            selected = _pick_best_onvif_profile(profiles)
            if selected is None:
                raise OnvifError("ONVIF returned no stream profiles")
            profile_token = str(selected.token or "").strip()
        if not profile_token:
            raise OnvifError("Missing ONVIF profile token")

        rtsp_url = str(
            await client.get_stream_uri(media_xaddr, profile_token=profile_token) or ""
        ).strip()
        if not rtsp_url:
            raise OnvifError("ONVIF returned an empty RTSP URL")

        _ONVIF_STREAM_CACHE[cache_key] = _OnvifStreamCacheEntry(
            rtsp_url=rtsp_url,
            signature=signature,
            created_ts=time.time(),
        )
        return rtsp_url


_PTZ_PHYSICAL_REFRESH_AFTER_BY_DEVICE: dict[str, float] = {}


def _raw_camera_device(value: Any, *, camera_id: str) -> dict[str, Any] | None:
    """Resolve a device without discarding forward-compatible control fields."""
    target = str(camera_id or "").strip()
    if not target:
        return None
    if isinstance(value, dict):
        devices = value.get("devices")
        if isinstance(devices, list):
            for item in devices:
                if isinstance(item, dict) and str(item.get("id") or "").strip() == target:
                    return item
    return get_camera_device(value, camera_id=target)


def _camera_ptz_capability_confirmed(camera: Any) -> bool:
    if not isinstance(camera, dict) or camera.get("enabled") is not True:
        return False
    control = camera.get("control") if isinstance(camera.get("control"), dict) else {}
    if str(control.get("type") or "").strip().lower() != "onvif":
        return False

    explicit_capability = control.get("ptz_capable")
    if explicit_capability is False:
        return False

    sources = camera.get("sources") if isinstance(camera.get("sources"), list) else []
    for source in sources:
        if not isinstance(source, dict):
            continue
        if source.get("enabled") is not True:
            continue
        if str(source.get("kind") or "").strip().lower() != "video":
            continue
        origin = source.get("origin") if isinstance(source.get("origin"), dict) else {}
        if origin.get("has_ptz") is True:
            return True
    return False


def _pan_tilt_zoom_state_from_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    pose = snapshot.get("pose") if isinstance(snapshot.get("pose"), dict) else {}
    last_command = (
        snapshot.get("last_command") if isinstance(snapshot.get("last_command"), dict) else {}
    )
    automatic_stop = snapshot.get("last_automatic_stop")
    # Only the receipt of the current command can explain this control epoch.
    expiry_stop = (
        isinstance(automatic_stop, dict)
        and automatic_stop.get("accepted") is True
        and automatic_stop.get("reason") == "lease_expired"
        and last_command.get("kind") == "stop"
        and bool(last_command.get("command_id"))
        and last_command["command_id"] == automatic_stop.get("command_id")
    )
    return {
        "pan": pose.get("pan"),
        "tilt": pose.get("tilt"),
        "zoom": pose.get("zoom"),
        "move_status": snapshot.get("move_status"),
        "preset_token": last_command.get("preset_token"),
        **({"lease_expiry_stop": True} if expiry_stop else {}),
        "geometry_safe": snapshot.get("geometry_safe") is True,
        "motion_epoch": _nonnegative_motion_epoch(snapshot.get("motion_epoch")),
        "motion_state": str(snapshot.get("motion_state") or "unknown").strip().lower(),
        "physical_updated_at": snapshot.get("physical_updated_at"),
        "source": "cameras.control.snapshot",
    }


def _packet_ptz_motion_epoch(packet: Packet) -> int:
    state = packet.payload.get("pan_tilt_zoom_state")
    state = state if isinstance(state, dict) else {}
    return _nonnegative_motion_epoch(state.get("motion_epoch"))


def _nonnegative_motion_epoch(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except Exception:
        return 0


def _motion_runtime_key(packet: Packet) -> str:
    stream_id = str(packet.stream_id or "").strip() or "-"
    return f"{stream_id}|ptz:{_packet_ptz_motion_epoch(packet)}"


def _prune_stale_motion_epochs(
    scene_key: str,
    *caches: dict[str, Any],
) -> None:
    stream_key, separator, _epoch = scene_key.rpartition("|ptz:")
    if not separator:
        return
    prefix = f"{stream_key}|ptz:"
    for cache in caches:
        for key in tuple(cache):
            if key != scene_key and key.startswith(prefix):
                cache.pop(key, None)


class CameraSourceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    camera_id: str = ""
    source_id: str = ""
    rtsp_url: str = ""
    username: str = ""
    password: str = ""
    backend: str = "auto"
    fps: float | None = Field(default=None, ge=1.0, le=60.0)
    keep_capture_when_gate_closed: bool = False
    observation_window_id: str = Field(default="", max_length=200)
    gate_min_observation_seconds: float = Field(default=0.0, ge=0.0, le=300.0, allow_inf_nan=False)
    observe_on_start: bool = False
    poll_interval_ms: int = Field(default=20, ge=1, le=250)

    @field_validator("camera_id", "source_id", "rtsp_url", "observation_window_id", mode="after")
    @classmethod
    def _trim(cls, value: str) -> str:
        return str(value or "").strip()

    @field_validator("backend", mode="after")
    @classmethod
    def _normalize_backend(cls, value: str) -> str:
        key = str(value or "").strip().lower()
        if key in {"opencv", "ffmpeg", "auto"}:
            return key
        if not key:
            return "auto"
        raise ValueError("backend must be one of: auto, opencv, ffmpeg")


class MotionMaskStroke(BaseModel):
    model_config = ConfigDict(extra="forbid")
    op: Literal["paint", "erase"] = "paint"
    points01: list[tuple[float, float]] = Field(default_factory=list)

    @field_validator("op")
    @classmethod
    def _normalize_op(cls, value: str) -> str:
        op = str(value or "").strip().lower()
        if op in {"paint", "erase"}:
            return op
        if not op:
            return "paint"
        raise ValueError("op must be one of: paint, erase")

    @field_validator("points01", mode="before")
    @classmethod
    def _normalize_points(cls, value: Any) -> Any:
        if value is None:
            return []
        if not isinstance(value, list):
            raise ValueError("points01 must be a list of (x, y) pairs")
        out: list[tuple[float, float]] = []
        for item in value:
            if isinstance(item, dict):
                try:
                    x = float(item.get("x"))
                    y = float(item.get("y"))
                except Exception as exc:  # noqa: BLE001
                    raise ValueError("points01 must contain x/y numbers") from exc
                out.append((_clamp01(x), _clamp01(y)))
                continue
            if isinstance(item, (list, tuple)) and len(item) >= 2:
                try:
                    x = float(item[0])
                    y = float(item[1])
                except Exception as exc:  # noqa: BLE001
                    raise ValueError("points01 must contain numeric (x, y) pairs") from exc
                out.append((_clamp01(x), _clamp01(y)))
                continue
            raise ValueError("points01 must contain (x, y) pairs")
        if len(out) > 50_000:
            out = out[:50_000]
        return out


class MotionGateConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    input_artifact_name: str = ""
    threshold: float = Field(default=0.010, ge=0.0, le=1.0)
    hold_seconds: float = Field(default=2.5, ge=0.0, le=120.0)
    activation_frames: int = Field(default=1, ge=1, le=100)
    emit_when_idle: bool = False
    mask_enabled: bool = False
    mask_mode: Literal["include", "exclude"] = "include"
    mask_brush_diameter01: float = Field(
        default=0.1,
        ge=0.002,
        le=0.25,
        description="Brush diameter relative to min(frame_width, frame_height).",
    )
    mask_strokes: list[MotionMaskStroke] = Field(default_factory=list)

    @field_validator("mask_mode")
    @classmethod
    def _normalize_mask_mode(cls, value: str) -> str:
        mode = str(value or "").strip().lower()
        if mode in {"include", "exclude"}:
            return mode
        if not mode:
            return "include"
        raise ValueError("mask_mode must be one of: include, exclude")

    @field_validator("mask_strokes", mode="after")
    @classmethod
    def _normalize_mask_strokes(cls, value: list[MotionMaskStroke]) -> list[MotionMaskStroke]:
        strokes = list(value or [])
        if len(strokes) > 1024:
            strokes = strokes[-1024:]
        return strokes


class MotionBgSubAdaptiveConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    input_artifact_name: str = ""
    backend: Literal["mog2", "knn"] = "mog2"
    threshold: float = Field(default=0.010, ge=0.0, le=1.0)
    threshold_low: float = Field(default=0.0075, ge=0.0, le=1.0)
    hold_seconds: float = Field(default=2.5, ge=0.0, le=120.0)
    activation_frames: int = Field(default=1, ge=1, le=100)
    filter_when_inactive: bool = True
    downscale_height: int = Field(default=180, ge=0, le=2160)
    history: int = Field(default=300, ge=1, le=10_000)
    learning_rate: float = Field(default=-1.0, ge=-1.0, le=1.0)
    detect_shadows: bool = True
    shadow_mode: Literal["exclude", "count"] = "exclude"
    var_threshold: float = Field(default=16.0, ge=0.0, le=2048.0)
    dist2_threshold: float = Field(default=400.0, ge=0.0, le=32_768.0)
    knn_samples: int = Field(default=2, ge=1, le=32)
    blur_kernel_size: int = Field(default=5, ge=0, le=63)
    morphology_open_px: int = Field(default=3, ge=0, le=63)
    morphology_close_px: int = Field(default=5, ge=0, le=63)
    min_blob_area_ratio: float = Field(default=0.0005, ge=0.0, le=1.0)
    max_blobs: int = Field(default=8, ge=1, le=64)
    mask_enabled: bool = False
    mask_mode: Literal["include", "exclude"] = "include"
    mask_brush_diameter01: float = Field(
        default=0.1,
        ge=0.002,
        le=0.25,
        description="Brush diameter relative to min(frame_width, frame_height).",
    )
    mask_strokes: list[MotionMaskStroke] = Field(default_factory=list)

    @field_validator("mask_mode")
    @classmethod
    def _normalize_mask_mode(cls, value: str) -> str:
        mode = str(value or "").strip().lower()
        if mode in {"include", "exclude"}:
            return mode
        if not mode:
            return "include"
        raise ValueError("mask_mode must be one of: include, exclude")

    @field_validator("mask_strokes", mode="after")
    @classmethod
    def _normalize_mask_strokes(cls, value: list[MotionMaskStroke]) -> list[MotionMaskStroke]:
        strokes = list(value or [])
        if len(strokes) > 1024:
            strokes = strokes[-1024:]
        return strokes

    @model_validator(mode="after")
    def _normalize_thresholds(self) -> MotionBgSubAdaptiveConfig:
        if float(self.threshold_low) > float(self.threshold):
            self.threshold_low = float(self.threshold)
        return self


class MotionSampleBgConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    input_artifact_name: str = ""
    backend: Literal["vibe_core", "pbas_lite"] = "pbas_lite"
    feature_mode: Literal["gray", "gray_gradient", "ycrcb_gradient"] = "gray_gradient"
    threshold: float = Field(default=0.010, ge=0.0, le=1.0)
    threshold_low: float = Field(default=0.0075, ge=0.0, le=1.0)
    hold_seconds: float = Field(default=2.5, ge=0.0, le=120.0)
    activation_frames: int = Field(default=1, ge=1, le=100)
    filter_when_inactive: bool = True
    downscale_height: int = Field(default=180, ge=0, le=2160)
    sample_count: int = Field(default=20, ge=4, le=128)
    min_matches: int = Field(default=2, ge=1, le=32)
    r_lower: float = Field(default=18.0, ge=1.0, le=255.0)
    r_scale: float = Field(default=5.0, ge=0.5, le=64.0)
    r_incdec: float = Field(default=0.05, ge=0.001, le=10.0)
    t_lower: float = Field(default=2.0, ge=1.0, le=512.0)
    t_upper: float = Field(default=200.0, ge=1.0, le=4096.0)
    t_inc: float = Field(default=1.0, ge=0.01, le=128.0)
    t_dec: float = Field(default=0.05, ge=0.001, le=10.0)
    enable_neighbor_propagation: bool = True
    warmup_frames: int = Field(default=30, ge=1, le=600)
    scene_reset_score: float = Field(default=0.60, ge=0.0, le=1.0)
    random_seed: int | None = Field(default=0, ge=0, le=2_147_483_647)
    morphology_open_px: int = Field(default=2, ge=0, le=63)
    morphology_close_px: int = Field(default=4, ge=0, le=63)
    min_blob_area_ratio: float = Field(default=0.0005, ge=0.0, le=1.0)
    max_blobs: int = Field(default=8, ge=1, le=64)
    mask_enabled: bool = False
    mask_mode: Literal["include", "exclude"] = "include"
    mask_brush_diameter01: float = Field(
        default=0.1,
        ge=0.002,
        le=0.25,
        description="Brush diameter relative to min(frame_width, frame_height).",
    )
    mask_strokes: list[MotionMaskStroke] = Field(default_factory=list)

    @field_validator("mask_mode")
    @classmethod
    def _normalize_mask_mode(cls, value: str) -> str:
        mode = str(value or "").strip().lower()
        if mode in {"include", "exclude"}:
            return mode
        if not mode:
            return "include"
        raise ValueError("mask_mode must be one of: include, exclude")

    @field_validator("mask_strokes", mode="after")
    @classmethod
    def _normalize_mask_strokes(cls, value: list[MotionMaskStroke]) -> list[MotionMaskStroke]:
        strokes = list(value or [])
        if len(strokes) > 1024:
            strokes = strokes[-1024:]
        return strokes

    @model_validator(mode="after")
    def _normalize_thresholds(self) -> MotionSampleBgConfig:
        if float(self.threshold_low) > float(self.threshold):
            self.threshold_low = float(self.threshold)
        if int(self.min_matches) > int(self.sample_count):
            self.min_matches = int(self.sample_count)
        if float(self.t_upper) < float(self.t_lower):
            self.t_upper = float(self.t_lower)
        return self


@dataclass(frozen=True, slots=True)
class YoloObject:
    tracking_id: str | None
    category: str
    confidence: float
    bbox01: tuple[float, float, float, float]
    source_anchor: dict[str, Any] | None = None


class YoloBackend(Protocol):
    def track_objects(
        self, frame: Any, *, categories: set[str] | None = None
    ) -> list[YoloObject]: ...

    def detect_objects(
        self, frame: Any, *, categories: set[str] | None = None
    ) -> list[YoloObject]: ...


@dataclass(frozen=True, slots=True)
class YoloBackendConfig:
    model_name: str
    confidence_threshold: float
    iou_threshold: float
    image_size: int
    device: str
    tracker: str


YoloEmitMode = Literal["events", "annotate"]


class _YoloBaseConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model_name: str = "yolo11n"
    confidence_threshold: float = Field(default=0.4, ge=0.0, le=1.0)
    iou_threshold: float = Field(default=0.6, ge=0.0, le=1.0)
    image_size: int = Field(default=640, ge=64, le=2048)
    device: str = ""
    tracker: str = "bytetrack"
    emit_mode: YoloEmitMode = Field(
        default="events",
        description=(
            "Controls what the operator emits. "
            "'events' outputs per-object lifecycle packets (and filters frames with no detections). "
            "'annotate' passes through the input packet and annotates it with detection fields."
        ),
    )
    categories: list[str] = Field(default_factory=list)
    max_objects_per_frame: int = Field(default=32, ge=1, le=512)
    inference_interval_seconds: float = Field(default=0.0, ge=0.0, le=60.0)
    default_interval_seconds: float = Field(default=0.2, ge=0.0, le=120.0)
    category_intervals_seconds: dict[str, float] = Field(default_factory=dict)

    @field_validator("categories")
    @classmethod
    def _normalize_categories(cls, value: list[str]) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for raw in value:
            category = str(raw or "").strip().lower()
            if not category or category in seen:
                continue
            out.append(category)
            seen.add(category)
        return out

    @field_validator("category_intervals_seconds")
    @classmethod
    def _normalize_category_intervals(cls, value: dict[str, float]) -> dict[str, float]:
        out: dict[str, float] = {}
        for category_raw, seconds_raw in dict(value or {}).items():
            category = str(category_raw or "").strip().lower()
            if not category:
                continue
            seconds = float(seconds_raw)
            if not math.isfinite(seconds) or seconds < 0.0:
                raise ValueError("Category interval must be a finite number >= 0")
            out[category] = seconds
        return out

    @field_validator("emit_mode", mode="before")
    @classmethod
    def _normalize_emit_mode(cls, value: Any) -> str:
        if value is None:
            return "events"
        mode = str(value or "").strip().lower()
        if mode in {"events", "event"}:
            return "events"
        if mode in {"annotate", "passthrough", "pass_through", "pass-through"}:
            return "annotate"
        raise ValueError("emit_mode must be one of: events, annotate")

    @field_validator("device", "tracker", "model_name")
    @classmethod
    def _trim_strings(cls, value: str) -> str:
        return str(value or "").strip()


class ObjectTrackingYOLOConfig(_YoloBaseConfig):
    close_after_seconds: float = Field(default=4.0, ge=0.05, le=300.0)
    emit_open_on_first: bool = True
    emit_close_on_lost: bool = True
    pause_when_gate_closed: bool = True
    max_paused_seconds: float = Field(
        default=900.0,
        ge=0.0,
        le=86_400.0,
        description="Failsafe: if gate stays closed for too long, force-close tracked objects. Set 0 to disable.",
    )


class ObjectDetectionYOLOConfig(_YoloBaseConfig):
    emit_open_and_close: bool = True


@dataclass(frozen=True, slots=True)
class ResolvedCameraSource:
    rtsp_url: str
    fps: float
    camera_id: str
    camera_name: str
    source_id: str
    source_name: str
    view_id: str
    role: str
    clock_domain: str
    transport: str
    used_ingest: bool
    ingest_mode: str = "direct"
    centralizer_server_id: str = ""
    ingest_path: str = ""
    ingest_warnings: tuple[str, ...] = ()
    ingest_blocking_errors: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class _ResolvedCameraStream:
    rtsp_url: str
    username: str
    password: str


class _CameraSourcePendingError(RuntimeError):
    """Transient source-resolution error while camera settings/config are converging."""

    def __init__(
        self,
        message: str,
        *,
        ingest_mode: str = "",
        centralizer_server_id: str = "",
        ingest_path: str = "",
        ingest_warnings: tuple[str, ...] = (),
        ingest_blocking_errors: tuple[str, ...] = (),
    ) -> None:
        super().__init__(message)
        self.ingest_mode = ingest_mode
        self.centralizer_server_id = centralizer_server_id
        self.ingest_path = ingest_path
        self.ingest_warnings = ingest_warnings
        self.ingest_blocking_errors = ingest_blocking_errors


class _CameraSourceTransientError(RuntimeError):
    """Transient runtime error while the source is retrying capture startup/recovery."""


def _onvif_gate_stream_id(config: OnvifStateGateConfig, context: Any) -> str:
    configured = str(config.stream_id or "").strip()
    if configured:
        return configured
    camera_id = str(config.camera_id or "").strip() or "camera"
    topic = str(config.topic or "").strip().replace("/", ":") or "state"
    item_name = str(config.item_name or "").strip() or "value"
    return f"onvif_gate:{camera_id}:{topic}:{item_name}:{context.pipeline_name}:{context.node_id}"


def _onvif_event_stream_id(
    config: OnvifEventSourceConfig, context: Any, event: dict[str, Any]
) -> str:
    configured = str(config.stream_id or "").strip()
    if configured:
        return configured
    camera_id = (
        str(config.camera_id or "").strip() or str(event.get("camera_id") or "").strip() or "camera"
    )
    topic = str(event.get("topic") or "").strip().replace("/", ":") or "event"
    return f"onvif_event:{camera_id}:{topic}:{context.pipeline_name}:{context.node_id}"


def _onvif_event_bool(event: dict[str, Any], item_name: str = "") -> bool | None:
    value, _item_name = _onvif_event_bool_with_item(event, item_name=item_name)
    return value


def _onvif_event_bool_with_item(
    event: dict[str, Any], item_name: str = ""
) -> tuple[bool | None, str]:
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    wanted = str(item_name or "").strip()
    values: list[tuple[str, Any]] = []
    if wanted:
        values.append((wanted, data.get(wanted)))
    else:
        values.extend((str(key or "").strip(), value) for key, value in data.items())
    for key, value in values:
        if isinstance(value, bool):
            return value, key
        text = str(value or "").strip().lower()
        if text in {"1", "true", "yes", "on"}:
            return True, key
        if text in {"0", "false", "no", "off"}:
            return False, key
    return None, wanted


def _onvif_event_dict_key(value: Any) -> tuple[tuple[str, str], ...]:
    if not isinstance(value, dict):
        return ()
    return tuple(sorted((str(key or ""), str(item or "")) for key, item in value.items()))


def _onvif_event_state_key(event: dict[str, Any], *, item_name: str) -> tuple[Any, ...]:
    return (
        str(event.get("camera_id") or "").strip(),
        str(event.get("qualified_topic") or event.get("topic") or "").strip(),
        str(item_name or "").strip(),
        _onvif_event_dict_key(event.get("source")),
        _onvif_event_dict_key(event.get("key")),
    )


def _onvif_gate_telemetry_ts(payload: dict[str, Any]) -> float:
    try:
        ts_s = float(payload.get("evaluated_at_ts") or 0.0)
    except Exception:
        ts_s = 0.0
    if math.isfinite(ts_s) and ts_s > 0.0:
        return ts_s
    return time.time()


class OnvifStateGateRuntime(SourceOperatorRuntime):
    def __init__(self, config: dict[str, Any], dependencies: PipelineRuntimeDependencies) -> None:
        self._config = OnvifStateGateConfig.model_validate(config)
        self._dependencies = dependencies
        self._last_open: bool | None = None
        self._last_observation_state = None
        self._last_raw_active: bool | None = None
        self._hold_until_ts = 0.0
        self._last_telemetry_open: bool | None = None
        self._last_telemetry_ts = 0.0
        self._session: int | None = None
        self._pulse_sequence = 0
        self._started_at = time.time()
        self._activation_sequence = 0
        self._activation_session = None
        self._activation_until = 0.0
        self._activation_topic = ""

    async def produce(self, context) -> Packet | None:  # noqa: ANN001
        gate_open, payload = await self._resolve_gate_state()
        if self._config.activation_events:
            hint_open, hint_known = await self._resolve_activation_hints()
            payload.update(activation_hint_open=hint_open, activation_hints_available=hint_known,
                           activation_hint_topic=self._activation_topic or None,
                           activation_hint_semantics="visual_attention_only")
            if hint_open or (not hint_known and self._config.fail_open):
                gate_open = True
                payload["reason"] = "activation_hint" if hint_open else "activation_hints_unavailable"
        self._observe_gate_telemetry(context, gate_open=gate_open, payload=payload)
        state = (gate_open, payload.get("known"), payload.get("available"), payload.get("value"), payload.get("reason"))
        if self._last_observation_state == state:
            return None
        lifecycle = Lifecycle.UPDATE if self._last_open == gate_open else Lifecycle.OPEN if gate_open else Lifecycle.CLOSE
        self._last_observation_state = state
        self._last_open = gate_open
        return Packet.create(
            stream_id=_onvif_gate_stream_id(self._config, context),
            lifecycle=lifecycle,
            payload={
                "gate_open": bool(gate_open),
                "camera_id": self._config.camera_id,
                "onvif": payload,
            },
            metadata={
                "camera_id": self._config.camera_id,
                "onvif_gate_open": bool(gate_open),
            },
        )

    async def idle_sleep(self, context) -> None:  # noqa: ANN001
        await context.sleep(max(0.1, float(self._config.poll_interval_ms) / 1000.0))

    async def _resolve_activation_hints(self) -> tuple[bool, bool]:
        try:
            raw = await self._dependencies.services.call("cameras.onvif_events.recent_events",
                camera_id=self._config.camera_id, after_sequence=self._activation_sequence, limit=64)
        except Exception:
            self._activation_until = 0.0
            return False, False
        if raw.get("session") != self._activation_session:
            self._activation_until = 0.0
            self._activation_session = raw.get("session")
        if not raw.get("available") or raw.get("gap"):
            self._activation_sequence = int(raw.get("last_sequence") or self._activation_sequence)
            self._activation_until = 0.0
            return False, False
        now, clock = time.time(), time.monotonic()
        for event in raw.get("events", []):
            sequence = int(event.get("sequence") or 0)
            if sequence <= self._activation_sequence:
                continue
            self._activation_sequence = sequence
            receipt = event.get("received_at_ts")
            if (type(receipt) not in (int, float) or not math.isfinite(receipt)
                    or not self._started_at <= receipt <= now
                    or str(event.get("operation") or "").lower() != "changed"
                    or event.get("session", raw.get("session")) != raw.get("session")):
                continue
            if event.get("is_property") is True and event.get("state_accepted") is False:
                continue
            for selection in self._config.activation_events:
                if any(event.get(key, {}) != wanted for key, wanted in (
                    ("topic", selection.topic), ("qualified_topic", selection.qualified_topic),
                    ("source", selection.source), ("key", selection.key),
                )):
                    continue
                value, _ = _onvif_event_bool_with_item(event, item_name=selection.item_name)
                if value is not self._config.open_when:
                    continue
                # Undeclared events wake visual inspection; they never assert a subject/category state.
                self._activation_until = max(self._activation_until,
                    clock + self._config.hold_seconds - (now - receipt))
                self._activation_topic = selection.topic
                break
        return clock < self._activation_until, True

    def _observe_gate_telemetry(
        self, context: Any, *, gate_open: bool, payload: dict[str, Any]
    ) -> None:
        observe_numeric = getattr(context, "observe_telemetry_numeric", None)
        if not callable(observe_numeric):
            return
        ts_s = _onvif_gate_telemetry_ts(payload)
        state_changed = self._last_telemetry_open is None or self._last_telemetry_open != bool(
            gate_open
        )
        due = (ts_s - float(self._last_telemetry_ts or 0.0)) >= _ONVIF_GATE_TELEMETRY_INTERVAL_S
        if not state_changed and not due:
            return
        self._last_telemetry_open = bool(gate_open)
        self._last_telemetry_ts = ts_s
        try:
            observe_numeric(METRIC_ONVIF_GATE_OPEN, 1.0 if gate_open else 0.0, now_s=ts_s)
        except Exception:
            pass

    async def _resolve_gate_state(self) -> tuple[bool, dict[str, Any]]:
        now = time.time()
        clock = time.monotonic()
        payload: dict[str, Any] = {
            "topic": self._config.topic,
            "qualified_topic": self._config.qualified_topic,
            "source": self._config.source,
            "key": self._config.key,
            "item_name": self._config.item_name,
            "open_when": bool(self._config.open_when),
            "fail_open": bool(self._config.fail_open),
            "hold_seconds": float(self._config.hold_seconds),
            "evaluated_at_ts": now,
        }
        services = self._dependencies.services
        if self._config.mode == "pulse":
            return await self._resolve_pulse_window(services, now=now, clock=clock, payload=payload)
        if services is None:
            self._last_raw_active = False
            self._hold_until_ts = 0.0
            gate_open = bool(self._config.fail_open)
            payload.update(
                {
                    "known": False,
                    "value": None,
                    "matched": False,
                    "reason": "services_unavailable",
                    "error": "Pipeline services are unavailable",
                }
            )
            return gate_open, payload

        try:
            raw = await services.call(
                "cameras.onvif_events.snapshot",
                camera_id=self._config.camera_id,
                topic=self._config.topic,
                item_name=self._config.item_name,
                **({"qualified_topic": self._config.qualified_topic, "source": self._config.source,
                    "key": self._config.key} if self._config.qualified_topic or self._config.source is not None
                    or self._config.key is not None else {}),
            )
        except Exception as exc:  # noqa: BLE001
            self._last_raw_active = False
            self._hold_until_ts = 0.0
            gate_open = bool(self._config.fail_open)
            payload.update(
                {
                    "known": False,
                    "value": None,
                    "matched": False,
                    "reason": "onvif_events_service_error",
                    "error": f"{exc.__class__.__name__}: {exc}",
                }
            )
            return gate_open, payload

        snapshot = raw if isinstance(raw, dict) else {}
        session = snapshot.get("session")
        if session is not None and session != self._session:
            self._last_raw_active = False
            self._hold_until_ts = 0.0
            self._session = session
        known = bool(snapshot.get("known"))
        available = bool(snapshot.get("available"))
        error = str(snapshot.get("error") or "").strip()
        value = snapshot.get("value")
        matched = available and known and isinstance(value, bool) and value == bool(self._config.open_when)
        if not available or not known or not isinstance(value, bool):
            self._hold_until_ts = 0.0
            gate_open = bool(self._config.fail_open)
            reason = "onvif_unavailable" if not available else "unknown"
        elif matched:
            self._hold_until_ts = 0.0
            gate_open = True
            reason = "matched"
        else:
            if self._last_raw_active is True and float(self._config.hold_seconds) > 0.0:
                self._hold_until_ts = max(
                    self._hold_until_ts, clock + float(self._config.hold_seconds)
                )
            inactive_age = snapshot.get("last_inactive_age_seconds")
            active_age = snapshot.get("last_active_age_seconds")
            if self._config.open_when and isinstance(inactive_age, (int, float)) and isinstance(active_age, (int, float)):
                # Retain a short activation even when both edges arrived between operator polls.
                if active_age <= inactive_age + self._config.hold_seconds and inactive_age < self._config.hold_seconds:
                    self._hold_until_ts = max(self._hold_until_ts, clock + self._config.hold_seconds - inactive_age)
            active_ts = snapshot.get("last_active_ts")
            if inactive_age is None and self._config.open_when and isinstance(active_ts, (float, int)) and 0 <= now - active_ts < self._config.hold_seconds:
                self._hold_until_ts = max(self._hold_until_ts, clock + self._config.hold_seconds - (now - active_ts))
            gate_open = bool(self._hold_until_ts and clock < self._hold_until_ts)
            reason = "hold" if gate_open else ("unknown" if not known else "not_matched")
        self._last_raw_active = bool(matched)
        payload.update(
            {
                "known": known,
                "available": available,
                "value": value if isinstance(value, bool) else None,
                "matched": bool(matched),
                "reason": reason,
                "label": str(snapshot.get("label") or "").strip(),
                "last_event_ts": snapshot.get("last_event_ts"),
                "last_changed_ts": snapshot.get("last_changed_ts"),
                "hold_remaining_seconds": max(0.0, self._hold_until_ts - clock),
                "error": error,
            }
        )
        return gate_open, payload

    async def _resolve_pulse_window(self, services, *, now: float, clock: float, payload: dict) -> tuple[bool, dict]:
        try:
            raw = await services.call("cameras.onvif_events.recent_events", camera_id=self._config.camera_id,
                                      after_sequence=self._pulse_sequence, limit=64)
        except Exception:
            self._hold_until_ts = 0.0
            return self._config.fail_open, {**payload, "reason": "onvif_unavailable", "known": False}
        if raw.get("session") != self._session:
            self._hold_until_ts = 0.0
            self._session = raw.get("session")
        if not raw.get("available") or raw.get("gap"):
            self._pulse_sequence = int(raw.get("last_sequence") or self._pulse_sequence)
            self._hold_until_ts = 0.0
            return self._config.fail_open, {**payload, "reason": "unknown", "known": False}
        descriptors = raw.get("occurrence_descriptors")
        if isinstance(descriptors, list) and not any(item.get("topic") == self._config.topic
                and (not self._config.qualified_topic or item.get("qualified_topic") == self._config.qualified_topic)
                and (not self._config.item_name or item.get("item_name") == self._config.item_name) for item in descriptors):
            self._hold_until_ts = 0.0
            return self._config.fail_open, {**payload, "reason": "unknown", "known": False}
        for event in raw.get("events", []):
            sequence = int(event.get("sequence") or 0)
            if sequence <= self._pulse_sequence:
                continue
            self._pulse_sequence = sequence
            receipt = event.get("received_at_ts")
            if not isinstance(receipt, (int, float)) or not self._started_at <= receipt <= now:
                continue
            if event.get("is_property") is not False or event.get("session", raw.get("session")) != raw.get("session"):
                continue
            if str(event.get("operation") or "").lower() in {"initialized", "deleted"}:
                continue
            if event.get("topic") != self._config.topic or (self._config.qualified_topic and event.get("qualified_topic") != self._config.qualified_topic):
                continue
            if not self._config.qualified_topic and event.get("ambiguous_topic"):
                continue
            if any(wanted is not None and event.get(key, {}) != wanted for key, wanted in (
                ("source", self._config.source), ("key", self._config.key))):
                continue
            data = event.get("data", {})
            if self._config.item_name and self._config.item_name not in data:
                continue
            value, _ = _onvif_event_bool_with_item(event, item_name=self._config.item_name)
            if value is not None and value != self._config.open_when:
                continue
            age = event.get("received_age_seconds")
            if not isinstance(age, (int, float)) or not math.isfinite(age) or age < 0:
                age = now - receipt
            self._hold_until_ts = max(self._hold_until_ts, clock + self._config.hold_seconds - age)
        opened = clock < self._hold_until_ts
        return opened, {**payload, "mode": "pulse", "known": True, "reason": "hold" if opened else "not_matched",
                        "hold_remaining_seconds": max(0.0, self._hold_until_ts - clock)}


class OnvifEventSourceRuntime(SourceOperatorRuntime):
    _MAX_BOOLEAN_STATE_KEYS = 512

    def __init__(self, config: dict[str, Any], dependencies: PipelineRuntimeDependencies) -> None:
        self._config = OnvifEventSourceConfig.model_validate(config)
        self._dependencies = dependencies
        self._started_at = time.time()
        self._last_sequence = 0
        self._pending: list[Packet] = []
        self._last_boolean_values: dict[tuple[Any, ...], bool] = {}
        self._session: int | None = None

    async def produce(self, context) -> Packet | None:  # noqa: ANN001
        if self._pending:
            return self._pending.pop(0)

        services = self._dependencies.services
        if services is None:
            return None
        try:
            raw = await services.call(
                "cameras.onvif_events.recent_events",
                camera_id=self._config.camera_id,
                after_sequence=self._last_sequence,
                limit=64,
            )
        except Exception:
            return None
        snapshot = raw if isinstance(raw, dict) else {}
        if not snapshot.get("available", True) or snapshot.get("gap"):
            self._last_boolean_values.clear()
            self._last_sequence = int(snapshot.get("last_sequence") or self._last_sequence)
            return None
        if snapshot.get("session") != self._session:
            self._last_boolean_values.clear()
        self._session = snapshot.get("session")
        events = snapshot.get("events") if isinstance(snapshot.get("events"), list) else []
        max_seen = self._last_sequence
        for event_raw in events:
            event = event_raw if isinstance(event_raw, dict) else {}
            try:
                sequence = int(event.get("sequence") or 0)
            except Exception:
                sequence = 0
            if sequence <= max_seen:
                continue
            max_seen = sequence
            if event.get("session", self._session) != self._session:
                continue
            # A live source must not replay the manager's pre-start history as
            # new activity. Receipt time is local evidence, not camera capture time.
            received_at = event.get("received_at_ts")
            if (isinstance(received_at, bool) or not isinstance(received_at, (int, float))
                    or not math.isfinite(received_at)
                    or not self._started_at <= received_at <= time.time()):
                continue
            if not self._matches_event(event):
                continue
            value, item_name = self._event_boolean_value(event)
            if value is not None and event.get("is_property") is True and event.get("state_accepted") is False:
                continue
            if self._is_duplicate_boolean_event(event, item_name=item_name, value=value):
                continue
            self._pending.append(self._packet_for_event(event, context, boolean_value=value))
        self._last_sequence = max_seen
        if self._pending:
            return self._pending.pop(0)
        return None

    async def produce_batch(self, context) -> list[Packet]:
        """Drain one manager batch without issuing another poll after its last event."""
        first = await self.produce(context)
        packets = ([first] if first is not None else []) + self._pending
        self._pending = []
        return packets

    async def idle_sleep(self, context) -> None:  # noqa: ANN001
        await context.sleep(max(0.1, float(self._config.poll_interval_ms) / 1000.0))

    def _matches_event(self, event: dict[str, Any]) -> bool:
        filters = list(self._config.event_filters or [])
        if not filters:
            return True
        topic = str(event.get("topic") or "").strip()
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        for item in filters:
            wanted_topic = str(item.topic or "").strip()
            wanted_item = str(item.item_name or "").strip()
            if item.qualified_topic and item.qualified_topic != event.get("qualified_topic"):
                continue
            if item.source is not None and item.source != event.get("source", {}):
                continue
            if item.key is not None and item.key != event.get("key", {}):
                continue
            if not item.qualified_topic and event.get("ambiguous_topic"):
                continue
            if wanted_topic and wanted_topic != topic:
                continue
            if wanted_item and wanted_item not in data:
                continue
            return True
        return False

    def _event_boolean_value(self, event: dict[str, Any]) -> tuple[bool | None, str]:
        item_name = ""
        filters = list(self._config.event_filters or [])
        if len(filters) == 1:
            item_name = str(filters[0].item_name or "").strip()
        return _onvif_event_bool_with_item(event, item_name=item_name)

    def _is_duplicate_boolean_event(
        self, event: dict[str, Any], *, item_name: str, value: bool | None
    ) -> bool:
        if value is None or event.get("is_property") is False:
            return False
        key = _onvif_event_state_key(event, item_name=item_name)
        operation = str(event.get("operation") or "").lower()
        if operation == "deleted":
            self._last_boolean_values.pop(key, None)
            return False
        previous = self._last_boolean_values.get(key)
        if previous is value:
            return True
        self._last_boolean_values[key] = value
        if len(self._last_boolean_values) > self._MAX_BOOLEAN_STATE_KEYS:
            oldest_key = next(iter(self._last_boolean_values))
            self._last_boolean_values.pop(oldest_key, None)
        return False

    def _packet_for_event(
        self, event: dict[str, Any], context: Any, *, boolean_value: bool | None
    ) -> Packet:
        value = boolean_value
        operation = str(event.get("operation") or "").strip().lower()
        lifecycle = Lifecycle.UPDATE
        if event.get("is_property") is False:
            lifecycle = Lifecycle.UPDATE
        elif value is True:
            lifecycle = Lifecycle.OPEN
        elif value is False or operation == "deleted":
            lifecycle = Lifecycle.CLOSE
        payload = {
            "camera_id": self._config.camera_id,
            "onvif_event": {
                "camera_id": self._config.camera_id,
                **event,
                "boolean_value": value,
            },
        }
        return Packet.create(
            stream_id=_onvif_event_stream_id(self._config, context, event),
            lifecycle=lifecycle,
            payload=payload,
            metadata={"camera_id": self._config.camera_id},
        )


class CameraSourceRuntime(SourceOperatorRuntime):
    def __init__(self, config: dict[str, Any], dependencies: PipelineRuntimeDependencies) -> None:
        self._config = CameraSourceConfig.model_validate(config)
        self._dependencies = dependencies
        self._capture_service = get_global_camera_capture_service()
        self._capture_owner_id = f"camera.source:{uuid.uuid4().hex}"
        self._lease_id = ""
        self._grabber: Any | None = None
        self._last_ts = 0.0
        self._frame_interval_seconds = 0.0
        self._next_frame_monotonic = 0.0
        self._camera_name = ""
        self._camera_id = ""
        self._source_id = ""
        self._source_name = ""
        self._view_id = ""
        self._source_role = ""
        self._clock_domain = ""
        self._transport = "rtsp"
        self._source_uses_ingest = False
        self._ingest_mode = "direct"
        self._centralizer_server_id = ""
        self._ingest_path = ""
        self._ingest_warnings: tuple[str, ...] = ()
        self._ingest_blocking_errors: tuple[str, ...] = ()
        self._gate_open = True
        self._gate_known = False
        self._gate_attached = False
        self._onvif_gate_attached = False
        self._native_observation = None
        self._gate_waiting_first_frame = False
        self._gate_opened_at_ts = 0.0
        self._gate_observation_until = 0.0
        self._initial_observation_started = False
        self._waiting_for_source_config = False
        self._last_wait_log_monotonic = 0.0
        self._source_health_id = ""
        self._ptz_guard_required: bool | None = None
        self._source_has_ptz = False
        self._ptz_device_id = ""
        self._ptz_settings_refresh_after_monotonic = 0.0
        self._ptz_settings_refresh_interval_s = 5.0
        self._ptz_physical_refresh_interval_s = 0.25

    async def _ensure_grabber(self, context) -> None:  # noqa: ANN001
        if self._grabber is not None:
            return
        try:
            lease = await self._capture_service.open(
                CameraCaptureRequest(
                    owner_id=self._capture_owner_id,
                    camera_id=self._config.camera_id,
                    source_id=self._config.source_id,
                    rtsp_url=self._config.rtsp_url,
                    username=self._config.username,
                    password=self._config.password,
                    backend=self._config.backend,
                    fps=self._config.fps,
                    pipeline_name=str(getattr(context, "pipeline_name", "") or ""),
                    node_id=str(getattr(context, "node_id", "") or ""),
                ),
                self._dependencies,
            )
        except CameraCaptureTransientError as exc:
            raise _CameraSourceTransientError(str(exc)) from exc
        resolved = lease.resolved
        self._frame_interval_seconds = 1.0 / float(resolved.fps)
        self._waiting_for_source_config = False
        self._camera_id = resolved.camera_id
        self._camera_name = resolved.camera_name
        self._source_id = resolved.source_id
        self._source_name = resolved.source_name
        self._view_id = resolved.view_id
        self._source_role = resolved.role
        self._clock_domain = resolved.clock_domain
        self._transport = resolved.transport
        self._source_uses_ingest = bool(resolved.used_ingest)
        self._ingest_mode = resolved.ingest_mode
        self._centralizer_server_id = resolved.centralizer_server_id
        self._ingest_path = resolved.ingest_path
        self._ingest_warnings = tuple(resolved.ingest_warnings)
        self._ingest_blocking_errors = tuple(resolved.ingest_blocking_errors)
        self._lease_id = lease.lease_id
        self._grabber = lease.grabber

    async def _uses_ptz_geometry_guard(self) -> bool:
        now = time.monotonic()
        if (
            self._ptz_guard_required is not None
            and now < self._ptz_settings_refresh_after_monotonic
        ):
            return self._ptz_guard_required
        camera_id = self._camera_id or str(self._config.camera_id or "").strip()
        if not camera_id:
            self._ptz_guard_required = False
            self._ptz_device_id = ""
            self._ptz_settings_refresh_after_monotonic = now + self._ptz_settings_refresh_interval_s
            return False
        store = self._dependencies.config_store
        if store is None or not callable(getattr(store, "get_settings", None)):
            self._ptz_guard_required = False
            self._ptz_device_id = ""
            self._ptz_settings_refresh_after_monotonic = now + self._ptz_settings_refresh_interval_s
            return False
        try:
            settings = await store.get_settings()
            extensions = getattr(settings, "extensions", None)
            extension_settings = (
                extensions.get("com.toposync.cameras", {}) if isinstance(extensions, dict) else {}
            )
            camera = _raw_camera_device(extension_settings, camera_id=camera_id)
            source = get_camera_source(camera, source_id=self._source_id or self._config.source_id, kind="video")
            self._source_has_ptz = camera_source_has_ptz(source)
            guard_required = _camera_ptz_capability_confirmed(camera)
            self._ptz_guard_required = guard_required
            self._ptz_device_id = camera_id if guard_required else ""
        except Exception:
            if self._ptz_guard_required is None:
                self._ptz_guard_required = False
                self._ptz_device_id = ""
        self._ptz_settings_refresh_after_monotonic = now + self._ptz_settings_refresh_interval_s
        return self._ptz_guard_required

    async def _refresh_ptz_geometry(self) -> dict[str, Any] | None:
        """Finish any due device I/O before sampling the decoder's latest frame."""
        if not await self._uses_ptz_geometry_guard():
            return None
        services = self._dependencies.services
        device = self._ptz_device_id
        now = time.monotonic()
        if not device or services is None or now < _PTZ_PHYSICAL_REFRESH_AFTER_BY_DEVICE.get(device, 0.0):
            return None
        # Other lenses must not queue a second read during slow device I/O.
        # The controller's minimum interval starts when the read completes.
        _PTZ_PHYSICAL_REFRESH_AFTER_BY_DEVICE[device] = math.inf
        try:
            refreshed = await services.call(
                "cameras.control.snapshot",
                camera_id=self._camera_id or str(self._config.camera_id or "").strip(),
                source_id=self._source_id or str(self._config.source_id or "").strip() or None,
                ptz_device_id=device,
                include_readiness=False,
                refresh_physical=True,
            )
        except Exception:
            refreshed = None
        finally:
            _PTZ_PHYSICAL_REFRESH_AFTER_BY_DEVICE[device] = time.monotonic() + self._ptz_physical_refresh_interval_s
        if not isinstance(refreshed, dict):
            _PTZ_PHYSICAL_REFRESH_AFTER_BY_DEVICE[device] = 0.0
            return {"geometry_safe": False, "motion_state": "unknown"}
        return refreshed

    async def _ptz_geometry_snapshot(self, refreshed: dict[str, Any] | None) -> dict[str, Any] | None:
        """Fence the sampled image against the current controller, without more device I/O."""
        if not self._ptz_guard_required:
            return None
        services = self._dependencies.services
        unknown = {"geometry_safe": False, "motion_state": "unknown", "motion_epoch": 0}
        if not self._ptz_device_id or services is None:
            return unknown
        try:
            snapshot = await services.call(
                "cameras.control.snapshot",
                ptz_device_id=self._ptz_device_id,
                include_readiness=False,
                refresh_physical=False,
            )
        except Exception:
            return unknown
        if not isinstance(snapshot, dict):
            return unknown
        if refreshed is not None:
            # A camera move during sampling or a failed refresh must never be
            # hidden by a subsequent stable (possibly cached) controller state.
            epoch = snapshot.get("motion_epoch")
            if (type(epoch) is not int or epoch < 0 or type(refreshed.get("motion_epoch")) is not int
                    or refreshed["motion_epoch"] != epoch
                    or refreshed.get("ptz_device_id") != snapshot.get("ptz_device_id")):
                return {**unknown, "motion_epoch": _nonnegative_motion_epoch(epoch)}
            if refreshed.get("geometry_safe") is not True:
                return refreshed
        return snapshot

    def _reset_gate_window(self) -> None:
        self._gate_open = False
        self._gate_known = False
        self._gate_waiting_first_frame = False
        self._gate_observation_until = 0.0
        self._onvif_gate_attached = False
        self._native_observation = None

    async def _consume_gate_packets(self, context) -> None:  # noqa: ANN001
        gate_channel = context.inputs.get("gate")
        if gate_channel is None:
            if self._gate_attached:
                self._reset_gate_window()
                self._gate_attached = False
            self._gate_open = True
            return

        if not self._gate_attached:
            self._reset_gate_window()
            self._gate_attached = True

        if self._config.observe_on_start and not self._initial_observation_started:
            self._initial_observation_started = True
            self._gate_waiting_first_frame = True
            self._gate_opened_at_ts = time.time()
            self._gate_observation_until = time.monotonic() + 30.0

        # When a gate input is connected, the safe default is "closed" until we receive the first signal.
        if not self._gate_known:
            self._gate_open = False

        while True:
            result = await gate_channel.get(timeout_s=0.0, cancel_event=context.cancel_event)
            if not result.accepted:
                break
            packet = result.item
            if packet is None:
                continue

            value = packet.payload.get("gate_open")
            event_gate = packet.payload.get("event_gate")
            if event_gate is not None:
                if (
                    not isinstance(event_gate, dict)
                    or not isinstance(value, bool)
                    or packet.payload.get("camera_id") != self._config.camera_id
                    or packet.payload.get("camera_source_id") != self._config.source_id
                ):
                    self._reset_gate_window()
                    continue
                if event_gate.get("reset") is True:
                    self._reset_gate_window()

            self._native_observation = None
            self._onvif_gate_attached = isinstance(packet.payload.get("onvif"), dict)
            if self._onvif_gate_attached:
                self._native_observation = {key: packet.payload["onvif"][key] for key in (
                    "known", "available", "value", "reason", "evaluated_at_ts", "topic", "qualified_topic", "item_name", "source", "key",
                ) if key in packet.payload["onvif"]}
            if isinstance(value, bool):
                if value and (not self._gate_known or not self._gate_open) and self._config.gate_min_observation_seconds:
                    self._gate_waiting_first_frame = True
                    self._gate_opened_at_ts = time.time()
                    # Bound acquisition when the source never delivers a usable frame.
                    self._gate_observation_until = time.monotonic() + 30.0
                self._gate_open = value
                self._gate_known = True
                continue

            if packet.lifecycle == Lifecycle.OPEN:
                self._gate_open = True
                self._gate_known = True
                continue
            if packet.lifecycle == Lifecycle.CLOSE:
                self._gate_open = False
                self._gate_known = True
                continue

    def _event_gate_open(self) -> bool:
        return self._gate_open or time.monotonic() < self._gate_observation_until

    def _capture_gate_open(self) -> bool:
        return (self._event_gate_open() or self._config.keep_capture_when_gate_closed
                or self._visual_observation_retained())

    def _visual_observation_retained(self) -> bool:
        if not self._config.observation_window_id:
            return False
        return get_global_observation_window_store().active((
            self._camera_id or self._config.camera_id,
            self._source_id or self._config.source_id,
            self._config.observation_window_id,
        ))

    async def _stop_grabber_if_needed(self) -> None:
        if self._grabber is None:
            return
        self._grabber = None
        self._source_uses_ingest = False
        self._ingest_path = ""
        lease_id = self._lease_id
        self._lease_id = ""
        if lease_id:
            await self._capture_service.release(lease_id)
        self._last_ts = 0.0
        self._next_frame_monotonic = 0.0

    def _capture_metrics_snapshot(self) -> dict[str, Any]:
        if self._grabber is None:
            return {}
        try:
            payload = dataclasses.asdict(self._grabber.metrics_snapshot())
        except Exception:
            return {}
        return payload if isinstance(payload, dict) else {}

    def _source_health_key(self, context) -> str:  # noqa: ANN001
        camera_id = self._camera_id or str(self._config.camera_id or "").strip()
        self._source_health_id = source_health_source_id(
            pipeline_name=str(getattr(context, "pipeline_name", "") or ""),
            node_id=str(getattr(context, "node_id", "") or ""),
            camera_id=camera_id,
            camera_source_id=self._source_id or str(self._config.source_id or "").strip(),
            rtsp_url=str(self._config.rtsp_url or "").strip(),
        )
        return self._source_health_id

    def _record_source_health(
        self,
        context,  # noqa: ANN001
        *,
        status: str | None = None,
        metrics: dict[str, Any] | None = None,
        last_error: str | None = None,
        frame_ts: float | None = None,
    ) -> dict[str, Any]:
        store = get_global_source_health_store()
        source_id = self._source_health_key(context)
        camera_id = self._camera_id or str(self._config.camera_id or "").strip()
        if frame_ts is not None and frame_ts > 0.0:
            record = store.record_frame(
                source_id=source_id,
                camera_id=camera_id,
                camera_source_id=self._source_id,
                camera_source_name=self._source_name,
                camera_name=self._camera_name,
                pipeline_name=str(getattr(context, "pipeline_name", "") or ""),
                node_id=str(getattr(context, "node_id", "") or ""),
                configured_backend=str(self._config.backend or "auto"),
                rtsp_transport=self._transport or "rtsp",
                used_ingest=self._source_uses_ingest,
                ingest_mode=self._ingest_mode,
                centralizer_server_id=self._centralizer_server_id,
                ingest_path=self._ingest_path,
                ingest_warnings=self._ingest_warnings,
                ingest_blocking_errors=self._ingest_blocking_errors,
                frame_ts=float(frame_ts),
                metrics=metrics,
            )
        else:
            record = store.record_tick(
                source_id=source_id,
                camera_id=camera_id,
                camera_source_id=self._source_id,
                camera_source_name=self._source_name,
                camera_name=self._camera_name,
                pipeline_name=str(getattr(context, "pipeline_name", "") or ""),
                node_id=str(getattr(context, "node_id", "") or ""),
                configured_backend=str(self._config.backend or "auto"),
                rtsp_transport=self._transport or "rtsp",
                used_ingest=self._source_uses_ingest,
                ingest_mode=self._ingest_mode,
                centralizer_server_id=self._centralizer_server_id,
                ingest_path=self._ingest_path,
                ingest_warnings=self._ingest_warnings,
                ingest_blocking_errors=self._ingest_blocking_errors,
                status=status,  # type: ignore[arg-type]
                last_error=last_error,
                metrics=metrics,
            )
        node_metrics = getattr(context, "metrics", None)
        if node_metrics is not None:
            if last_error:
                node_metrics.unavailable_reason = "camera_source_unavailable"
            elif status == "idle" or (frame_ts is not None and frame_ts > 0):
                node_metrics.unavailable_reason = None
        return record.as_dict()

    async def produce(self, context) -> Packet | None:  # noqa: ANN001
        await self._consume_gate_packets(context)
        if not self._capture_gate_open():
            self._record_source_health(context, status="idle")
            await self._stop_grabber_if_needed()
            return None

        # Another consumer can raise the shared decoder cadence without raising ours.
        if self._grabber is not None and time.monotonic() < self._next_frame_monotonic:
            # The controller can be due before the next frame. Use that idle
            # time without emitting early or increasing a slow source's poll rate.
            # A failed read (no deadline) is retried only on a frame request.
            due = _PTZ_PHYSICAL_REFRESH_AFTER_BY_DEVICE.get(self._ptz_device_id, 0.0)
            if (self._ptz_guard_required and self._frame_interval_seconds <= self._ptz_physical_refresh_interval_s
                    and 0 < due <= time.monotonic()):
                await self._refresh_ptz_geometry()
            return None

        try:
            self._record_source_health(context, status="starting")
            await self._ensure_grabber(context)
        except _CameraSourcePendingError as exc:
            self._waiting_for_source_config = True
            if exc.ingest_mode:
                self._ingest_mode = exc.ingest_mode
                self._centralizer_server_id = exc.centralizer_server_id
                self._ingest_path = exc.ingest_path
                self._ingest_warnings = exc.ingest_warnings
                self._ingest_blocking_errors = exc.ingest_blocking_errors
            self._record_source_health(context, status="starting", last_error=str(exc))
            now = time.monotonic()
            if (now - self._last_wait_log_monotonic) >= 5.0:
                context.logger.warning(
                    "Node '%s' waiting for camera settings (camera_id=%s): %s",
                    context.node_id,
                    str(self._config.camera_id or "").strip() or "-",
                    str(exc),
                )
                self._last_wait_log_monotonic = now
            return None
        except _CameraSourceTransientError as exc:
            self._waiting_for_source_config = True
            self._record_source_health(context, status="starting", last_error=str(exc))
            now = time.monotonic()
            if (now - self._last_wait_log_monotonic) >= 5.0:
                context.logger.warning(
                    "Node '%s' camera source startup is retrying (camera_id=%s): %s",
                    context.node_id,
                    str(self._config.camera_id or "").strip() or "-",
                    str(exc),
                )
                self._last_wait_log_monotonic = now
            return None
        if self._grabber is None:
            return None
        self._waiting_for_source_config = False
        requested_at = time.monotonic()
        refreshed = await self._refresh_ptz_geometry()
        capture_frame = await self._capture_service.get_latest(
            self._lease_id, min_frame_ts=self._last_ts
        )
        if capture_frame.released:
            self._grabber = None
            self._lease_id = ""
            self._last_ts = 0.0
            self._next_frame_monotonic = 0.0
        frame = capture_frame.frame
        frame_ts = capture_frame.frame_ts
        if frame is None or not frame_ts:
            return None
        if not capture_frame.fresh:
            return None
        if self._gate_waiting_first_frame:
            published_at = capture_frame.capture_evidence.get("published_at")
            if isinstance(published_at, (int, float)) and published_at < self._gate_opened_at_ts:
                return None
            self._gate_waiting_first_frame = False
            self._gate_observation_until = time.monotonic() + self._config.gate_min_observation_seconds
        self._record_source_health(context, frame_ts=float(frame_ts), metrics=dict(capture_frame.metrics))
        self._last_ts = frame_ts
        self._next_frame_monotonic += self._frame_interval_seconds
        if self._next_frame_monotonic <= requested_at:
            self._next_frame_monotonic = requested_at + self._frame_interval_seconds

        ptz_snapshot = await self._ptz_geometry_snapshot(refreshed)
        ptz_state = (
            _pan_tilt_zoom_state_from_snapshot(ptz_snapshot) if ptz_snapshot is not None else None
        )
        # A missing or inconclusive PTZ status must never be interpreted as a
        # stable pose.  It also must not turn a healthy camera into a silent
        # pipeline: downstream mapping observes ``geometry_safe`` and fails
        # closed for world/pose-bound geometry, while raw frame telemetry and
        # non-geometric analysis continue to flow.

        height = int(capture_frame.height)
        width = int(capture_frame.width)
        stream_suffix = (
            ":".join(item for item in (self._camera_id, self._source_id) if item) or "adhoc"
        )
        capture_metrics = dict(capture_frame.metrics)
        from toposync.runtime.pipelines.image_geometry import image_geometry

        media = build_media_descriptor(modality="video", ts=float(frame_ts), width=width, height=height)
        if getattr(capture_frame, "host_observation_time", False):
            media["time_reference"] = {"kind": "host_observation"}
        frame_artifacts = {
            MAIN_ARTIFACT_NAME: Artifact(
                name=MAIN_ARTIFACT_NAME,
                data=frame,
                mime_type="image/raw",
                metadata={
                    "source": "camera.source",
                    "image_geometry": image_geometry(width, height, capture_frame.capture_evidence),
                    "width": width,
                    "height": height,
                },
            ),
        }
        event_gate_open = self._event_gate_open()
        return Packet.create(
            stream_id=f"camera:{stream_suffix}",
            lifecycle=Lifecycle.UPDATE,
            payload={
                "source": build_source_descriptor(
                    device_id=self._camera_id or "",
                    source_id=self._source_id or "",
                    source_name=self._source_name or "",
                    view_id=self._view_id or "",
                    role=self._source_role or "",
                    kind="camera",
                    modality="video",
                    name=self._camera_name or "",
                    transport=self._transport or "rtsp",
                    clock_domain=self._clock_domain or "",
                ),
                "media": media,
                "frame_ts": float(frame_ts),
                "camera_id": self._camera_id or None,
                "camera_name": self._camera_name or None,
                "camera_source_id": self._source_id or None,
                "camera_source_name": self._source_name or None,
                "view_id": self._view_id or None,
                "frame_width": width,
                "frame_height": height,
                "capture": capture_metrics,
                "capture_evidence": dict(capture_frame.capture_evidence),
                **({"native_observation": dict(self._native_observation)} if self._native_observation is not None else {}),
                **({"pan_tilt_zoom_state": ptz_state} if ptz_state is not None else {}),
            },
            artifacts=frame_artifacts,
            metadata={
                "source": "camera.source",
                "camera_id": self._camera_id or None,
                "camera_name": self._camera_name or None,
                "camera_source_id": self._source_id or None,
                "capture_backend": str(capture_metrics.get("backend") or ""),
                "source_status": str(capture_metrics.get("source_status") or ""),
                "visual_observation_retained": self._visual_observation_retained(),
                "ptz_view_requires_qualification": self._source_has_ptz,
                **({"event_gate_open": event_gate_open} if self._gate_attached else {}),
                **({"onvif_gate_open": event_gate_open,
                    "onvif_signal_open": self._gate_open,
                    "onvif_observation_retained": not self._gate_open and event_gate_open}
                   if self._onvif_gate_attached else {}),
                **(
                    {
                        "ptz_motion_epoch": int(ptz_state.get("motion_epoch") or 0),
                        "ptz_geometry_safe": ptz_state.get("geometry_safe") is True,
                    }
                    if ptz_state is not None
                    else {}
                ),
            },
        )

    async def idle_sleep(self, context) -> None:  # noqa: ANN001
        if not self._capture_gate_open():
            # Avoid a tight loop when the gate is closed.
            await context.sleep(max(0.05, float(self._config.poll_interval_ms) / 1000.0))
            return
        sleep_s = max(0.001, float(self._config.poll_interval_ms) / 1000.0)
        remaining = self._next_frame_monotonic - time.monotonic()
        if self._grabber is not None and remaining > 0.0:
            sleep_s = min(sleep_s, max(0.001, remaining))
        if self._waiting_for_source_config:
            sleep_s = max(0.25, sleep_s)
        await context.sleep(sleep_s)

    async def shutdown(self) -> None:
        await self._stop_grabber_if_needed()


class ObservationHoldConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    window_id: str = Field(default="observation", min_length=1, max_length=200)
    hold_seconds: float = Field(default=15.0, gt=0.0, le=300.0, allow_inf_nan=False)


class ObservationHoldRuntime(TransformOperatorRuntime):
    def __init__(self, config: dict[str, Any]):
        self._config = ObservationHoldConfig.model_validate(config)
        self._owner = uuid.uuid4().hex
        self._store = get_global_observation_window_store()
        self._captures = {}
        self._closed_subjects = ClosedSubjectLedger()

    async def process_packet(self, packet: Packet, context) -> list[Packet]:  # noqa: ANN001
        camera_id, source_id = resolve_source_device_id(packet), resolve_source_id(packet)
        subject = packet.payload.get("subject")
        if not camera_id or not source_id or not isinstance(subject, dict) or not subject.get("id"):
            return [packet]
        key = (str(packet.payload.get("source_stream_id") or packet.stream_id), camera_id, str(subject["id"]))
        if self._closed_subjects.observe(key, subject, retain=False):
            return [packet]
        previous = self._captures.get(key)
        evidence = packet.payload.get("capture_evidence")
        if packet.lifecycle == Lifecycle.CLOSE:
            if previous and isinstance(evidence, dict) and (
                evidence.get("capture_instance"), evidence.get("generation")
            ) != previous[:2]:
                return [packet]
            self._closed_subjects.close(key, subject)
            self._captures.pop(key, None)
            self._store.release(self._owner, key)
            return [packet]
        freshness = resolve_frame_freshness(packet, now_unix=time.time())
        age = freshness.age_seconds
        if age is None or age >= self._config.hold_seconds:
            return [packet]
        capture = (evidence["capture_instance"], evidence["generation"], evidence["sequence"], evidence["published_at"])
        if previous and (capture[3] < previous[3] or (capture[0] == previous[0] and (
            capture[1] < previous[1] or (capture[1] == previous[1] and capture[2] <= previous[2])
        ))):
            return [packet]
        if self._closed_subjects.capacity_reached or (previous is None and len(self._captures) >= 4096):
            if not getattr(self, "_capacity_reported", False):
                context.metrics.record_error(RuntimeError("Visual observation retention capacity reached"))
                self._capacity_reported = True
            return [packet]
        if self._closed_subjects.observe(key, subject):
            return [packet]
        self._captures[key] = capture
        self._store.retain((camera_id, source_id, self._config.window_id), self._owner, key,
                           seconds=self._config.hold_seconds - age)
        return [packet]

    async def shutdown(self) -> None:
        self._store.release(self._owner)
        self._captures.clear()
        self._closed_subjects.clear()


def _resolve_motion_roi(
    *,
    mask_enabled: bool,
    mask_strokes: list[MotionMaskStroke],
    mask_mode: str,
    mask_brush_diameter01: float,
    roi_cache_by_key: dict[str, dict[str, Any]],
    frame: Any,
    key: str,
) -> tuple[Any | None, float | None]:
    if not mask_enabled or not mask_strokes:
        return None, None
    shape = getattr(frame, "shape", None)
    if not shape or len(shape) < 2:
        return None, None
    try:
        height = int(shape[0])
        width = int(shape[1])
    except Exception:
        return None, None
    if height <= 1 or width <= 1:
        return None, None

    cached = roi_cache_by_key.get(key)
    if cached is not None and cached.get("w") == width and cached.get("h") == height:
        roi = cached.get("mask")
        total = cached.get("total")
        if roi is None or not total:
            return None, None
        try:
            return roi, float(total)
        except Exception:
            return roi, None

    try:
        import cv2  # type: ignore
    except Exception:
        cv2 = None  # type: ignore[assignment]
    try:
        import numpy as np  # type: ignore
    except Exception:
        np = None  # type: ignore[assignment]

    if cv2 is None or np is None:
        roi_cache_by_key[key] = {"w": width, "h": height, "mask": None, "total": 0}
        return None, None

    diameter_px = int(round(float(mask_brush_diameter01) * float(min(width, height))))
    diameter_px = max(1, min(256, diameter_px))
    thickness = diameter_px
    radius = max(1, diameter_px // 2)

    painted = np.zeros((height, width), dtype=np.uint8)
    for stroke in mask_strokes:
        try:
            op = str(getattr(stroke, "op", "paint") or "paint").strip().lower()
        except Exception:
            op = "paint"
        color = 255 if op != "erase" else 0
        points01 = getattr(stroke, "points01", None)
        if not isinstance(points01, list) or not points01:
            continue
        pts: list[tuple[int, int]] = []
        for x01, y01 in points01:
            x = int(round(_clamp01(float(x01)) * float(max(1, width - 1))))
            y = int(round(_clamp01(float(y01)) * float(max(1, height - 1))))
            pts.append((x, y))
        if not pts:
            continue
        if len(pts) == 1:
            cv2.circle(painted, pts[0], radius, color, thickness=-1, lineType=cv2.LINE_AA)
            continue
        prev = pts[0]
        cv2.circle(painted, prev, radius, color, thickness=-1, lineType=cv2.LINE_AA)
        for cur in pts[1:]:
            cv2.line(painted, prev, cur, color, thickness=thickness, lineType=cv2.LINE_AA)
            prev = cur
        cv2.circle(painted, prev, radius, color, thickness=-1, lineType=cv2.LINE_AA)

    total_pixels = int(width * height)
    try:
        painted_nonzero = int(cv2.countNonZero(painted))
    except Exception:
        painted_nonzero = 0

    allowed_mask = None
    allowed_total = 0
    if painted_nonzero > 0:
        if str(mask_mode or "include").strip().lower() == "exclude":
            if painted_nonzero < total_pixels:
                allowed_mask = cv2.bitwise_not(painted)
                allowed_total = total_pixels - painted_nonzero
        else:
            allowed_mask = painted
            allowed_total = painted_nonzero

    roi_cache_by_key[key] = {
        "w": width,
        "h": height,
        "mask": allowed_mask,
        "total": int(allowed_total),
    }
    if allowed_mask is None or allowed_total <= 0:
        return None, None
    return allowed_mask, float(allowed_total)


def _schedule_input_snapshot_for_motion(
    *,
    dependencies: PipelineRuntimeDependencies,
    packet: Packet,
    context: Any,
    frame: Any,
) -> None:
    snapshot_store = getattr(dependencies, "pipeline_snapshot_store", None)
    if snapshot_store is None or packet.lifecycle == Lifecycle.CLOSE:
        return

    camera_id = resolve_source_device_id(packet)
    source_id = camera_id or str(packet.stream_id or "").strip() or "-"
    occurrences = getattr(context, "stats_node_occurrences", None)
    if isinstance(occurrences, (list, tuple)) and occurrences:
        for pipeline_name, node_id in occurrences:
            snapshot_store.schedule_input_snapshot(
                context=context,
                packet_created_at=float(packet.created_at),
                pipeline_name=str(pipeline_name or ""),
                node_id=str(node_id or ""),
                source_id=source_id,
                image=frame,
                interval_seconds=60.0,
                fmt="png",
                jpeg_quality=85,
            )
        return

    snapshot_store.schedule_input_snapshot(
        context=context,
        packet_created_at=float(packet.created_at),
        pipeline_name=str(getattr(context, "pipeline_name", "") or ""),
        node_id=str(getattr(context, "node_id", "") or ""),
        source_id=source_id,
        image=frame,
        interval_seconds=60.0,
        fmt="png",
        jpeg_quality=85,
    )


def _observe_motion_score(*, packet: Packet, context: Any, score: float) -> None:
    observe_numeric = getattr(context, "observe_telemetry_numeric", None)
    if callable(observe_numeric):
        try:
            observe_numeric(
                METRIC_MOTION_SCORE,
                float(score),
                now_s=_packet_ts_seconds(packet),
                packet=packet,
            )
        except Exception:
            pass


def _resolve_motion_activity(
    *,
    state_by_key: dict[str, dict[str, Any]],
    key: str,
    detected: bool,
    activation_frames: int,
    hold_seconds: float,
    now: float,
) -> tuple[bool, bool]:
    state = state_by_key.setdefault(key, {"active_frames": 0, "hold_until": 0.0})
    if detected:
        state["active_frames"] = int(state.get("active_frames", 0)) + 1
    else:
        state["active_frames"] = 0

    detected_active = bool(detected) and int(state.get("active_frames", 0)) >= int(
        activation_frames
    )
    if detected_active:
        state["hold_until"] = float(now) + float(hold_seconds)
    hold_until = float(state.get("hold_until", 0.0) or 0.0)
    hold_active = float(now) <= hold_until
    active = bool(detected_active) or hold_active
    return bool(active), bool(hold_active)


class MotionGateRuntime(TransformOperatorRuntime):
    def __init__(self, config: dict[str, Any], dependencies: PipelineRuntimeDependencies) -> None:
        parsed = MotionGateConfig.model_validate(config)
        self._dependencies = dependencies
        self._input_artifact_name = str(parsed.input_artifact_name or "").strip()
        self._threshold = float(parsed.threshold)
        self._hold_seconds = float(parsed.hold_seconds)
        self._activation_frames = int(parsed.activation_frames)
        self._emit_when_idle = bool(parsed.emit_when_idle)
        self._mask_enabled = bool(parsed.mask_enabled)
        self._mask_mode = str(parsed.mask_mode or "include").strip().lower() or "include"
        self._mask_brush_diameter01 = float(parsed.mask_brush_diameter01)
        self._mask_strokes = list(parsed.mask_strokes or [])
        self._detector_by_key: dict[str, MotionDetector] = {}
        self._state_by_key: dict[str, dict[str, Any]] = {}
        self._roi_cache_by_key: dict[str, dict[str, Any]] = {}

    def _resolve_roi(self, frame: Any, *, key: str) -> tuple[Any | None, float | None]:
        return _resolve_motion_roi(
            mask_enabled=self._mask_enabled,
            mask_strokes=self._mask_strokes,
            mask_mode=self._mask_mode,
            mask_brush_diameter01=self._mask_brush_diameter01,
            roi_cache_by_key=self._roi_cache_by_key,
            frame=frame,
            key=key,
        )

    async def process_packet(self, packet: Packet, context) -> list[Packet]:  # noqa: ANN001
        _artifact_name, frame = resolve_image_artifact_for_data(
            packet,
            input_artifact_name=self._input_artifact_name,
        )
        if frame is None:
            return []
        if isinstance(frame, (bytes, bytearray, memoryview)):
            return []

        _schedule_input_snapshot_for_motion(
            dependencies=self._dependencies,
            packet=packet,
            context=context,
            frame=frame,
        )

        scene_key = _motion_runtime_key(packet)
        _prune_stale_motion_epochs(
            scene_key,
            self._detector_by_key,
            self._state_by_key,
            self._roi_cache_by_key,
        )
        roi_mask, roi_total = self._resolve_roi(frame, key=scene_key)

        key = scene_key
        detector = self._detector_by_key.get(key)
        if detector is None:
            detector = MotionDetector(threshold=self._threshold)
            self._detector_by_key[key] = detector

        run_blocking = getattr(context, "run_blocking", None)
        if callable(run_blocking):
            motion = await run_blocking(
                detector.process, frame, roi_mask=roi_mask, roi_total=roi_total
            )
        else:
            motion = await asyncio.to_thread(
                detector.process, frame, roi_mask=roi_mask, roi_total=roi_total
            )
        _observe_motion_score(packet=packet, context=context, score=float(motion.score))
        now = time.monotonic()
        state = self._state_by_key.setdefault(key, {"active_frames": 0, "hold_until": 0.0})

        if motion.active:
            state["active_frames"] = int(state.get("active_frames", 0)) + 1
            if state["active_frames"] >= self._activation_frames:
                state["hold_until"] = now + self._hold_seconds
        else:
            state["active_frames"] = 0

        hold_until = float(state.get("hold_until", 0.0) or 0.0)
        gate_open = bool(motion.active) or now <= hold_until or packet.metadata.get("onvif_gate_open") is True
        if not gate_open and not self._emit_when_idle:
            return []

        payload = dict(packet.payload)
        payload["motion"] = {
            "artifact_name": _artifact_name,
            "image_geometry": packet.artifacts[_artifact_name].metadata.get("image_geometry"),
            "capture_evidence": packet.payload.get("capture_evidence"),
            "frame_ts": packet.payload.get("frame_ts"),
            "active": bool(motion.active),
            "score": float(motion.score),
            "bboxes01": [list(bbox) for bbox in motion.bboxes01],
            "bboxes_truncated": motion.bboxes_truncated,
            "latency_ms": float(motion.last_latency_ms),
            "fps": float(motion.fps),
            "hold_active": now <= hold_until,
        }
        metadata = dict(packet.metadata)
        metadata["motion_gate_open"] = gate_open
        return [replace(packet, payload=payload, metadata=metadata)]


class MotionBgSubAdaptiveRuntime(TransformOperatorRuntime):
    def __init__(self, config: dict[str, Any], dependencies: PipelineRuntimeDependencies) -> None:
        parsed = MotionBgSubAdaptiveConfig.model_validate(config)
        self._dependencies = dependencies
        self._input_artifact_name = str(parsed.input_artifact_name or "").strip()
        self._backend = str(parsed.backend or "mog2").strip().lower() or "mog2"
        self._threshold = float(parsed.threshold)
        self._threshold_low = float(parsed.threshold_low)
        self._hold_seconds = float(parsed.hold_seconds)
        self._activation_frames = int(parsed.activation_frames)
        self._filter_when_inactive = bool(parsed.filter_when_inactive)
        self._downscale_height = int(parsed.downscale_height)
        self._history = int(parsed.history)
        self._learning_rate = float(parsed.learning_rate)
        self._detect_shadows = bool(parsed.detect_shadows)
        self._shadow_mode = str(parsed.shadow_mode or "exclude").strip().lower() or "exclude"
        self._var_threshold = float(parsed.var_threshold)
        self._dist2_threshold = float(parsed.dist2_threshold)
        self._knn_samples = int(parsed.knn_samples)
        self._blur_kernel_size = int(parsed.blur_kernel_size)
        self._morphology_open_px = int(parsed.morphology_open_px)
        self._morphology_close_px = int(parsed.morphology_close_px)
        self._min_blob_area_ratio = float(parsed.min_blob_area_ratio)
        self._max_blobs = int(parsed.max_blobs)
        self._mask_enabled = bool(parsed.mask_enabled)
        self._mask_mode = str(parsed.mask_mode or "include").strip().lower() or "include"
        self._mask_brush_diameter01 = float(parsed.mask_brush_diameter01)
        self._mask_strokes = list(parsed.mask_strokes or [])
        self._detector_by_key: dict[str, AdaptiveBackgroundMotionDetector] = {}
        self._state_by_key: dict[str, dict[str, Any]] = {}
        self._roi_cache_by_key: dict[str, dict[str, Any]] = {}

    def _resolve_roi(self, frame: Any, *, key: str) -> tuple[Any | None, float | None]:
        return _resolve_motion_roi(
            mask_enabled=self._mask_enabled,
            mask_strokes=self._mask_strokes,
            mask_mode=self._mask_mode,
            mask_brush_diameter01=self._mask_brush_diameter01,
            roi_cache_by_key=self._roi_cache_by_key,
            frame=frame,
            key=key,
        )

    def _build_detector(self) -> AdaptiveBackgroundMotionDetector:
        return AdaptiveBackgroundMotionDetector(
            backend=self._backend,
            history=self._history,
            learning_rate=self._learning_rate,
            detect_shadows=self._detect_shadows,
            shadow_mode=self._shadow_mode,
            var_threshold=self._var_threshold,
            dist2_threshold=self._dist2_threshold,
            knn_samples=self._knn_samples,
            blur_kernel_size=self._blur_kernel_size,
            morphology_open_px=self._morphology_open_px,
            morphology_close_px=self._morphology_close_px,
            min_blob_area_ratio=self._min_blob_area_ratio,
            max_blobs=self._max_blobs,
            threshold=self._threshold,
            threshold_low=self._threshold_low,
            downscale_height=self._downscale_height,
        )

    async def process_packet(self, packet: Packet, context) -> list[Packet]:  # noqa: ANN001
        _artifact_name, frame = resolve_image_artifact_for_data(
            packet,
            input_artifact_name=self._input_artifact_name,
        )
        if frame is None or isinstance(frame, (bytes, bytearray, memoryview)):
            return []

        _schedule_input_snapshot_for_motion(
            dependencies=self._dependencies,
            packet=packet,
            context=context,
            frame=frame,
        )

        stream_key = _motion_runtime_key(packet)
        _prune_stale_motion_epochs(
            stream_key,
            self._detector_by_key,
            self._state_by_key,
            self._roi_cache_by_key,
        )
        roi_mask, roi_total = self._resolve_roi(frame, key=stream_key)

        detector = self._detector_by_key.get(stream_key)
        if detector is None:
            detector = self._build_detector()
            self._detector_by_key[stream_key] = detector

        run_blocking = getattr(context, "run_blocking", None)
        if callable(run_blocking):
            motion = await run_blocking(
                detector.process, frame, roi_mask=roi_mask, roi_total=roi_total
            )
        else:
            motion = await asyncio.to_thread(
                detector.process, frame, roi_mask=roi_mask, roi_total=roi_total
            )

        _observe_motion_score(packet=packet, context=context, score=float(motion.score))

        now = time.monotonic()
        active, hold_active = _resolve_motion_activity(
            state_by_key=self._state_by_key,
            key=stream_key,
            detected=bool(motion.detected),
            activation_frames=self._activation_frames,
            hold_seconds=self._hold_seconds,
            now=now,
        )

        if not active and self._filter_when_inactive:
            return []

        payload = dict(packet.payload)
        payload["motion_bgsub_adaptive"] = {
            "family": "bgsub_adaptive",
            "backend": self._backend,
            "active": bool(active),
            "detected": bool(motion.detected),
            "hold_active": bool(hold_active),
            "score": float(motion.score),
            "score_norm": float(motion.score_norm),
            "threshold": float(motion.threshold),
            "threshold_low": float(motion.threshold_low),
            "bboxes01": [list(bbox) for bbox in motion.bboxes01],
            "latency_ms": float(motion.last_latency_ms),
            "fps": float(motion.fps),
            "components": dict(motion.components),
        }
        return [replace(packet, payload=payload)]


class MotionSampleBgRuntime(TransformOperatorRuntime):
    def __init__(self, config: dict[str, Any], dependencies: PipelineRuntimeDependencies) -> None:
        parsed = MotionSampleBgConfig.model_validate(config)
        self._dependencies = dependencies
        self._input_artifact_name = str(parsed.input_artifact_name or "").strip()
        self._backend = str(parsed.backend or "pbas_lite").strip().lower() or "pbas_lite"
        self._feature_mode = (
            str(parsed.feature_mode or "gray_gradient").strip().lower() or "gray_gradient"
        )
        self._threshold = float(parsed.threshold)
        self._threshold_low = float(parsed.threshold_low)
        self._hold_seconds = float(parsed.hold_seconds)
        self._activation_frames = int(parsed.activation_frames)
        self._filter_when_inactive = bool(parsed.filter_when_inactive)
        self._downscale_height = int(parsed.downscale_height)
        self._sample_count = int(parsed.sample_count)
        self._min_matches = int(parsed.min_matches)
        self._r_lower = float(parsed.r_lower)
        self._r_scale = float(parsed.r_scale)
        self._r_incdec = float(parsed.r_incdec)
        self._t_lower = float(parsed.t_lower)
        self._t_upper = float(parsed.t_upper)
        self._t_inc = float(parsed.t_inc)
        self._t_dec = float(parsed.t_dec)
        self._enable_neighbor_propagation = bool(parsed.enable_neighbor_propagation)
        self._warmup_frames = int(parsed.warmup_frames)
        self._scene_reset_score = float(parsed.scene_reset_score)
        self._random_seed = parsed.random_seed
        self._morphology_open_px = int(parsed.morphology_open_px)
        self._morphology_close_px = int(parsed.morphology_close_px)
        self._min_blob_area_ratio = float(parsed.min_blob_area_ratio)
        self._max_blobs = int(parsed.max_blobs)
        self._mask_enabled = bool(parsed.mask_enabled)
        self._mask_mode = str(parsed.mask_mode or "include").strip().lower() or "include"
        self._mask_brush_diameter01 = float(parsed.mask_brush_diameter01)
        self._mask_strokes = list(parsed.mask_strokes or [])
        self._detector_by_key: dict[str, SampleBackgroundMotionDetector] = {}
        self._state_by_key: dict[str, dict[str, Any]] = {}
        self._roi_cache_by_key: dict[str, dict[str, Any]] = {}

    def _resolve_roi(self, frame: Any, *, key: str) -> tuple[Any | None, float | None]:
        return _resolve_motion_roi(
            mask_enabled=self._mask_enabled,
            mask_strokes=self._mask_strokes,
            mask_mode=self._mask_mode,
            mask_brush_diameter01=self._mask_brush_diameter01,
            roi_cache_by_key=self._roi_cache_by_key,
            frame=frame,
            key=key,
        )

    def _build_detector(self) -> SampleBackgroundMotionDetector:
        return SampleBackgroundMotionDetector(
            backend=self._backend,
            feature_mode=self._feature_mode,
            sample_count=self._sample_count,
            min_matches=self._min_matches,
            r_lower=self._r_lower,
            r_scale=self._r_scale,
            r_incdec=self._r_incdec,
            t_lower=self._t_lower,
            t_upper=self._t_upper,
            t_inc=self._t_inc,
            t_dec=self._t_dec,
            enable_neighbor_propagation=self._enable_neighbor_propagation,
            warmup_frames=self._warmup_frames,
            scene_reset_score=self._scene_reset_score,
            random_seed=self._random_seed,
            morphology_open_px=self._morphology_open_px,
            morphology_close_px=self._morphology_close_px,
            min_blob_area_ratio=self._min_blob_area_ratio,
            max_blobs=self._max_blobs,
            threshold=self._threshold,
            threshold_low=self._threshold_low,
            downscale_height=self._downscale_height,
        )

    async def process_packet(self, packet: Packet, context) -> list[Packet]:  # noqa: ANN001
        _artifact_name, frame = resolve_image_artifact_for_data(
            packet,
            input_artifact_name=self._input_artifact_name,
        )
        if frame is None or isinstance(frame, (bytes, bytearray, memoryview)):
            return []

        _schedule_input_snapshot_for_motion(
            dependencies=self._dependencies,
            packet=packet,
            context=context,
            frame=frame,
        )

        stream_key = _motion_runtime_key(packet)
        _prune_stale_motion_epochs(
            stream_key,
            self._detector_by_key,
            self._state_by_key,
            self._roi_cache_by_key,
        )
        roi_mask, roi_total = self._resolve_roi(frame, key=stream_key)

        detector = self._detector_by_key.get(stream_key)
        if detector is None:
            detector = self._build_detector()
            self._detector_by_key[stream_key] = detector

        run_blocking = getattr(context, "run_blocking", None)
        if callable(run_blocking):
            motion = await run_blocking(
                detector.process, frame, roi_mask=roi_mask, roi_total=roi_total
            )
        else:
            motion = await asyncio.to_thread(
                detector.process, frame, roi_mask=roi_mask, roi_total=roi_total
            )

        _observe_motion_score(packet=packet, context=context, score=float(motion.score))

        now = time.monotonic()
        active, hold_active = _resolve_motion_activity(
            state_by_key=self._state_by_key,
            key=stream_key,
            detected=bool(motion.detected),
            activation_frames=self._activation_frames,
            hold_seconds=self._hold_seconds,
            now=now,
        )

        if not active and self._filter_when_inactive:
            return []

        payload = dict(packet.payload)
        payload["motion_sample_bg"] = {
            "family": "sample_bg",
            "backend": self._backend,
            "feature_mode": self._feature_mode,
            "active": bool(active),
            "detected": bool(motion.detected),
            "hold_active": bool(hold_active),
            "score": float(motion.score),
            "score_norm": float(motion.score_norm),
            "threshold": float(motion.threshold),
            "threshold_low": float(motion.threshold_low),
            "bboxes01": [list(bbox) for bbox in motion.bboxes01],
            "latency_ms": float(motion.last_latency_ms),
            "fps": float(motion.fps),
            "components": dict(motion.components),
        }
        return [replace(packet, payload=payload)]


@dataclass(slots=True)
class _TrackingState:
    tracking_id: str
    tracker_track_id: str | None
    correlation_id: str
    stream_id: str
    source_stream_id: str
    category: str
    confidence: float
    bbox01: tuple[float, float, float, float]
    source_anchor: dict[str, Any] | None = None
    opened: bool = False
    last_seen_monotonic: float = 0.0
    last_seen_pause_total: float = 0.0
    last_emit_monotonic: float = 0.0


class _BaseYoloRuntime(TransformOperatorRuntime):
    def __init__(
        self,
        config: _YoloBaseConfig,
        dependencies: PipelineRuntimeDependencies,
        *,
        operator_id: str,
        backend_factory: Callable[[YoloBackendConfig], YoloBackend] | None = None,
    ) -> None:
        self._config = config
        self._dependencies = dependencies
        self._operator_id = str(operator_id or "").strip() or "vision.track"
        self._backend: YoloBackend | None = None
        self._backend_factory = backend_factory
        self._categories_set = set(config.categories)
        self._last_inference_by_stream: dict[str, float] = {}
        self._last_emit_by_category: dict[str, float] = {}
        self._telemetry_top_k = _read_env_int(
            "TOPOSYNC_TELEMETRY_YOLO_TOP_K", 3, min_value=1, max_value=16
        )

    def _ensure_backend(self) -> YoloBackend:
        if self._backend is not None:
            return self._backend
        backend_factory = self._backend_factory or _default_yolo_backend_factory
        backend = backend_factory(
            YoloBackendConfig(
                model_name=self._config.model_name,
                confidence_threshold=float(self._config.confidence_threshold),
                iou_threshold=float(self._config.iou_threshold),
                image_size=int(self._config.image_size),
                device=self._config.device,
                tracker=self._config.tracker,
            ),
        )
        self._backend = backend
        return backend

    def _category_interval_seconds(self, category: str) -> float:
        category_key = str(category or "").strip().lower()
        if category_key in self._config.category_intervals_seconds:
            return float(self._config.category_intervals_seconds[category_key])
        return float(self._config.default_interval_seconds)

    def _throttle_key(self, *, source_stream_id: str, category: str) -> str:
        return f"{source_stream_id}|{str(category or '').strip().lower()}"

    def _normalize_objects(
        self, raw_objects: list[YoloObject], *, packet: Packet
    ) -> list[YoloObject]:
        crop_bbox01 = _read_frame_crop_bbox01(packet, selected_artifact_name=MAIN_ARTIFACT_NAME)
        warp = _read_frame_warp(packet, selected_artifact_name=MAIN_ARTIFACT_NAME)
        import numpy as np
        from toposync.runtime.pipelines.image_geometry import geometry_matrix, source_pixels
        artifact = packet.artifacts.get(MAIN_ARTIFACT_NAME)
        geometry = artifact.metadata.get("image_geometry") if artifact else None
        objects: list[YoloObject] = []
        for raw in raw_objects:
            category = str(raw.category or "").strip().lower()
            if not category:
                continue
            if self._categories_set and category not in self._categories_set:
                continue
            bbox = raw.bbox01
            anchor = None
            if geometry is not None:
                try:
                    height, width = artifact.data.shape[:2]
                    matrix = geometry_matrix(geometry, width, height)
                    x1, y1, x2, y2 = bbox
                    points = source_pixels([[x1 * (width - 1), y1 * (height - 1)],
                        [x2 * (width - 1), y1 * (height - 1)], [x2 * (width - 1), y2 * (height - 1)],
                        [x1 * (width - 1), y2 * (height - 1)], [((x1 + x2) / 2) * (width - 1), y2 * (height - 1)]], matrix)
                    points /= np.asarray(geometry["source_size"]) - 1
                    bbox = (*points[:4].min(axis=0), *points[:4].max(axis=0))
                    anchor = {"uv": points[4].tolist(), "capture_evidence": geometry.get("capture_evidence")}
                except (ValueError, TypeError, AttributeError, np.linalg.LinAlgError):
                    continue
            elif warp is not None:
                unwarped = _unwarp_bbox01(bbox, warp)
                if unwarped is None:
                    continue
                bbox = unwarped
            if geometry is None and crop_bbox01 is not None:
                bbox = _uncrop_bbox01(bbox, crop_bbox01)
            bbox = _normalize_bbox01(bbox)
            confidence = max(0.0, min(1.0, float(raw.confidence)))
            tracking_id = str(raw.tracking_id).strip() if raw.tracking_id is not None else None
            objects.append(
                YoloObject(
                    tracking_id=tracking_id or None,
                    category=category,
                    confidence=confidence,
                    bbox01=bbox,
                    source_anchor=anchor,
                ),
            )
        objects.sort(key=lambda item: item.confidence, reverse=True)
        return objects[: int(self._config.max_objects_per_frame)]

    def _should_infer(self, packet: Packet, now_monotonic: float) -> bool:
        interval = float(self._config.inference_interval_seconds)
        if interval <= 0.0:
            return True
        key = packet.stream_id
        last = float(self._last_inference_by_stream.get(key, 0.0))
        if last and (now_monotonic - last) < interval:
            return False
        self._last_inference_by_stream[key] = now_monotonic
        return True

    async def _track_objects(self, packet: Packet, context) -> list[YoloObject]:  # noqa: ANN001
        _artifact_name, frame = resolve_image_artifact_for_data(packet)
        if frame is None:
            return []
        now_monotonic = time.monotonic()
        if not self._should_infer(packet, now_monotonic):
            return []
        backend = self._ensure_backend()
        device_key = str(self._config.device or "").strip() or "auto"
        concurrency_key = f"yolo:{device_key}"
        raw = await context.run_blocking(
            backend.track_objects,
            frame,
            categories=self._categories_set or None,
            concurrency_key=concurrency_key,
        )
        return self._normalize_objects(raw, packet=packet)

    async def _detect_objects(self, packet: Packet, context) -> list[YoloObject]:  # noqa: ANN001
        _artifact_name, frame = resolve_image_artifact_for_data(packet)
        if frame is None:
            return []
        now_monotonic = time.monotonic()
        if not self._should_infer(packet, now_monotonic):
            return []
        backend = self._ensure_backend()
        device_key = str(self._config.device or "").strip() or "auto"
        concurrency_key = f"yolo:{device_key}"
        raw = await context.run_blocking(
            backend.detect_objects,
            frame,
            categories=self._categories_set or None,
            concurrency_key=concurrency_key,
        )
        return self._normalize_objects(raw, packet=packet)

    def _record_confidence_telemetry(
        self, *, packet: Packet, context: Any, detections: list[YoloObject]
    ) -> None:
        if not detections:
            return
        observe_numeric = getattr(context, "observe_telemetry_numeric", None)
        if not callable(observe_numeric):
            return
        ts_s = _packet_ts_seconds(packet)
        sample_count = min(len(detections), max(1, int(self._telemetry_top_k)))
        for index in range(sample_count):
            try:
                observe_numeric(
                    METRIC_VISION_CONFIDENCE, float(detections[index].confidence), now_s=ts_s
                )
            except Exception:
                continue

    def _annotate_packet_with_objects(
        self,
        packet: Packet,
        *,
        operator_id: str,
        objects: list[dict[str, Any]],
    ) -> Packet:
        annotation_key = "tracks" if "track" in str(operator_id or "").lower() else "detections"
        payload = dict(packet.payload)
        vision = dict(payload.get("vision")) if isinstance(payload.get("vision"), dict) else {}
        vision["task"] = "tracking" if annotation_key == "tracks" else "detection"
        vision[annotation_key] = [self._canonical_annotation(item) for item in objects]
        payload["vision"] = vision
        payload.update(
            {
                "event_id": None,
                "tracking_id": None,
                "tracker_track_id": None,
                "correlation_id": None,
                "source_stream_id": packet.stream_id,
            },
        )
        metadata = dict(packet.metadata)
        metadata.update(
            {
                "operator_id": str(operator_id or "").strip() or self._operator_id,
                "source_stream_id": packet.stream_id,
                "event_id": None,
                "tracking_id": None,
                "tracker_track_id": None,
                "correlation_id": None,
            },
        )
        return replace(packet, payload=payload, metadata=metadata)

    @staticmethod
    def _canonical_annotation(object_data: dict[str, Any]) -> dict[str, Any]:
        raw_bbox = object_data.get("bbox01")
        bbox01: list[float] = [0.0, 0.0, 0.0, 0.0]
        if isinstance(raw_bbox, (list, tuple)) and len(raw_bbox) >= 4:
            try:
                bbox01 = [
                    float(raw_bbox[0]),
                    float(raw_bbox[1]),
                    float(raw_bbox[2]),
                    float(raw_bbox[3]),
                ]
            except Exception:
                bbox01 = [0.0, 0.0, 0.0, 0.0]
        try:
            score = float(object_data.get("score", object_data.get("confidence", 0.0)) or 0.0)
        except Exception:
            score = 0.0
        item: dict[str, Any] = {
            "label": str(object_data.get("label") or object_data.get("category") or "")
            .strip()
            .lower(),
            "score": max(0.0, min(1.0, score)),
            "bbox01": bbox01,
        }
        if object_data.get("source_anchor") is not None:
            item["source_anchor"] = object_data["source_anchor"]
        for key in ("tracking_id", "tracker_track_id", "correlation_id", "source_stream_id"):
            value = object_data.get(key)
            if value is not None:
                item[key] = value
        return item

    def _copy_payload_with_object(
        self,
        packet: Packet,
        *,
        object_data: dict[str, Any],
        lifecycle: Lifecycle,
    ) -> dict[str, Any]:
        annotation = self._canonical_annotation(object_data)
        subject = {
            "type": "event",
            "id": object_data.get("tracking_id") or object_data.get("correlation_id"),
            "lifecycle": lifecycle.value,
            "category": annotation.get("label"),
            "confidence": annotation.get("score"),
            "bbox01": annotation.get("bbox01"),
            "source_anchor": annotation.get("source_anchor"),
        }
        payload = dict(packet.payload)
        vision = dict(payload.get("vision")) if isinstance(payload.get("vision"), dict) else {}
        annotation_key = "tracks" if object_data.get("tracking_id") else "detections"
        vision["task"] = "tracking" if annotation_key == "tracks" else "detection"
        vision[annotation_key] = [annotation]
        payload["vision"] = vision
        event_id = object_data.get("tracking_id") or object_data.get("correlation_id")
        payload.update(
            {
                "event_id": event_id or None,
                "subject": subject,
                "tracking_id": object_data.get("tracking_id"),
                "tracker_track_id": object_data.get("tracker_track_id"),
                "correlation_id": object_data.get("correlation_id"),
                "source_stream_id": object_data.get("source_stream_id"),
            },
        )
        return payload

    def _copy_metadata_with_object(
        self, packet: Packet, *, object_data: dict[str, Any], operator_id: str
    ) -> dict[str, Any]:
        metadata = dict(packet.metadata)
        event_id = object_data.get("tracking_id") or object_data.get("correlation_id")
        metadata.update(
            {
                "operator_id": operator_id,
                "source_stream_id": object_data.get("source_stream_id"),
                "event_id": event_id or None,
                "tracking_id": object_data.get("tracking_id"),
                "tracker_track_id": object_data.get("tracker_track_id"),
                "correlation_id": object_data.get("correlation_id"),
            },
        )
        return metadata


class ObjectTrackingYOLORuntime(_BaseYoloRuntime):
    def __init__(
        self,
        config: dict[str, Any],
        dependencies: PipelineRuntimeDependencies,
        *,
        operator_id: str = "vision.track",
        backend_factory: Callable[[YoloBackendConfig], YoloBackend] | None = None,
    ) -> None:
        parsed = ObjectTrackingYOLOConfig.model_validate(config)
        super().__init__(
            parsed,
            dependencies,
            operator_id=operator_id,
            backend_factory=backend_factory,
        )
        self._parsed = parsed
        self._state_by_tracking_key: dict[str, _TrackingState] = {}
        self._synthetic_tracking_counter: int = 0
        self._pause_started_by_source_stream: dict[str, float] = {}
        self._pause_accumulated_by_source_stream: dict[str, float] = {}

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

    def _effective_age_seconds(self, state: _TrackingState, *, now_monotonic: float) -> float:
        pause_total = self._pause_total_for_stream(
            state.source_stream_id, now_monotonic=now_monotonic
        )
        paused_since_seen = max(0.0, pause_total - float(state.last_seen_pause_total))
        return max(0.0, (now_monotonic - float(state.last_seen_monotonic)) - paused_since_seen)

    def _force_close_for_stream(self, packet: Packet, *, source_stream_id: str) -> list[Packet]:
        if not self._parsed.emit_close_on_lost:
            return []
        outputs: list[Packet] = []
        for tracking_key, state in list(self._state_by_tracking_key.items()):
            if state.source_stream_id != source_stream_id:
                continue
            outputs.append(
                self._build_tracking_packet(packet, state=state, lifecycle=Lifecycle.CLOSE)
            )
            self._state_by_tracking_key.pop(tracking_key, None)
        return outputs

    def _next_synthetic_tracking_key(self, source_stream_id: str) -> str:
        self._synthetic_tracking_counter += 1
        return f"trk:{source_stream_id}:{self._synthetic_tracking_counter}"

    def _match_tracking_key_by_iou(
        self,
        *,
        source_stream_id: str,
        detection: YoloObject,
        now_monotonic: float,
        used_keys: set[str],
        min_iou: float,
    ) -> str | None:
        max_age = max(0.15, float(self._parsed.close_after_seconds) * 2.0)
        best_key: str | None = None
        best_iou = 0.0
        for key, state in self._state_by_tracking_key.items():
            if key in used_keys:
                continue
            if state.source_stream_id != source_stream_id:
                continue
            if state.category != detection.category:
                continue
            if self._effective_age_seconds(state, now_monotonic=now_monotonic) > max_age:
                continue
            iou = _bbox_iou01(state.bbox01, detection.bbox01)
            if iou > best_iou:
                best_iou = iou
                best_key = key
        if best_key is None or best_iou < float(min_iou):
            return None
        return best_key

    def _match_tracking_key_by_center_distance(
        self,
        *,
        source_stream_id: str,
        detection: YoloObject,
        now_monotonic: float,
        used_keys: set[str],
        max_distance: float,
    ) -> str | None:
        max_age = max(0.15, float(self._parsed.close_after_seconds) * 2.0)
        det_center_x, det_center_y = _bbox_center01(detection.bbox01)
        det_area = max(1e-6, _bbox_area01(detection.bbox01))
        det_width = max(1e-6, float(detection.bbox01[2]) - float(detection.bbox01[0]))
        best_key: str | None = None
        best_distance = float("inf")

        for key, state in self._state_by_tracking_key.items():
            if key in used_keys:
                continue
            if state.source_stream_id != source_stream_id:
                continue
            if state.category != detection.category:
                continue
            age = self._effective_age_seconds(state, now_monotonic=now_monotonic)
            if age > max_age:
                continue

            state_area = max(1e-6, _bbox_area01(state.bbox01))
            area_ratio = det_area / state_area
            if area_ratio < 0.35 or area_ratio > 2.85:
                continue

            state_center_x, state_center_y = _bbox_center01(state.bbox01)
            distance = math.hypot(det_center_x - state_center_x, det_center_y - state_center_y)
            state_width = max(1e-6, float(state.bbox01[2]) - float(state.bbox01[0]))
            width_scale = max(det_width, state_width)
            adaptive_max = max(
                float(max_distance), min(0.22, (width_scale * 2.8) + (0.22 * max(0.0, age)))
            )
            if distance > adaptive_max:
                continue
            if distance < best_distance:
                best_distance = distance
                best_key = key

        return best_key

    def _resolve_tracking_key(
        self,
        source_stream_id: str,
        detection: YoloObject,
        *,
        now_monotonic: float,
        used_keys: set[str],
    ) -> str:
        tracker_track_id = str(detection.tracking_id or "").strip()
        if tracker_track_id:
            for key, state in self._state_by_tracking_key.items():
                if key in used_keys:
                    continue
                if state.tracker_track_id == tracker_track_id:
                    return key

            matched = self._match_tracking_key_by_iou(
                source_stream_id=source_stream_id,
                detection=detection,
                now_monotonic=now_monotonic,
                used_keys=used_keys,
                min_iou=0.70,
            )
            if matched is not None:
                return matched

            matched = self._match_tracking_key_by_center_distance(
                source_stream_id=source_stream_id,
                detection=detection,
                now_monotonic=now_monotonic,
                used_keys=used_keys,
                max_distance=0.08,
            )
            if matched is not None:
                return matched

        matched = self._match_tracking_key_by_iou(
            source_stream_id=source_stream_id,
            detection=detection,
            now_monotonic=now_monotonic,
            used_keys=used_keys,
            min_iou=0.35,
        )
        if matched is not None:
            return matched

        matched = self._match_tracking_key_by_center_distance(
            source_stream_id=source_stream_id,
            detection=detection,
            now_monotonic=now_monotonic,
            used_keys=used_keys,
            max_distance=0.10,
        )
        if matched is not None:
            return matched

        return self._next_synthetic_tracking_key(source_stream_id)

    async def process_packet(self, packet: Packet, context) -> list[Packet]:  # noqa: ANN001
        if self._parsed.emit_mode == "annotate":
            return await self._process_packet_annotate(packet, context)

        now_monotonic = time.monotonic()
        source_stream_id = packet.stream_id

        if bool(self._parsed.pause_when_gate_closed) and not self._motion_gate_open(packet):
            paused_for = self._mark_paused(source_stream_id, now_monotonic=now_monotonic)
            max_paused = float(self._parsed.max_paused_seconds)
            if max_paused > 0.0 and paused_for >= max_paused:
                return self._force_close_for_stream(packet, source_stream_id=source_stream_id)
            return []

        self._mark_resumed(source_stream_id, now_monotonic=now_monotonic)
        detections = await self._track_objects(packet, context)
        self._record_confidence_telemetry(packet=packet, context=context, detections=detections)
        outputs: list[Packet] = []
        active_keys: set[str] = set()
        used_keys: set[str] = set()
        pause_total_now = self._pause_total_for_stream(
            source_stream_id, now_monotonic=now_monotonic
        )

        for index, detection in enumerate(detections):
            _ = index
            tracking_key = self._resolve_tracking_key(
                source_stream_id,
                detection,
                now_monotonic=now_monotonic,
                used_keys=used_keys,
            )
            active_keys.add(tracking_key)
            used_keys.add(tracking_key)
            state = self._state_by_tracking_key.get(tracking_key)
            if state is None:
                source_stream = packet.stream_id
                stream_id = f"obj:{source_stream}:{tracking_key}"
                state = _TrackingState(
                    tracking_id=tracking_key,
                    tracker_track_id=str(detection.tracking_id).strip()
                    if detection.tracking_id
                    else None,
                    correlation_id=uuid.uuid4().hex,
                    stream_id=stream_id,
                    source_stream_id=source_stream_id,
                    category=detection.category,
                    confidence=detection.confidence,
                    bbox01=detection.bbox01,
                    opened=False,
                    last_seen_monotonic=now_monotonic,
                    last_seen_pause_total=pause_total_now,
                    last_emit_monotonic=0.0,
                )
                self._state_by_tracking_key[tracking_key] = state

            if detection.tracking_id:
                state.tracker_track_id = (
                    str(detection.tracking_id).strip() or state.tracker_track_id
                )
            state.category = detection.category
            state.confidence = detection.confidence
            state.bbox01 = detection.bbox01
            state.source_anchor = detection.source_anchor
            state.last_seen_monotonic = now_monotonic
            state.last_seen_pause_total = pause_total_now

            if not state.opened and self._parsed.emit_open_on_first:
                outputs.append(
                    self._build_tracking_packet(packet, state=state, lifecycle=Lifecycle.OPEN)
                )
                state.opened = True
                state.last_emit_monotonic = now_monotonic
                continue

            interval_seconds = self._category_interval_seconds(state.category)
            if (
                state.last_emit_monotonic
                and (now_monotonic - state.last_emit_monotonic) < interval_seconds
            ):
                state.opened = True
                continue

            outputs.append(
                self._build_tracking_packet(packet, state=state, lifecycle=Lifecycle.UPDATE)
            )
            state.opened = True
            state.last_emit_monotonic = now_monotonic

        if self._parsed.emit_close_on_lost:
            close_after_seconds = float(self._parsed.close_after_seconds)
            for tracking_key, state in list(self._state_by_tracking_key.items()):
                if state.source_stream_id != source_stream_id:
                    continue
                if tracking_key in active_keys:
                    continue
                if (
                    self._effective_age_seconds(state, now_monotonic=now_monotonic)
                    < close_after_seconds
                ):
                    continue
                outputs.append(
                    self._build_tracking_packet(packet, state=state, lifecycle=Lifecycle.CLOSE)
                )
                self._state_by_tracking_key.pop(tracking_key, None)

        return outputs

    async def _process_packet_annotate(self, packet: Packet, context) -> list[Packet]:  # noqa: ANN001
        now_monotonic = time.monotonic()
        source_stream_id = packet.stream_id

        if bool(self._parsed.pause_when_gate_closed) and not self._motion_gate_open(packet):
            paused_for = self._mark_paused(source_stream_id, now_monotonic=now_monotonic)
            max_paused = float(self._parsed.max_paused_seconds)
            if max_paused > 0.0 and paused_for >= max_paused:
                self._clear_state_for_stream(source_stream_id)
            out = self._annotate_packet_with_objects(
                packet, operator_id=self._operator_id, objects=[]
            )
            return [out]

        self._mark_resumed(source_stream_id, now_monotonic=now_monotonic)
        detections = await self._track_objects(packet, context)
        self._record_confidence_telemetry(packet=packet, context=context, detections=detections)

        active_keys: set[str] = set()
        used_keys: set[str] = set()
        pause_total_now = self._pause_total_for_stream(
            source_stream_id, now_monotonic=now_monotonic
        )
        objects: list[dict[str, Any]] = []

        for detection in detections:
            tracking_key = self._resolve_tracking_key(
                source_stream_id,
                detection,
                now_monotonic=now_monotonic,
                used_keys=used_keys,
            )
            active_keys.add(tracking_key)
            used_keys.add(tracking_key)

            state = self._state_by_tracking_key.get(tracking_key)
            if state is None:
                source_stream = packet.stream_id
                stream_id = f"obj:{source_stream}:{tracking_key}"
                state = _TrackingState(
                    tracking_id=tracking_key,
                    tracker_track_id=str(detection.tracking_id).strip()
                    if detection.tracking_id
                    else None,
                    correlation_id=uuid.uuid4().hex,
                    stream_id=stream_id,
                    source_stream_id=source_stream_id,
                    category=detection.category,
                    confidence=detection.confidence,
                    bbox01=detection.bbox01,
                    opened=True,
                    last_seen_monotonic=now_monotonic,
                    last_seen_pause_total=pause_total_now,
                    last_emit_monotonic=now_monotonic,
                )
                self._state_by_tracking_key[tracking_key] = state

            if detection.tracking_id:
                state.tracker_track_id = (
                    str(detection.tracking_id).strip() or state.tracker_track_id
                )
            state.category = detection.category
            state.confidence = detection.confidence
            state.bbox01 = detection.bbox01
            state.source_anchor = detection.source_anchor
            state.last_seen_monotonic = now_monotonic
            state.last_seen_pause_total = pause_total_now

            objects.append(
                {
                    "tracking_id": state.tracking_id,
                    "tracker_track_id": state.tracker_track_id,
                    "correlation_id": state.correlation_id,
                    "source_stream_id": packet.stream_id,
                    "label": state.category,
                    "score": float(state.confidence),
                    "bbox01": tuple(state.bbox01),
                    "source_anchor": state.source_anchor,
                },
            )

        if self._parsed.emit_close_on_lost:
            close_after_seconds = float(self._parsed.close_after_seconds)
            for tracking_key, state in list(self._state_by_tracking_key.items()):
                if state.source_stream_id != source_stream_id:
                    continue
                if tracking_key in active_keys:
                    continue
                if (
                    self._effective_age_seconds(state, now_monotonic=now_monotonic)
                    < close_after_seconds
                ):
                    continue
                self._state_by_tracking_key.pop(tracking_key, None)

        out = self._annotate_packet_with_objects(
            packet, operator_id=self._operator_id, objects=objects
        )
        return [out]

    def _clear_state_for_stream(self, source_stream_id: str) -> None:
        for tracking_key, state in list(self._state_by_tracking_key.items()):
            if state.source_stream_id != source_stream_id:
                continue
            self._state_by_tracking_key.pop(tracking_key, None)
        self._pause_started_by_source_stream.pop(source_stream_id, None)
        self._pause_accumulated_by_source_stream.pop(source_stream_id, None)

    def _build_tracking_packet(
        self, source_packet: Packet, *, state: _TrackingState, lifecycle: Lifecycle
    ) -> Packet:
        object_data = {
            "tracking_id": state.tracking_id,
            "tracker_track_id": state.tracker_track_id,
            "correlation_id": state.correlation_id,
            "source_stream_id": source_packet.stream_id,
            "label": state.category,
            "score": float(state.confidence),
            "bbox01": tuple(state.bbox01),
                    "source_anchor": state.source_anchor,
        }
        payload = self._copy_payload_with_object(
            source_packet,
            object_data=object_data,
            lifecycle=lifecycle,
        )
        metadata = self._copy_metadata_with_object(
            source_packet,
            object_data=object_data,
            operator_id=self._operator_id,
        )
        return Packet.create(
            stream_id=state.stream_id,
            lifecycle=lifecycle,
            payload=payload,
            artifacts=source_packet.artifacts,
            metadata=metadata,
            parent_packet_id=source_packet.packet_id,
        )


class ObjectDetectionYOLORuntime(_BaseYoloRuntime):
    def __init__(
        self,
        config: dict[str, Any],
        dependencies: PipelineRuntimeDependencies,
        *,
        operator_id: str = "vision.detect",
        backend_factory: Callable[[YoloBackendConfig], YoloBackend] | None = None,
    ) -> None:
        parsed = ObjectDetectionYOLOConfig.model_validate(config)
        super().__init__(
            parsed,
            dependencies,
            operator_id=operator_id,
            backend_factory=backend_factory,
        )
        self._parsed = parsed

    async def process_packet(self, packet: Packet, context) -> list[Packet]:  # noqa: ANN001
        detections = await self._detect_objects(packet, context)
        self._record_confidence_telemetry(packet=packet, context=context, detections=detections)
        if self._parsed.emit_mode == "annotate":
            objects = [
                {
                    "tracking_id": None,
                    "tracker_track_id": None,
                    "correlation_id": None,
                    "source_stream_id": packet.stream_id,
                    "label": detection.category,
                    "score": float(detection.confidence),
                    "bbox01": tuple(detection.bbox01),
                    "source_anchor": detection.source_anchor,
                }
                for detection in detections
            ]
            out = self._annotate_packet_with_objects(
                packet, operator_id=self._operator_id, objects=objects
            )
            return [out]

        now_monotonic = time.monotonic()
        outputs: list[Packet] = []

        for detection in detections:
            throttle_key = self._throttle_key(
                source_stream_id=packet.stream_id, category=detection.category
            )
            interval_seconds = self._category_interval_seconds(detection.category)
            last_emit = float(self._last_emit_by_category.get(throttle_key, 0.0))
            if last_emit and (now_monotonic - last_emit) < interval_seconds:
                continue
            self._last_emit_by_category[throttle_key] = now_monotonic

            correlation_id = uuid.uuid4().hex
            event_stream_id = f"det:{packet.stream_id}:{correlation_id}"
            object_data = {
                "tracking_id": None,
                "correlation_id": correlation_id,
                "source_stream_id": packet.stream_id,
                "label": detection.category,
                "score": float(detection.confidence),
                "bbox01": tuple(detection.bbox01),
                    "source_anchor": detection.source_anchor,
            }
            payload = self._copy_payload_with_object(
                packet,
                object_data=object_data,
                lifecycle=Lifecycle.OPEN,
            )
            metadata = self._copy_metadata_with_object(
                packet,
                object_data=object_data,
                operator_id=self._operator_id,
            )
            open_packet = Packet.create(
                stream_id=event_stream_id,
                lifecycle=Lifecycle.OPEN,
                payload=payload,
                artifacts=packet.artifacts,
                metadata=metadata,
                parent_packet_id=packet.packet_id,
            )
            outputs.append(open_packet)
            if self._parsed.emit_open_and_close:
                close_payload = self._copy_payload_with_object(
                    packet,
                    object_data=object_data,
                    lifecycle=Lifecycle.CLOSE,
                )
                outputs.append(
                    Packet.create(
                        stream_id=event_stream_id,
                        lifecycle=Lifecycle.CLOSE,
                        payload=close_payload,
                        artifacts=packet.artifacts,
                        metadata=metadata,
                        parent_packet_id=open_packet.packet_id,
                    ),
                )
        return outputs


def _camera_source_diagnostics(config: dict[str, Any], context: dict[str, Any]) -> list[OperatorDiagnostic]:
    if not context.get("check_runtime_prerequisites") or str(config.get("rtsp_url") or "").strip():
        # An explicit stream does not depend on a saved camera. Reachability is runtime evidence.
        return []
    extension_settings = context.get("extension_settings")
    if not isinstance(extension_settings, dict):
        return [OperatorDiagnostic(
            severity="error", code="camera_source_settings_unavailable",
            message="The camera source configuration could not be checked.",
            suggestion="Check the camera settings before enabling this pipeline.",
        )]
    camera = get_camera_device(
        extension_settings.get("com.toposync.cameras", {}),
        camera_id=str(config.get("camera_id") or "").strip(),
    )
    source = get_camera_source(
        camera, source_id=str(config.get("source_id") or "").strip(), kind="video", enabled_only=True,
    ) if camera is not None and camera.get("enabled") is True else None
    if source is None:
        return [OperatorDiagnostic(
            severity="error", code="camera_source_unavailable",
            message="The configured camera or video source is missing or disabled.",
            suggestion="Review the camera and select an enabled video source before enabling this pipeline.",
        )]
    return []


def register_camera_pipeline_operators(registry: OperatorRegistry) -> None:
    registry.register_operator(
        operator_id="camera.observation_hold",
        description="Retain the named camera source window while fresh tracked subjects remain observed, including stationary candidates. Place after category/area selection and before event admission.",
        config_model=ObservationHoldConfig,
        inputs=[{"name": "in", "required": True}],
        outputs=[{"name": "out"}],
        defaults=ObservationHoldConfig().model_dump(),
        capabilities=["camera", "gate_control"],
        state_kind="stateful_per_subject",
        share_strategy="never",
        owner="com.toposync.cameras",
        runtime_factory=lambda config, _deps: ObservationHoldRuntime(config),
    )
    registry.register_operator(
        operator_id="camera.onvif_state_gate",
        telemetry_metrics=[{"id": "onvif.gate_open", "label": "ONVIF condition", "labels": {"pt-BR": "Condição ONVIF"}}],
        description="ONVIF observation window maintained by a property state or a declared occurrence.",
        config_model=OnvifStateGateConfig,
        inputs=[],
        outputs=[{"name": "out"}],
        capabilities=["camera", "onvif", "gate_control", "realtime"],
        defaults={**OnvifStateGateConfig().model_dump(), "hold_seconds": 10.0},
        produces_payload_keys=["gate_open", "camera_id", "onvif"],
        share_strategy="by_signature",
        owner="com.toposync.cameras",
        ui={
            "pipeline_group": "input",
            "pipeline_level": "advanced",
            "pipeline_order": 25,
            "aliases": ["ONVIF", "motion", "event", "gate"],
        },
        runtime_factory=lambda config, deps: OnvifStateGateRuntime(config, deps),
    )
    registry.register_operator(
        operator_id="camera.onvif_event_source",
        description="ONVIF event source that emits normalized camera notifications without opening video.",
        config_model=OnvifEventSourceConfig,
        inputs=[],
        outputs=[{"name": "out"}],
        capabilities=["source", "camera", "onvif", "realtime"],
        defaults=OnvifEventSourceConfig().model_dump(),
        produces_payload_keys=["camera_id", "onvif_event"],
        state_kind="runtime_resource",
        resource_kind="camera",
        share_strategy="never",
        owner="com.toposync.cameras",
        ui={
            "pipeline_group": "input",
            "pipeline_level": "advanced",
            "pipeline_order": 26,
            "aliases": ["ONVIF", "notification", "event"],
        },
        runtime_factory=lambda config, deps: OnvifEventSourceRuntime(config, deps),
    )
    registry.register_operator(
        operator_id="camera.source",
        description="Camera frame source using the existing camera extension frame grabber.",
        config_model=CameraSourceConfig,
        diagnostics_factory=_camera_source_diagnostics,
        inputs=[{"name": "gate", "required": False}],
        outputs=[{"name": "out"}],
        capabilities=["source", "camera", "realtime"],
        defaults=CameraSourceConfig().model_dump(),
        produces_payload_keys=[
            "source",
            "media",
            "capture_evidence",
            "camera_id",
            "camera_name",
            "frame_ts",
            "frame_width",
            "frame_height",
            "capture",
            "native_observation",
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
        expression_hints=_camera_source_expression_hints(),
        state_kind="runtime_resource",
        resource_kind="camera",
        pressure_behavior="reduce_source_rate",
        default_output_policy={
            "traffic": {"modality": "video.frame", "semantic_class": "frame", "continuous": True},
            "queue": {"max_items": 1, "drop_policy": "latest_only"},
            "backpressure": {"mode": "reduce_source_rate"},
        },
        share_strategy="by_signature",
        owner="com.toposync.cameras",
        runtime_factory=lambda config, deps: CameraSourceRuntime(config, deps),
    )
    registry.register_operator(
        operator_id="camera.motion_gate",
        telemetry_metrics=[{"id": "motion.score", "label": "Motion score", "labels": {"pt-BR": "Índice de movimento"}}],
        description="Motion gate with hold/debounce behavior that does not close events by default.",
        config_model=MotionGateConfig,
        inputs=[{"name": "in", "required": True}],
        outputs=[{"name": "out"}],
        capabilities=["camera", "motion", "realtime"],
        defaults=MotionGateConfig().model_dump(),
        execution_mode="thread_pool",
        requires_artifacts=[MAIN_ARTIFACT_NAME],
        produces_payload_keys=["motion"],
        expression_hints=_motion_gate_expression_hints(),
        state_kind="stateful_per_stream",
        pressure_behavior="ignore",
        share_strategy="by_signature",
        owner="com.toposync.cameras",
        runtime_factory=lambda config, deps: MotionGateRuntime(config, deps),
    )
    registry.register_operator(
        operator_id="camera.motion_bgsub_adaptive",
        telemetry_metrics=[{"id": "motion.score", "label": "Motion score", "labels": {"pt-BR": "Índice de movimento"}}],
        description="Adaptive background-subtraction motion detector with boolean filtering.",
        config_model=MotionBgSubAdaptiveConfig,
        inputs=[{"name": "in", "required": True}],
        outputs=[{"name": "out"}],
        capabilities=["camera", "motion", "realtime"],
        defaults=MotionBgSubAdaptiveConfig().model_dump(),
        execution_mode="thread_pool",
        requires_artifacts=[MAIN_ARTIFACT_NAME],
        produces_payload_keys=["motion_bgsub_adaptive"],
        expression_hints=_motion_detector_expression_hints(
            "payload.motion_bgsub_adaptive",
            description="Adaptive background-subtraction diagnostics for the current frame.",
        ),
        state_kind="stateful_per_stream",
        pressure_behavior="ignore",
        share_strategy="by_signature",
        owner="com.toposync.cameras",
        runtime_factory=lambda config, deps: MotionBgSubAdaptiveRuntime(config, deps),
    )
    registry.register_operator(
        operator_id="camera.motion_sample_bg",
        telemetry_metrics=[{"id": "motion.score", "label": "Motion score", "labels": {"pt-BR": "Índice de movimento"}}],
        description="Sample-based PBAS-lite motion detector with boolean filtering.",
        config_model=MotionSampleBgConfig,
        inputs=[{"name": "in", "required": True}],
        outputs=[{"name": "out"}],
        capabilities=["camera", "motion", "realtime"],
        defaults=MotionSampleBgConfig().model_dump(),
        execution_mode="thread_pool",
        requires_artifacts=[MAIN_ARTIFACT_NAME],
        produces_payload_keys=["motion_sample_bg"],
        expression_hints=_motion_detector_expression_hints(
            "payload.motion_sample_bg",
            description="Sample-based background motion diagnostics for the current frame.",
        ),
        state_kind="stateful_per_stream",
        pressure_behavior="ignore",
        share_strategy="never",
        owner="com.toposync.cameras",
        runtime_factory=lambda config, deps: MotionSampleBgRuntime(config, deps),
    )
    from ..line_crossing import register_line_crossing_operator

    register_camera_postprocess_operators(registry)
    register_line_crossing_operator(registry)


def _default_yolo_backend_factory(config: YoloBackendConfig) -> YoloBackend:
    _ = config
    raise RuntimeError(
        "Legacy camera YOLO runtimes no longer ship with a first-party Ultralytics backend. "
        "Use the official vision.detect / vision.track operators, or provide an explicit "
        "backend_factory from a separate vendor-specific package."
    )


class _UltralyticsYoloBackend:
    def __init__(self, config: YoloBackendConfig) -> None:
        from ..processing.yolo import YoloTracker

        selected_device = config.device or None
        self._tracker = YoloTracker(
            model=config.model_name,
            conf=float(config.confidence_threshold),
            iou=float(config.iou_threshold),
            img_size=int(config.image_size),
            device=selected_device,
            tracker=config.tracker or "bytetrack",
        )

    def track_objects(self, frame: Any, *, categories: set[str] | None = None) -> list[YoloObject]:
        output = self._tracker.process(frame, classes=categories)
        objects: list[YoloObject] = []
        for item in output.objects:
            tracking_id = str(item.track_id) if item.track_id is not None else None
            objects.append(
                YoloObject(
                    tracking_id=tracking_id,
                    category=str(item.label or "").strip().lower(),
                    confidence=float(item.confidence),
                    bbox01=tuple(item.bbox01),
                ),
            )
        return objects

    def detect_objects(self, frame: Any, *, categories: set[str] | None = None) -> list[YoloObject]:
        tracked = self.track_objects(frame, categories=categories)
        return [
            YoloObject(
                tracking_id=None,
                category=item.category,
                confidence=item.confidence,
                bbox01=item.bbox01,
            )
            for item in tracked
        ]


async def _resolve_camera_stream(
    *,
    camera_id: str,
    camera: dict[str, Any],
    source: dict[str, Any],
) -> _ResolvedCameraStream:
    origin = get_camera_source_origin(source)
    origin_type = get_camera_source_origin_type(source)
    rtsp_url = str(origin.get("rtsp_url", "")).strip()

    if origin_type == "onvif_profile" and not rtsp_url:
        onvif_raw = camera.get("onvif")
        onvif = onvif_raw if isinstance(onvif_raw, dict) else {}
        if str(onvif.get("xaddr") or "").strip():
            try:
                rtsp_url = await _resolve_onvif_rtsp_url_cached(
                    camera_id=camera_id,
                    source_id=str(source.get("id") or "").strip(),
                    camera=camera,
                    source=source,
                )
            except OnvifError as exc:
                raise _CameraSourcePendingError(
                    f"Camera '{camera_id}' ONVIF stream resolution failed: {exc}"
                ) from exc
            except Exception as exc:  # noqa: BLE001
                raise _CameraSourcePendingError(
                    f"Camera '{camera_id}' ONVIF stream resolution failed"
                ) from exc

    if not rtsp_url:
        source_id = str(source.get("id") or "").strip()
        raise _CameraSourcePendingError(
            f"Camera '{camera_id}' source '{source_id}' has empty rtsp_url"
        )

    username, password = get_camera_source_credentials(camera, source)
    return _ResolvedCameraStream(rtsp_url=rtsp_url, username=username, password=password)


async def _resolve_camera_source(
    config: CameraSourceConfig,
    dependencies: PipelineRuntimeDependencies,
) -> ResolvedCameraSource:
    camera_id = config.camera_id.strip()
    requested_source_id = config.source_id.strip()
    if config.rtsp_url:
        url = _apply_rtsp_auth(config.rtsp_url, config.username, config.password)
        fps = float(config.fps if config.fps is not None else 5.0)
        return ResolvedCameraSource(
            rtsp_url=url,
            fps=max(1.0, min(60.0, fps)),
            camera_id=camera_id,
            camera_name="",
            source_id=requested_source_id or "adhoc",
            source_name="",
            view_id=requested_source_id or "adhoc",
            role="custom",
            clock_domain=f"device:{camera_id}" if camera_id else "device:adhoc",
            transport="rtsp",
            used_ingest=False,
            ingest_mode="direct",
        )

    if not camera_id:
        raise RuntimeError("camera.source requires either camera_id or rtsp_url")

    store = dependencies.config_store
    if not isinstance(store, ConfigStore):
        raise RuntimeError("camera.source requires runtime dependencies with ConfigStore")

    settings = await store.get_settings()
    ext = settings.extensions.get("com.toposync.cameras", {})
    ext_rec = normalize_cameras_settings(ext)
    camera = get_camera_device(ext_rec, camera_id=camera_id)
    if camera is None:
        raise _CameraSourcePendingError(f"Camera '{camera_id}' not found in settings yet")

    source = get_camera_source(
        camera, source_id=requested_source_id, kind="video", enabled_only=True
    )
    if source is None:
        if requested_source_id:
            raise _CameraSourcePendingError(
                f"Camera '{camera_id}' source '{requested_source_id}' not found or disabled"
            )
        raise _CameraSourcePendingError(
            f"Camera '{camera_id}' has no default video source configured"
        )

    stream = await _resolve_camera_stream(camera_id=camera_id, camera=camera, source=source)
    url = _apply_rtsp_auth(stream.rtsp_url, stream.username, stream.password)

    video = source.get("video") if isinstance(source.get("video"), dict) else {}
    camera_fps = float(video.get("fps", 5.0) or 5.0)
    if not math.isfinite(camera_fps):
        camera_fps = 5.0
    if config.fps is not None:
        camera_fps = float(config.fps)
    camera_fps = max(1.0, min(60.0, camera_fps))
    ingest_settings = get_camera_source_ingest_settings(source)
    ingest_mode = str(ingest_settings.get("mode") or "centralized").strip().lower()
    if ingest_mode not in {"centralized", "runtime_local", "direct"}:
        ingest_mode = "centralized"
    centralizer_server_id = (
        str(ingest_settings.get("host_server_id") or "local").strip().lower() or "local"
    )
    used_ingest = False
    ingest_path = ""
    ingest_warnings: tuple[str, ...] = ()
    ingest_blocking_errors: tuple[str, ...] = ()

    if ingest_mode != "direct":
        resolution = await _maybe_resolve_ingest_camera_source(
            camera_id=camera_id,
            source_id=str(source.get("id") or "").strip(),
            dependencies=dependencies,
        )
        if resolution is None:
            raise _CameraSourcePendingError(
                f"Camera '{camera_id}' ingest centralizer is unavailable for mode '{ingest_mode}'",
                ingest_mode=ingest_mode,
                centralizer_server_id=centralizer_server_id,
            )
        ingest_warnings = tuple(
            str(item) for item in resolution.get("warnings", []) if str(item).strip()
        )
        ingest_blocking_errors = tuple(
            str(item) for item in resolution.get("blocking_errors", []) if str(item).strip()
        )
        if ingest_blocking_errors:
            raise _CameraSourcePendingError(
                f"Camera '{camera_id}' ingest centralizer unavailable: {'; '.join(ingest_blocking_errors[:3])}",
                ingest_mode=ingest_mode,
                centralizer_server_id=centralizer_server_id,
                ingest_path=str(resolution.get("path") or "").strip(),
                ingest_warnings=ingest_warnings,
                ingest_blocking_errors=ingest_blocking_errors,
            )
        resolved_url = str(resolution.get("rtsp_url") or "").strip()
        if not resolved_url:
            raise _CameraSourcePendingError(
                f"Camera '{camera_id}' ingest centralizer returned no RTSP URL",
                ingest_mode=ingest_mode,
                centralizer_server_id=centralizer_server_id,
                ingest_path=str(resolution.get("path") or "").strip(),
                ingest_warnings=ingest_warnings,
            )
        url = resolved_url
        used_ingest = bool(resolution.get("used_ingest"))
        centralizer_server_id = (
            str(resolution.get("centralizer_server_id") or centralizer_server_id).strip().lower()
            or centralizer_server_id
        )
        ingest_path = str(resolution.get("path") or "").strip()

    return ResolvedCameraSource(
        rtsp_url=url,
        fps=camera_fps,
        camera_id=camera_id,
        camera_name=str(camera.get("name", "")).strip(),
        source_id=str(source.get("id") or "").strip(),
        source_name=str(source.get("name") or "").strip(),
        view_id=str(source.get("view_id") or "").strip(),
        role=str(source.get("role") or "").strip() or "custom",
        clock_domain=str(camera.get("clock_domain") or "").strip() or f"device:{camera_id}",
        transport=get_camera_source_origin_type(source),
        used_ingest=used_ingest,
        ingest_mode=ingest_mode,
        centralizer_server_id=centralizer_server_id
        if ingest_mode in {"centralized", "runtime_local"}
        else "",
        ingest_path=ingest_path,
        ingest_warnings=ingest_warnings,
        ingest_blocking_errors=ingest_blocking_errors,
    )


async def _maybe_resolve_ingest_camera_source(
    *,
    camera_id: str,
    source_id: str,
    dependencies: PipelineRuntimeDependencies,
) -> dict[str, Any] | None:
    cid = str(camera_id or "").strip()
    if not cid:
        return None

    services = getattr(dependencies, "services", None)
    call = getattr(services, "call", None)
    if not callable(call):
        return None

    try:
        value = await call(
            "streaming.ingest.resolve_camera_source",
            camera_id=cid,
            source_id=str(source_id or "").strip(),
        )
    except KeyError:
        value = None
    except Exception:
        return None

    if isinstance(value, dict):
        return value

    try:
        value = await call("streaming.ingest.resolve_rtsp_url", camera_id=cid)
    except KeyError:
        return None
    except Exception:
        return None
    if not isinstance(value, str):
        return None
    resolved = value.strip()
    if not resolved:
        return None
    return {
        "camera_id": cid,
        "source_id": str(source_id or "").strip(),
        "mode": "centralized",
        "used_ingest": True,
        "centralizer_server_id": "",
        "path": "",
        "rtsp_url": resolved,
        "redacted_rtsp_url": "",
        "warnings": [],
        "blocking_errors": [],
    }


def _apply_rtsp_auth(url: str, username: str, password: str) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    if "@" in raw:
        return raw
    user = str(username or "").strip()
    pwd = str(password or "").strip()
    if not user and not pwd:
        return raw
    if raw.startswith("rtsp://"):
        rest = raw[len("rtsp://") :]
        if pwd:
            return f"rtsp://{user}:{pwd}@{rest}"
        return f"rtsp://{user}@{rest}"
    return raw


def _normalize_bbox01(bbox: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    x1, y1, x2, y2 = [float(value) for value in bbox]
    x1 = max(0.0, min(1.0, x1))
    y1 = max(0.0, min(1.0, y1))
    x2 = max(0.0, min(1.0, x2))
    y2 = max(0.0, min(1.0, y2))
    if x2 < x1:
        x1, x2 = x2, x1
    if y2 < y1:
        y1, y2 = y2, y1
    return (x1, y1, x2, y2)


def _payload_transform_targets_artifact(raw: Any, *, selected_artifact_name: str | None) -> bool:
    if not isinstance(raw, dict):
        return False
    target_name = normalize_artifact_name(raw.get("output_artifact_name"), default="")
    selected_name = normalize_artifact_name(selected_artifact_name, default=MAIN_ARTIFACT_NAME)
    return bool(target_name and selected_name and target_name == selected_name)


def _read_frame_crop_bbox01(
    packet: Packet,
    *,
    selected_artifact_name: str | None,
) -> tuple[float, float, float, float] | None:
    crop = packet.payload.get("frame_crop")
    if not _payload_transform_targets_artifact(crop, selected_artifact_name=selected_artifact_name):
        return None
    raw = crop.get("bbox01")
    if isinstance(raw, (list, tuple)) and len(raw) >= 4:
        try:
            values = [float(raw[0]), float(raw[1]), float(raw[2]), float(raw[3])]
        except Exception:
            values = []
        if values:
            return _normalize_bbox01((values[0], values[1], values[2], values[3]))
    return None


def _read_frame_warp(
    packet: Packet, *, selected_artifact_name: str | None
) -> dict[str, Any] | None:
    warp = packet.payload.get("frame_warp")
    if not _payload_transform_targets_artifact(warp, selected_artifact_name=selected_artifact_name):
        return None
    if str(warp.get("kind", "")).strip().lower() != "perspective":
        return None

    raw_inv = warp.get("homography_inv")
    if not isinstance(raw_inv, list) or len(raw_inv) != 3:
        return None
    inv: list[list[float]] = []
    try:
        for row in raw_inv:
            if not isinstance(row, list) or len(row) != 3:
                return None
            inv.append([float(row[0]), float(row[1]), float(row[2])])
    except Exception:
        return None

    try:
        src_w = int(warp.get("source_frame_width"))
        src_h = int(warp.get("source_frame_height"))
        dst_w = int(warp.get("dest_frame_width"))
        dst_h = int(warp.get("dest_frame_height"))
    except Exception:
        return None
    if src_w <= 1 or src_h <= 1 or dst_w <= 1 or dst_h <= 1:
        return None

    return {
        "homography_inv": inv,
        "source_frame_width": src_w,
        "source_frame_height": src_h,
        "dest_frame_width": dst_w,
        "dest_frame_height": dst_h,
    }


def _unwarp_bbox01(
    bbox01: tuple[float, float, float, float],
    warp: dict[str, Any],
) -> tuple[float, float, float, float] | None:
    try:
        import numpy as np  # type: ignore
    except Exception:
        return None

    inv = warp.get("homography_inv")
    if not isinstance(inv, list) or len(inv) != 3:
        return None
    try:
        H_inv = np.asarray(inv, dtype=np.float32).reshape(3, 3)
    except Exception:
        return None

    dst_w = int(warp.get("dest_frame_width", 0))
    dst_h = int(warp.get("dest_frame_height", 0))
    src_w = int(warp.get("source_frame_width", 0))
    src_h = int(warp.get("source_frame_height", 0))
    if dst_w <= 1 or dst_h <= 1 or src_w <= 1 or src_h <= 1:
        return None

    x1, y1, x2, y2 = [float(v) for v in bbox01]
    denom_dx = float(dst_w - 1)
    denom_dy = float(dst_h - 1)
    denom_sx = float(src_w - 1)
    denom_sy = float(src_h - 1)
    if denom_dx <= 1e-6 or denom_dy <= 1e-6 or denom_sx <= 1e-6 or denom_sy <= 1e-6:
        return None

    corners_dst = np.asarray(
        [
            [x1 * denom_dx, y1 * denom_dy, 1.0],
            [x2 * denom_dx, y1 * denom_dy, 1.0],
            [x2 * denom_dx, y2 * denom_dy, 1.0],
            [x1 * denom_dx, y2 * denom_dy, 1.0],
        ],
        dtype=np.float32,
    )
    src_hom = corners_dst @ H_inv.T
    w = src_hom[:, 2:3]
    if not np.isfinite(src_hom).all() or not np.isfinite(w).all():
        return None
    valid = np.abs(w) > 1e-9
    if not bool(valid.all()):
        return None
    src_xy = src_hom[:, 0:2] / w
    if not np.isfinite(src_xy).all():
        return None

    xs = src_xy[:, 0] / denom_sx
    ys = src_xy[:, 1] / denom_sy
    min_x = float(np.min(xs))
    min_y = float(np.min(ys))
    max_x = float(np.max(xs))
    max_y = float(np.max(ys))
    return (min_x, min_y, max_x, max_y)


def _uncrop_bbox01(
    bbox01: tuple[float, float, float, float],
    crop_bbox01: tuple[float, float, float, float],
) -> tuple[float, float, float, float]:
    # Convert a bbox relative to the cropped frame back into the original frame space.
    x1, y1, x2, y2 = [float(v) for v in bbox01]
    cx1, cy1, cx2, cy2 = [float(v) for v in crop_bbox01]
    cw = max(0.0, cx2 - cx1)
    ch = max(0.0, cy2 - cy1)
    return (
        cx1 + (x1 * cw),
        cy1 + (y1 * ch),
        cx1 + (x2 * cw),
        cy1 + (y2 * ch),
    )


def _bbox_iou01(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
) -> float:
    ax1, ay1, ax2, ay2 = [float(v) for v in a]
    bx1, by1, bx2, by2 = [float(v) for v in b]

    ix1 = max(ax1, bx1)
    iy1 = max(ay1, by1)
    ix2 = min(ax2, bx2)
    iy2 = min(ay2, by2)

    iw = max(0.0, ix2 - ix1)
    ih = max(0.0, iy2 - iy1)
    inter = iw * ih
    if inter <= 0.0:
        return 0.0

    aw = max(0.0, ax2 - ax1)
    ah = max(0.0, ay2 - ay1)
    bw = max(0.0, bx2 - bx1)
    bh = max(0.0, by2 - by1)
    union = (aw * ah) + (bw * bh) - inter
    if union <= 0.0:
        return 0.0

    return max(0.0, min(1.0, inter / union))


def _bbox_center01(bbox: tuple[float, float, float, float]) -> tuple[float, float]:
    x1, y1, x2, y2 = [float(v) for v in bbox]
    return ((x1 + x2) * 0.5, (y1 + y2) * 0.5)


def _bbox_area01(bbox: tuple[float, float, float, float]) -> float:
    x1, y1, x2, y2 = [float(v) for v in bbox]
    return max(0.0, x2 - x1) * max(0.0, y2 - y1)


def _tracking_key(source_stream_id: str, detection: YoloObject, index: int) -> str:
    if detection.tracking_id:
        return detection.tracking_id
    x1, y1, x2, y2 = detection.bbox01
    bbox_key = f"{int(x1 * 1000)}_{int(y1 * 1000)}_{int(x2 * 1000)}_{int(y2 * 1000)}"
    return f"{source_stream_id}:{detection.category}:{index}:{bbox_key}"
