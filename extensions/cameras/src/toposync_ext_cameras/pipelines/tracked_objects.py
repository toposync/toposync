"""Individual object observations from a configured camera provider."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from toposync.runtime.camera_providers import CameraProviderUnavailable, call_camera_provider
from toposync.runtime.notifications.occurrences import Identifier, ImageBox, Timestamp
from toposync.runtime.pipelines import OperatorRegistry, Packet, SourceOperatorRuntime
from toposync.runtime.pipelines.packet_contract import (
    build_media_descriptor,
    build_source_descriptor,
)

from ..observation_categories import ObservationCategories, normalize_categories

Label = Annotated[str, Field(min_length=1, max_length=128, strict=True, pattern=r"\S")]


class TrackedObjectsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    provider_id: Identifier | None = None
    camera_id: Identifier | None = None
    source_id: Identifier | None = None
    binding_id: str = Field(default="", max_length=256)
    classes: ObservationCategories = Field(default_factory=list, max_length=256)


class _Observation(BaseModel):
    """Allowlist the non-geometric fields. A bad box need not discard a lifecycle change."""

    model_config = ConfigDict(allow_inf_nan=False, str_strip_whitespace=True)
    type: Literal["new", "update", "end"]
    id: Identifier
    binding_revision: Identifier
    frame_time: Timestamp
    start_time: Timestamp
    end_time: Timestamp | None = None
    label: Label
    score: float = Field(ge=0, le=1, strict=True)
    false_positive: bool = Field(default=False, strict=True)
    stationary: bool | None = Field(default=None, strict=True)
    zones: list[Label] = Field(default_factory=list, max_length=256)


def _image_box(raw: dict) -> tuple[ImageBox | None, str | None]:
    if raw.get("width") is None or raw.get("height") is None:
        return None, "missing_dimensions"
    if raw.get("box") is None:
        return None, "invalid_box" if raw.get("position_reason") == "invalid_box" else "missing_box"
    try:
        return ImageBox(width=raw["width"], height=raw["height"], box=raw["box"]), None
    except ValidationError:
        return None, "invalid_box"


def _original_geometry(data: dict) -> bool:
    """Reject explicit provider or pipeline transforms, even at unchanged resolution."""
    return (
        data.get("geometry_safe", True) is True
        and data.get("ptz_geometry_safe", True) is True
        and not data.get("ptz_view_requires_qualification")
        and not data.get("rotation_degrees")
        and not data.get("mirror_x") and not data.get("mirror_y")
        and not any(data.get(key) is not None for key in (
            "frame_crop", "frame_warp", "image_geometry", "resized_from", "content_rect",
            "pan_tilt_zoom_state", "ptz_motion_epoch",
        ))
    )


def original_observation_box(packet: Packet) -> ImageBox | None:
    """Only the individual provider observation can stand in for its original image."""
    if packet.metadata.get("external_original_geometry") is not True or packet.artifacts:
        return None
    payload = packet.payload
    if "capture_evidence" in payload or not _original_geometry(payload):
        return None
    source = payload.get("source")
    if (not isinstance(source, dict) or source.get("kind") != "video" or not source.get("source_id")
            or not source.get("device_id") or source["device_id"] != payload.get("camera_id")):
        return None
    observation = payload.get("external_observation")
    vision = payload.get("vision")
    media = payload.get("media")
    if not isinstance(observation, dict) or not isinstance(vision, dict) or not isinstance(media, dict):
        return None
    tracks = vision.get("tracks")
    if (not isinstance(tracks, list) or len(tracks) != 1 or not isinstance(tracks[0], dict)
            or vision.get("detections") or vision.get("segmentations")):
        return None
    track = tracks[0]
    stamp = observation.get("frame_time")
    if (not observation.get("provider_id") or not observation.get("binding_revision")
            or not observation.get("id") or observation["id"] != track.get("source_tracking_id")
            or stamp is None or stamp != payload.get("frame_ts") or stamp != media.get("ts")):
        return None
    try:
        box = ImageBox.model_validate(track.get("image_box"))
    except ValidationError:
        return None
    size = (box.width, box.height)
    if (track.get("bbox01") != box.normalized()
            or size != (media.get("width"), media.get("height"))
            or size != (payload.get("frame_width"), payload.get("frame_height"))):
        return None
    return box


class TrackedObjectsRuntime(SourceOperatorRuntime):
    def __init__(self, config, dependencies):
        self.config = TrackedObjectsConfig.model_validate(config)
        self.services = dependencies.services
        self.classes = set(self.config.classes)
        self._subscription = None
        self._pending = None
        self._retry = False
        self._camera = {}
        self._source = {}

    async def prepare(self, context):
        if not all((self.config.provider_id, self.config.camera_id, self.config.source_id)):
            raise ValueError("Select a provider, camera and source for object observations")
        if self.services is None or not self.services.has("cameras.catalog.list"):
            raise RuntimeError("Camera catalog is unavailable")

    async def _subscribe(self):
        catalog = await self.services.call("cameras.catalog.list")
        self._camera = next(
            (
                item
                for item in catalog["cameras"]
                if item["id"] == self.config.camera_id and item["enabled"]
            ),
            {},
        )
        self._source = next(
            (
                item
                for item in self._camera.get("sources", ())
                if item["id"] == self.config.source_id and item["enabled"]
            ),
            {},
        )
        if not self._source:
            raise CameraProviderUnavailable("Camera source is unavailable")
        self._subscription = await call_camera_provider(
            self.services,
            self.config.provider_id,
            "subscribe_objects",
            camera_id=self.config.camera_id,
            source_id=self.config.source_id,
            binding_id=self.config.binding_id,
        )

    def _packet(self, raw: dict) -> Packet | None:
        stream = f"camera:{self.config.camera_id}:source:{self.config.source_id}"
        source = build_source_descriptor(
            device_id=self.config.camera_id,
            source_id=self.config.source_id,
            source_name=self._source.get("name"),
            kind=self._source.get("kind"),
            view_id=self._source.get("view_id"),
            role=self._source.get("role"),
        )
        external = {
            "provider_id": self.config.provider_id,
            "binding_id": self.config.binding_id,
            "received_at": time.time(),
        }
        payload = {
            "camera_id": self.config.camera_id,
            "camera_name": self._camera.get("name"),
            "source_stream_id": stream,
            "source": source,
            "external_observation": external,
            "vision": {"task": "tracking", "individual_update": True, "tracks": []},
        }
        if raw.get("type") == "interrupted":
            reason = raw.get("reason")
            external.update(
                type="interrupted",
                reason=(
                    reason
                    if isinstance(reason, str) and 0 < len(reason) <= 128
                    else "source_interrupted"
                ),
            )
            return Packet.create(stream_id=stream, payload=payload, preserve_update=True)

        observation = _Observation.model_validate(raw)
        (category,) = normalize_categories([observation.label])
        if (
            self.classes and category not in self.classes
        ) or observation.start_time > observation.frame_time:
            return None
        external.update(observation.model_dump(exclude_none=True))
        # A provider's clock does not establish synchronization with the local video.
        clock = [self.config.provider_id, self.config.binding_id, observation.binding_revision]
        source["clock_domain"] = hashlib.sha256(json.dumps(clock).encode()).hexdigest()
        track = {
            "source_tracking_id": observation.id,
            "label": category,
            "score": observation.score,
        }
        payload["vision"]["tracks"].append(track)
        payload["frame_ts"] = observation.frame_time
        box, reason = _image_box(raw)
        if box is not None:
            track.update(bbox01=box.normalized(), image_box=box.model_dump(mode="json"))
        else:
            track["image_box_reason"] = reason
        if all(type(raw.get(key)) is int and 0 < raw[key] < 2**31 for key in ("width", "height")):
            payload.update(frame_width=raw["width"], frame_height=raw["height"])
        payload["media"] = build_media_descriptor(
            ts=observation.frame_time,
            width=payload.get("frame_width"),
            height=payload.get("frame_height"),
        )
        # No pose can be inferred at the remote observation time. A differently
        # framed video source must not supply its calibration either.
        width, height = self._source.get("width"), self._source.get("height")
        geometry_safe = bool(
            box
            and source.get("view_id")
            and not self._source.get("has_ptz")
            and not self._camera.get("control", {}).get("has_ptz")
            and (
                source.get("kind") == "data"
                or (width and height and width * box.height == height * box.width)
            )
        )
        # ImageBox is in original source pixels by contract. A proportional
        # resize may suit other calibrations, but cannot attest a fixed plane.
        original_geometry = bool(
            geometry_safe and box and source.get("kind") == "video"
            and self._source.get("has_ptz") is False
            and (width, height) == (box.width, box.height)
            and raw.get("view_id", source["view_id"]) == source["view_id"]
            and raw.get("camera_id", self.config.camera_id) == self.config.camera_id
            and raw.get("source_id", self.config.source_id) == self.config.source_id
            and _original_geometry(raw)
        )
        return Packet.create(
            stream_id=stream,
            payload=payload,
            metadata={"ptz_geometry_safe": geometry_safe, "external_original_geometry": original_geometry},
            preserve_update=True,
        )

    async def _read(self, context):
        if self._subscription is None:
            if self._retry:
                await context.sleep(1)
            await self._subscribe()
            self._retry = False
        return await anext(self._subscription)

    async def produce(self, context):
        self._pending = asyncio.create_task(self._read(context))
        try:
            raw = await self._pending
        except (StopAsyncIteration, ValueError, OSError, RuntimeError):
            await self._close_subscription()
            self._retry = True
            return self._packet({"type": "interrupted", "reason": "source_unavailable"})
        finally:
            self._pending = None
        try:
            if not isinstance(raw, dict):
                raise ValueError("Expected object observation")
            return self._packet(raw)
        except ValueError:
            context.inspect("filtered", reason="invalid_object_observation")
            return None

    async def _close_subscription(self):
        subscription, self._subscription = self._subscription, None
        if subscription is not None:
            await subscription.aclose()

    async def run(self, context):
        try:
            await super().run(context)
        finally:
            await self._close_subscription()

    async def shutdown(self):
        if self._pending is not None:
            self._pending.cancel()
            await asyncio.gather(self._pending, return_exceptions=True)
        await self._close_subscription()


def register_tracked_objects_operator(registry: OperatorRegistry) -> None:
    if registry.get("camera.tracked_objects") is not None:
        return
    registry.register_operator(
        operator_id="camera.tracked_objects",
        description="Receive individual tracked objects without opening a video stream.",
        owner="com.toposync.cameras",
        config_model=TrackedObjectsConfig,
        inputs=[],
        outputs=[{"name": "out"}],
        capabilities=["source", "camera", "realtime", "tracking", "origin_only"],
        produces_payload_keys=["camera_id", "source", "vision", "external_observation"],
        produces_source_fields=["device_id", "source_id"],
        share_strategy="never",
        state_kind="runtime_resource",
        can_drop_updates=False,
        pressure_behavior="block",
        ui={
            "pipeline_group": "input",
            "pipeline_order": 25,
            "aliases": ["objects", "tracking", "objetos"],
        },
        runtime_factory=TrackedObjectsRuntime,
    )
