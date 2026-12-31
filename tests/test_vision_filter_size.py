import asyncio

import pytest
from pydantic import ValidationError
from toposync_ext_vision.pipelines.filter_size import (
    SizeFilterConfig,
    SizeFilterRuntime,
    register_size_filter_operator,
)

from toposync.runtime.pipelines import Artifact, Lifecycle, OperatorRegistry, Packet


def test_registration_and_defaults():
    registry = OperatorRegistry()
    register_size_filter_operator(registry)
    register_size_filter_operator(registry)
    operator = registry.get("vision.filter_size")
    assert operator.owner == "com.toposync.vision"
    assert operator.definition.defaults == {"min_long_px": 100, "min_short_px": 0}
    for invalid in (-1, 16385, 5.5, True, "50"):
        with pytest.raises(ValidationError):
            SizeFilterConfig(min_long_px=invalid)


@pytest.mark.parametrize("minimum", [50, 60])
def test_size_limits_preserve_frame_geometry_and_labels(minimum):
    runtime = SizeFilterRuntime({"min_long_px": minimum, "min_short_px": 20})
    wide = {"bbox01": [0.7, 0.2, 0.7 + minimum / 1000, 0.24], "label": "person"}
    tall = {"bbox01": (0.4, 0.7, 0.42, 0.7 + minimum / 500), "label": "dog"}
    detections = [
        wide,
        tall,
        {"bbox01": [0, 0, (minimum - 1) / 1000, 0.04]},
        {"bbox01": [0, 0, 0.2, 19 / 500]},
    ]
    packet = Packet.create(
        stream_id="source",
        payload={
            "frame_width": 1000,
            "frame_height": 500.0,
            "vision": {"detections": detections, "frame": "original"},
        },
        artifacts={"main": Artifact(name="main", data=b"source")},
        metadata={"timestamp": 12.0},
    )
    [filtered] = asyncio.run(runtime.process_packet(packet, None))
    assert filtered.payload["vision"] == {"detections": [wide, tall], "frame": "original"}
    assert filtered.payload["frame_width"] == 1000
    assert filtered.artifacts is packet.artifacts
    assert filtered.metadata is packet.metadata
    assert filtered.packet_id == packet.packet_id
    assert len(packet.payload["vision"]["detections"]) == 4


@pytest.mark.parametrize("width", [None, 0, True, 5.5, 65537, float("inf"), 1000])
def test_invalid_geometry_and_empty_frames_advance_the_tracker(width):
    runtime = SizeFilterRuntime({"min_long_px": 0})
    boxes = [
        [0, 0, 0, 1],
        [1, 0, 0, 1],
        [0, 0, 1, float("nan")],
        [0, False, 1, 1],
        [0, 0, 1, 1.1],
        [0, 0, 1],
        None,
    ]
    if width != 1000:
        boxes.append([0, 0, 1, 1])
    for detections in ([{"bbox01": box} for box in boxes], None, []):
        packet = Packet.create(
            stream_id="source",
            payload={
                "frame_width": width,
                "frame_height": 500,
                "vision": {"detections": detections},
            },
        )
        [filtered] = asyncio.run(runtime.process_packet(packet, None))
        assert filtered.payload["vision"]["detections"] == []
        closed = packet.with_lifecycle(Lifecycle.CLOSE)
        assert asyncio.run(runtime.process_packet(closed, None))[0] is closed
