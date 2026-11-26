"""Controls for native image provenance, background ambiguity and bounded wrist history."""

import numpy as np
import pytest

from toposync.runtime.pipelines.image_geometry import image_geometry
from toposync.runtime.pipelines.runtime import Artifact, Packet
from toposync_ext_vision.processing.tasks.gestures import _WristSample
from toposync_ext_vision.processing.wrist_motion import Motion, native_image, wrist_patches


def test_wrist_stroke_uses_contemporaneous_image_displacement():
    segment = object()

    def sample(t, x, shoulder, motion):
        return _WristSample(t, (x - shoulder) / 100, (x, 50), (shoulder, 50), (1, 0), 100, motion)

    anchor = sample(0, 100, 80, Motion(segment, 0, 0))
    # Camera/body moves by 10 px. Pose reports 30 px of additional arm movement.
    assert not sample(0.1, 140, 90, Motion(segment, 12, 0)).supports_stroke_from(anchor, 1)
    assert sample(0.1, 140, 90, Motion(segment, 40, 0)).supports_stroke_from(anchor, 1)
    assert sample(0.1, 80, 90, Motion(segment, -20, 0)).supports_stroke_from(anchor, -1)
    assert sample(0.1, 140, 90, None).supports_stroke_from(anchor, 1)
    assert sample(0.1, 140, 90, Motion(object(), 0, 0)).supports_stroke_from(anchor, 1)


@pytest.mark.parametrize("change", ["none", "private", "sequence", "warp", "source_size"])
def test_wrist_image_requires_matching_native_capture(change):
    evidence = dict(capture_instance="wrist-test", generation=1, sequence=7)
    geometry = image_geometry(64, 48, evidence)
    image = np.zeros((48, 64, 3), np.uint8)
    if change == "sequence":
        geometry["capture_evidence"]["sequence"] -= 1
    elif change == "warp":
        geometry["to_source"][0][2] = 8
    p = Packet.create(
        stream_id="local",
        payload={
            "capture_evidence": evidence,
            "vision": {"pose_source_size": [80, 60] if change == "source_size" else [64, 48]},
        },
        artifacts={
            "main": Artifact(
                "main", image, metadata={"image_geometry": geometry}, private=change == "private"
            )
        },
    )
    source = native_image(p)
    assert (source is not None) == (change == "none")
    if source is not None:
        assert source[0] is image


@pytest.mark.parametrize("textured", [True, False])
@pytest.mark.parametrize("camera_shift", [0, 4])
def test_flow_distinguishes_moving_wrist_from_textured_background(textured, camera_shift):
    cv2 = pytest.importorskip("cv2")
    rng = np.random.default_rng(20261126)
    background = cv2.GaussianBlur(rng.integers(0, 256, (200, 250), dtype=np.uint8), (3, 3), 0.6)
    texture = rng.integers(60, 234, (51, 25), dtype=np.uint8)

    def patches(sequence, x, shift, previous, generation=1):
        image = np.roll(background, shift, axis=1)
        image[75:126, x - 12 : x + 13] = texture if textured else 128
        image = np.repeat(image[:, :, None], 3, axis=2)
        points = {
            "right_wrist": (x, 100),
            "right_elbow": (120, 125),
            "right_shoulder": (130, 30),
            "left_shoulder": (150, 30),
            "right_hip": (130, 158),
            "left_hip": (150, 158),
        }
        result = wrist_patches((image, ("test", generation, 250, 200, sequence)), points, previous)
        assert set(result) == {"right"}
        assert not np.shares_memory(result["right"].pixels, image)
        assert result["right"].pixels.nbytes <= 241**2
        return result

    original = patches(1, 100, 0, {})
    shifted = patches(2, 106 + camera_shift, camera_shift, original)
    motion = shifted["right"].motion
    assert (motion.start is original["right"].motion.start) == textured
    if textured:
        assert motion.dx == pytest.approx(6 + camera_shift, abs=1)
        assert motion.dy == pytest.approx(0, abs=1)
    for sequence, generation in [(1, 1), (3, 2)]:
        restarted = patches(sequence, 112, camera_shift, shifted, generation)
        assert restarted["right"].motion.start is not motion.start
