"""Exact flow inputs use the existing private, bounded post-Stop replay writer."""

import asyncio
from contextlib import nullcontext
from copy import deepcopy
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import cv2
import numpy as np
import pytest

from toposync.runtime.pipelines.image_geometry import image_geometry, transformed_geometry
from toposync.runtime.pipelines.runtime import Artifact
from toposync_ext_cameras import panorama_navigation as navigation
from toposync_ext_cameras import panorama_scan as scan
from toposync_ext_cameras.panorama_target_motion import TargetImageSeed
from toposync_ext_cameras.processing.panorama_correspondences import track_image_points
from test_camera_panorama_scan import SimulatedCamera, _progress


def inputs(*, crop=False, large=False, lost=False):
    width, height = (1920, 1080) if large else (320, 180)
    raster = cv2.resize(
        np.random.default_rng(1729).integers(0, 256, (45, 80), np.uint8), (width, height)
    )
    capture = {
        "capture_instance": "decoder",
        "generation": 1,
        "sequence": 4,
        "published_at": 1000.0,
    }
    geometry = image_geometry(width, height, capture)
    framing = {
        **capture,
        "camera_id": "front",
        "source_id": "wide",
        "source_width": width,
        "source_height": height,
        "bbox01": [0.3, 0.2, 0.6, 0.6],
    }
    if crop:
        x, y = width // 8, height // 10
        pixels = raster[y : height - y, x : width - x].copy()
        geometry = transformed_geometry(
            Artifact("main", raster, metadata={"image_geometry": geometry}),
            [[1, 0, -x], [0, 1, -y], [0, 0, 1]],
            pixels.shape[1],
            pixels.shape[0],
        )["image_geometry"]
    else:
        pixels = raster
    seed = TargetImageSeed(pixels, geometry, framing)
    current = cv2.warpAffine(raster, np.float32([[1, 0, 4], [0, 1, 2]]), (width, height))
    if lost:
        current.fill(0)
    frame = {
        "image": current,
        "received_monotonic": 10.0,
        "capture_evidence": {**capture, "sequence": 5, "published_at": 1000.1},
    }
    return seed, frame


def observer_with_inputs(*, crop=False, large=False, lost=False):
    seed, frame = inputs(crop=crop, large=large, lost=lost)
    observer = navigation.MotionFrameObservations(None, [], 7)
    result = seed.measure(frame, now=1000.2, retain_inputs=observer._retain_target_inputs)
    assert len(observer.target_inputs) == 2
    observer.closed = True
    return observer, result


@pytest.mark.parametrize("crop", [False, True])
@pytest.mark.parametrize("large", [False, True])
@pytest.mark.parametrize("lost", [False, True])
def test_private_pair_roundtrips_exact_inputs_and_reproduces_measurement(
    tmp_path, crop, large, lost
):
    observer, result = observer_with_inputs(crop=crop, large=large, lost=lost)
    original = [(pixels.copy(), deepcopy(record)) for pixels, record in observer.target_inputs]
    scanner = scan._Scan(SimulatedCamera(), tmp_path, _progress, lambda: False, None)
    scanner.physical_state = "stopped"
    written = asyncio.run(observer.preserve_target_inputs(scanner))
    assert observer.target_inputs is None
    metadata = json.loads((tmp_path / (written["replay_id"] + ".json")).read_text())
    assert metadata["scope"] == "target_flow_input_pair" and metadata["complete"] is True
    assert metadata["analysis_width"] == original[0][0].shape[1]
    assert metadata["attempt"]["outcome"] == "diagnostic_only"
    assert metadata["attempt"]["navigation_command"] == 7
    assert [r["role"] for r in metadata["frames"]] == ["target_seed", "target_current"]
    with np.load(tmp_path / (written["replay_id"] + ".npz"), allow_pickle=False) as data:
        for index, (pixels, record) in enumerate(original):
            restored = data[f"frame_{index}"]
            np.testing.assert_array_equal(restored, pixels)
            assert hashlib.sha256(restored.tobytes()).hexdigest() == record["pixels_sha256"]
            assert metadata["frames"][index] == record
        points = np.asarray(metadata["frames"][0]["points"], np.float32)
        following, valid = track_image_points(data["frame_0"], data["frame_1"], points, 0.75)
    assert int(valid.sum()) == result["retained_points"]
    if lost:
        assert result["status"] == "unavailable"
    else:
        assert result["status"] == "measured"
        matrix = np.asarray(metadata["frames"][0]["image_geometry"]["to_source"])
        displacement = np.median(following[valid] - points[valid], axis=0) @ matrix[:2, :2].T
        assert displacement == pytest.approx(result["source_displacement_pixels"])
    assert not list(tmp_path.glob("*.partial"))


@pytest.mark.parametrize(
    "failure", ["disk", "one_frame_only", "memory", "one_input_memory", "quota", "write"]
)
def test_unavailable_storage_never_writes_half_pair_or_overwrites_prior_evidence(
    tmp_path, monkeypatch, failure
):
    observer, _ = observer_with_inputs(large=True)
    scanner = scan._Scan(SimulatedCamera(), tmp_path, _progress, lambda: False, None)
    scanner.physical_state = "stopped"
    prior = (
        tmp_path / "replay-target-flow-prior.json"
        if failure == "quota"
        else tmp_path / "replay-following-prior.json"
    )
    prior.write_text("preserved evidence")
    if failure == "disk":
        scanner.replay_storage_guard = lambda: nullcontext(0)
    elif failure == "one_frame_only":
        # Enough for one raster plus metadata, deliberately not enough for both inputs.
        available = observer.target_inputs[0][0].nbytes + 100_000
        scanner.replay_storage_guard = lambda: nullcontext(available)
    elif failure == "memory":
        monkeypatch.setattr(scan, "MAX_REPLAY_BYTES", 1)
    elif failure == "one_input_memory":
        ok, encoded = cv2.imencode(
            ".png", observer.target_inputs[0][0], [cv2.IMWRITE_PNG_COMPRESSION, 1]
        )
        assert ok
        monkeypatch.setattr(scan, "MAX_REPLAY_BYTES", encoded.nbytes)
    elif failure == "write":

        def failed(*args, **kwargs):
            raise OSError("private disk details")

        monkeypatch.setattr(scan.zipfile, "ZipFile", failed)
    result = asyncio.run(observer.preserve_target_inputs(scanner))
    assert "replay_id" not in result and result["replay_unavailable"]
    assert list(tmp_path.iterdir()) == [prior]
    assert prior.read_text() == "preserved evidence"
    assert observer.target_inputs is None
    assert "private disk" not in json.dumps(result)


@pytest.mark.parametrize("state,closed", [("moving", True), ("unknown", True), ("stopped", False)])
def test_input_writer_requires_stopped_control_and_drained_observer(state, closed):
    observer, _ = observer_with_inputs()
    observer.closed = closed
    scanner = SimpleNamespace(physical_state=state, _preserve_replay=AsyncMock())
    result = asyncio.run(observer.preserve_target_inputs(scanner))
    assert result == {"replay_unavailable": "control_not_stopped"}
    scanner._preserve_replay.assert_not_awaited()
    assert observer.target_inputs is None


def test_motion_observer_captures_only_first_actual_pair_and_writer_keeps_one_slot(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(navigation.time, "monotonic", lambda: 10.0)
    monkeypatch.setattr(navigation.time, "time", lambda: 1000.2)
    seed, frame = inputs(crop=True)
    model = SimpleNamespace(
        lens={"width": 320, "height": 180, "fx": 190.0, "fy": 190.0, "cx": 159.5, "cy": 89.5},
        locate=lambda image, evidence: {
            "status": "localized",
            "capture_evidence": deepcopy(evidence),
            "rotation_matrix": np.eye(3).tolist(),
            "analysis_width": 320,
            "validation_matches": 20,
            "validation_p95_pixels": 1.0,
            "inlier_fraction": 0.9,
            "reference_id": "reference",
        },
    )
    records = []
    scanner = scan._Scan(SimulatedCamera(), tmp_path, _progress, lambda: False, None)
    scanner.physical_state = "stopped"

    async def run():
        observer = navigation.MotionFrameObservations(
            model, records, 3, target_image_provider=lambda: seed
        )
        observer.offer(frame)
        await observer.worker
        assert records[0]["target_flow"]["status"] == "measured"
        original = observer.target_inputs
        assert original[1][1]["frame_geometry"]["capture_evidence"] == frame["capture_evidence"]
        assert original[1][1]["frame_geometry"]["rotation_matrix"] == np.eye(3).tolist()
        observer._retain_target_inputs([(np.zeros((2, 2), np.uint8), {})])
        assert observer.target_inputs is original
        await observer.close()
        first = await observer.preserve_target_inputs(scanner)
        assert first.get("replay_id")
        duplicate, _ = observer_with_inputs()
        assert await duplicate.preserve_target_inputs(scanner) == {
            "replay_unavailable": "outcome_quota"
        }

    asyncio.run(run())
    assert len(list(tmp_path.glob("replay-target-flow-*.npz"))) == 1
    assert "target_image_seed" not in json.dumps(records)
