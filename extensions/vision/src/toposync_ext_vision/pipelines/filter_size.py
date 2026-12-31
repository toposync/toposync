"""Filter individual detections in the coordinate space of the source frame."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from toposync.runtime.pipelines import Lifecycle, OperatorRegistry, Packet, TransformOperatorRuntime


class SizeFilterConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    min_long_px: int = Field(default=100, ge=0, le=16384, strict=True)
    min_short_px: int = Field(default=0, ge=0, le=16384, strict=True)


def _dimension(value: Any) -> int | None:
    if type(value) in (int, float) and 0 < value <= 65536 and int(value) == value:
        return int(value)
    return None


class SizeFilterRuntime(TransformOperatorRuntime):
    def __init__(self, config: dict[str, Any], dependencies: Any = None) -> None:
        self.config = SizeFilterConfig.model_validate(config)

    def _accepts(self, detection: Any, width: int, height: int) -> bool:
        box = detection.get("bbox01") if isinstance(detection, dict) else None
        if not isinstance(box, (list, tuple)) or len(box) != 4:
            return False
        if not all(type(value) in (int, float) and 0 <= value <= 1 for value in box):
            return False
        left, top, right, bottom = box
        if right <= left or bottom <= top:
            return False
        horizontal = (right - left) * width
        vertical = (bottom - top) * height
        # Normalized coordinates can put an exact pixel boundary just below the threshold.
        return (
            max(horizontal, vertical) + 1e-6 >= self.config.min_long_px
            and min(horizontal, vertical) + 1e-6 >= self.config.min_short_px
        )

    async def process_packet(self, packet: Packet, context: Any) -> list[Packet]:
        if packet.lifecycle == Lifecycle.CLOSE:
            return [packet]
        payload = packet.payload
        vision = payload.get("vision")
        vision = vision if isinstance(vision, dict) else {}
        detections = vision.get("detections")
        width = _dimension(payload.get("frame_width"))
        height = _dimension(payload.get("frame_height"))
        kept = []
        if width and height and isinstance(detections, list):
            kept = [item for item in detections if self._accepts(item, width, height)]
        # Empty frames also advance the downstream tracker.
        filtered = {**vision, "detections": kept}
        return [replace(packet, payload={**payload, "vision": filtered})]


def register_size_filter_operator(registry: OperatorRegistry) -> None:
    if registry.get("vision.filter_size") is not None:
        return
    registry.register_operator(
        operator_id="vision.filter_size",
        description="Filter detections by the longer and shorter box sides in source frame pixels.",
        config_model=SizeFilterConfig,
        defaults=SizeFilterConfig().model_dump(),
        inputs=[{"name": "in", "required": True}],
        outputs=[{"name": "out"}],
        requires_payload_keys=["vision", "frame_width", "frame_height"],
        produces_payload_keys=["vision"],
        capabilities=["vision"],
        share_strategy="by_signature",
        state_kind="stateless",
        owner="com.toposync.vision",
        ui={
            "pipeline_group": "vision",
            "pipeline_level": "advanced",
            "aliases": ["size", "pixels", "tamanho", "detecções"],
        },
        runtime_factory=SizeFilterRuntime,
    )
