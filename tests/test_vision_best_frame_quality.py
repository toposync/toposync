"""Quality comparisons use controlled pixels, never the user's camera feed."""

import asyncio
import time
from copy import deepcopy
from dataclasses import replace

import cv2
import numpy as np
import pytest
from toposync_ext_vision.pipelines.schemas import BestFrameConfig
from toposync_ext_vision.processing.frame_quality import crop_eligibility_problem, evaluate_frame
from toposync_ext_vision.processing.tasks.best_frame import BestFrameRuntime
from toposync_ext_vision.processing.tasks.crop_objects import VisionCropObjectsRuntime

from toposync.runtime.pipelines.image_geometry import image_geometry, transformed_geometry
from toposync.runtime.pipelines.runtime import Artifact, Lifecycle, Packet

BOX = (0.25, 0.25, 0.75, 0.75)


def packet(image, *, boxes=None, subject=None, detections=None):
    evidence = {"capture_instance": "test", "sequence": 1, "generation": 0}
    geometry = image_geometry(image.shape[1], image.shape[0], evidence)
    payload = {
        "frame_ts": 1,
        "capture_evidence": evidence,
        "subject": subject,
        "vision": {"detections": detections},
    }
    if boxes is not None:
        payload["motion"] = {
            "frame_ts": 1,
            "capture_evidence": dict(evidence),
            "image_geometry": deepcopy(geometry),
            "artifact_name": "main",
            "bboxes01": boxes,
            "active": bool(boxes),
            "hold_active": True,
        }
    return Packet.create(
        stream_id="camera",
        payload=payload,
        artifacts={"main": Artifact("main", image, metadata={"image_geometry": geometry})},
    )


def test_moving_subject_beats_sharp_background_without_mutating_the_frame():
    texture = ((np.indices((120, 120)).sum(axis=0) % 2) * 140 + 50).astype(np.uint8)
    moving = np.full((120, 120), 120, np.uint8)
    moving[30:90, 30:90] = texture[30:90, 30:90]
    still = texture.copy()
    still[30:90, 30:90] = 120
    first, second = packet(moving, boxes=[BOX]), packet(still, boxes=[BOX])
    original = moving.copy()
    config = BestFrameConfig()
    result = evaluate_frame(first, config)
    background = evaluate_frame(second, config)
    assert result.region == "motion" and result.priority == 2
    assert result.components["sharpness"] > 0.99
    assert result.quality > background.quality
    full = BestFrameConfig(region="full")
    assert evaluate_frame(first, full).quality < evaluate_frame(second, full).quality
    assert evaluate_frame(first, full).priority == 0
    assert not np.shares_memory(result.gray, moving)
    np.testing.assert_array_equal(moving, original)


def test_stability_only_compares_the_same_region_and_handles_neutral_first_frame():
    image = np.full((100, 100, 3), 255, np.uint8)
    image[25:75, 25:75] = 0
    source = packet(image, boxes=[BOX])
    config = BestFrameConfig(weights={"stability": 1})
    assert evaluate_frame(source, config).quality == 0.5
    assert evaluate_frame(source, config, np.zeros((20, 20), np.uint8)).quality == 0.5
    assert evaluate_frame(source, config, np.zeros((100, 100), np.uint8)).quality == 1
    assert evaluate_frame(source, config, np.full((100, 100), 255, np.uint8)).quality == 0


@pytest.mark.parametrize(
    "shade, expected", [(0, 0), (10, 0), (11, 1), (244, 1), (245, 0), (255, 0)]
)
def test_exposure_and_flat_image(shade, expected):
    image = np.full((80, 80), shade, np.uint8)
    result = evaluate_frame(packet(image), BestFrameConfig(weights={"exposure": 2}))
    assert result.quality == expected
    assert result.components["sharpness"] == 0


def test_motion_uses_largest_eight_regions_and_prioritizes_active_then_held_then_idle():
    image = np.zeros((180, 320), np.uint8)
    image[80:100, 80:100] = 128
    config = BestFrameConfig(weights={"exposure": 1})
    small = [0.25, 80 / 180, 100 / 320, 100 / 180]
    boxes = [[x / 320, 0, (x + 32) / 320, 0.2] for x in range(0, 256, 32)]
    selected = evaluate_frame(packet(image, boxes=[small, *boxes[:7]]), config)
    assert selected.quality == 1
    limited = evaluate_frame(packet(image, boxes=[small, *boxes]), config)
    assert limited.quality == 0
    assert limited.priority == 2
    held = packet(image, boxes=[])
    assert evaluate_frame(held, config).priority == 1
    held.payload["motion"]["hold_active"] = False
    assert evaluate_frame(held, config).priority == 0


@pytest.mark.parametrize("failure", ["artifact", "time", "capture", "geometry", "ptz", "bad_box"])
def test_untrusted_motion_falls_back_to_the_full_scene(failure):
    image = np.zeros((360, 640, 3), np.uint8)
    item = packet(image, boxes=[BOX])
    motion = item.payload["motion"]
    if failure == "artifact":
        motion["artifact_name"] = "other"
    if failure == "time":
        motion["frame_ts"] = 2
    if failure == "capture":
        motion["capture_evidence"]["sequence"] = 2
    if failure == "geometry":
        motion["image_geometry"]["to_source"][0][2] = 42
    if failure == "ptz":
        item.payload["pan_tilt_zoom_state"] = {"geometry_safe": False}
    if failure == "bad_box":
        motion["bboxes01"] = [[0, 0, float("nan"), 1]]
    result = evaluate_frame(item, BestFrameConfig())
    assert (result.reason, result.region, result.priority) == ("unverified_motion", "full", 0)
    assert result.gray.shape == (180, 320)


def test_region_is_cropped_before_subsampling_and_tiny_edges_use_neighboring_pixels():
    image = np.zeros((720, 1280), np.uint8)
    image[-16:, -16:] = (np.indices((16, 16)).sum(axis=0) % 2) * 255
    item = packet(image, boxes=[[1279 / 1280, 719 / 720, 1, 1]])
    result = evaluate_frame(item, BestFrameConfig())
    assert result.reason == "low_resolution"
    variance = cv2.Laplacian(image[-16:, -16:], cv2.CV_64F).var()
    assert result.components["sharpness"] == pytest.approx(variance / (variance + 100))


@pytest.mark.parametrize(
    "image",
    [
        None,
        b"bytes",
        np.zeros((10, 10, 2), np.uint8),
        np.zeros((20, 20), np.float32),
        np.zeros((1, 10), np.uint8),
    ],
)
def test_never_uses_an_alternative_to_the_selected_image(image):
    source = packet(np.ones((40, 40), np.uint8))
    config = BestFrameConfig(input_artifact_name="detail")
    invalid = source.with_artifact(Artifact("detail", image, reference="do-not-open"))
    assert evaluate_frame(invalid, config).quality is None
    private = source.with_artifact(Artifact("detail", np.ones((40, 40), np.uint8), private=True))
    result = evaluate_frame(private, config)
    assert result.quality is None and result.gray is None and not result.components


def test_detection_chooses_best_region_and_passage_never_borrows_a_peer():
    image = np.zeros((100, 100), np.uint8)
    image[:, 50:] = 128
    first = {"bbox01": [0.1, 0.1, 0.4, 0.9], "score": 0.9}
    second = {"bbox01": [0.6, 0.1, 0.9, 0.9], "score": 0.1}
    source = packet(
        image,
        subject={"id": "event", "bbox01": first["bbox01"], "confidence": 0.8},
        detections=[second, first, second],
    )
    detections = BestFrameConfig(strategy="detections", weights={"exposure": 1})
    scene = evaluate_frame(source, detections)
    assert scene.quality == 1 and scene.components["confidence"] == 0.1
    assert scene.components["size"] == pytest.approx((0.30 * 0.8) ** 0.5)
    assert scene.components["visibility"] == 1
    assert scene.gray is None
    passage = BestFrameConfig(strategy="passage", weights={"exposure": 1})
    observation = evaluate_frame(source, passage)
    assert observation.quality == 0 and observation.components["confidence"] == 0.8
    del source.payload["subject"]["bbox01"]
    assert evaluate_frame(source, passage).quality is None
    source.payload["vision"]["detections"] = []
    assert evaluate_frame(source, detections).quality is None


@pytest.mark.parametrize(
    "box",
    [
        [0.2, 0.3, 0.2, 0.8],
        [0.8, 0.5, 0.5, 0.8],
        [0.1, 0, float("nan"), 1],
        [0, 0, 0, 0],
        None,
        "invalid",
    ],
)
def test_invalid_subject_box_abstains_even_with_a_detection(box):
    source = packet(
        np.zeros((100, 100), np.uint8), subject={"bbox01": box}, detections=[{"bbox01": BOX}]
    )
    result = evaluate_frame(source, BestFrameConfig(strategy="passage"))
    assert result.quality is None and result.reason == "invalid_subject"


def test_missing_and_already_clipped_components_are_omitted_and_weights_renormalized():
    source = packet(np.zeros((100, 100), np.uint8), subject={"bbox01": [0, 0, 0.5, 0.5]})
    config = BestFrameConfig(
        strategy="passage", weights={"confidence": 1, "visibility": 1, "size": 1}
    )
    result = evaluate_frame(source, config)
    assert result.quality == 0.5
    assert "visibility" not in result.components and "confidence" not in result.components
    config = BestFrameConfig(strategy="passage", weights={"confidence": 1})
    assert evaluate_frame(source, config).quality is None
    source.payload["subject"]["confidence"] = 1.1
    assert evaluate_frame(source, config).quality == 1


@pytest.mark.parametrize("method", ["metadata_crop", "payload_crop", "warp", "geometry"])
def test_projection_measures_the_visible_fraction_and_rejects_out_of_view_boxes(method):
    subject = {"bbox01": BOX}
    source = packet(np.zeros((101, 101), np.uint8), subject=subject)
    image = np.zeros((101, 51), np.uint8)
    metadata = {}
    if method == "metadata_crop":
        metadata["bbox01_total"] = [0.5, 0, 1, 1]
    elif method == "payload_crop":
        source.payload["frame_crop"] = {"output_artifact_name": "detail", "bbox01": [0.5, 0, 1, 1]}
    elif method == "warp":
        source.payload["frame_warp"] = {
            "output_artifact_name": "detail",
            "kind": "perspective",
            "homography": [[1, 0, -50], [0, 1, 0], [0, 0, 1]],
            "source_frame_width": 101,
            "source_frame_height": 101,
            "dest_frame_width": 51,
            "dest_frame_height": 101,
        }
    else:
        metadata = transformed_geometry(
            source.artifacts["main"], [[1, 0, -50], [0, 1, 0], [0, 0, 1]], 51, 101
        )
    detail = source.with_artifact(Artifact("detail", image, metadata=metadata))
    config = BestFrameConfig(
        strategy="passage", input_artifact_name="detail", weights={"visibility": 1}
    )
    assert evaluate_frame(detail, config).quality == pytest.approx(0.5)
    subject["bbox01"] = [0.1, 0.1, 0.4, 0.4]
    assert evaluate_frame(detail, config).quality is None
    assert (
        evaluate_frame(
            detail, BestFrameConfig(strategy="passage", weights={"visibility": 1})
        ).quality
        == 1
    )


@pytest.mark.parametrize(
    "failure", ["bad_transform", "stale", "different_subject", "other_capture"]
)
def test_invalid_or_unrelated_crop_metadata_excludes_evidence(failure):
    source = packet(np.zeros((100, 100), np.uint8), subject={"id": "one", "bbox01": BOX})
    metadata = source.artifacts["main"].metadata
    if failure == "bad_transform":
        metadata["image_geometry"]["to_source"] = [[0, 0, 0]] * 3
    elif failure == "stale":
        metadata["image_geometry"]["capture_evidence"]["sequence"] += 1
    else:
        metadata["subject_context"] = {
            "subject_id": "one" if failure == "other_capture" else "two",
            "capture_evidence": {}
            if failure == "other_capture"
            else source.payload["capture_evidence"],
        }
    result = evaluate_frame(source, BestFrameConfig(strategy="passage"))
    assert result.quality is None and result.reason in (
        "invalid_subject",
        "invalid_geometry",
        "image_capture_mismatch",
    )


@pytest.mark.parametrize(
    "config, origin, expected",
    [
        ({}, 16, False),
        ({"padding_ratio": 0.5}, 16, True),
        ({"padding_ratio": 0.5}, 0, False),
        ({"padding_ratio": 0.5, "min_crop_size_px": 9}, 16, False),
        ({"padding_ratio": 0, "min_crop_size_px": 4}, 16, True),
        ({"preserve_scene": True, "min_crop_size_px": 64}, 16, True),
        ({"bbox_field": "person.bbox01", "fallback_to_detections": False}, 16, False),
    ],
)
def test_preflight_matches_actual_crop_without_copying_pixels(config, origin, expected):
    pixels = np.arange(64 * 64, dtype=np.uint8).reshape((64, 64))
    original = pixels.copy()
    box = [origin / 64] * 2 + [(origin + 4) / 64] * 2
    current = packet(pixels, subject={"bbox01": box})
    crop = VisionCropObjectsRuntime({"output_artifact_name": "evidence", **config})
    problem = crop_eligibility_problem(
        current, BestFrameConfig(strategy="passage"), (crop.input_requirement,)
    )
    assert (problem is None) is expected
    if not expected:
        assert problem == ("invalid_subject" if "bbox_field" in config else "crop_too_small")
    result = asyncio.run(crop.process_packet(current, None))
    assert bool(result) is expected
    if config.get("preserve_scene"):
        assert result[0].artifacts["evidence"].data is pixels
    np.testing.assert_array_equal(pixels, original)


def test_preflight_ignores_other_artifacts_and_scoring_only():
    current = packet(np.zeros((96, 96), np.uint8), subject={"bbox01": BOX})
    current = current.with_artifact(Artifact("other", np.zeros((32, 32), np.uint8)))
    requirement = VisionCropObjectsRuntime(
        {"input_artifact_name": "other", "min_crop_size_px": 32}
    ).input_requirement
    assert (
        crop_eligibility_problem(
            current, BestFrameConfig(strategy="passage"), (object(), requirement)
        )
        is None
    )
    score = BestFrameConfig(strategy="passage", input_artifact_name="other", policy="score_only")
    assert crop_eligibility_problem(current, score, (requirement,)) is None


def test_preflight_reprojects_after_an_image_crop():
    box = [0.25, 0.25, 0.50, 0.50]
    current = packet(np.zeros((128, 128), np.uint8), subject={"bbox01": box})
    # The detail covers only the last 4 pixels of the original 32-pixel subject.
    current = current.with_artifact(
        Artifact(
            "detail", np.zeros((128, 68), np.uint8), metadata={"bbox01_total": [60 / 128, 0, 1, 1]}
        )
    )
    config = BestFrameConfig(strategy="passage", input_artifact_name="detail")
    crop = VisionCropObjectsRuntime({"input_artifact_name": "detail"})
    assert crop_eligibility_problem(current, config, (crop.input_requirement,)) == "crop_too_small"
    assert not asyncio.run(crop.process_packet(current, None))


def captured_packet(sequence=1):
    current = packet(np.full((40, 40), 100, np.uint8), boxes=[BOX])
    evidence = current.payload["capture_evidence"]
    evidence.update(published_at=time.time(), sequence=sequence)
    current.artifacts["main"].metadata["image_geometry"]["capture_evidence"] = dict(evidence)
    return current


@pytest.mark.parametrize(
    "problem",
    ["instance", "generation", "sequence", "pub_time", "direct", "epoch", "pose_epoch", "unbound"],
)
def test_conflicting_pixels_never_enter_a_window_or_its_visual_fallback(problem):
    current = captured_packet()
    artifact = current.artifacts["main"]
    pixel_capture = artifact.metadata["image_geometry"]["capture_evidence"]
    expected = "image_capture_mismatch"
    if problem == "instance":
        pixel_capture["capture_instance"] = "other"
    elif problem == "generation":
        pixel_capture["generation"] += 1
    elif problem == "sequence":
        pixel_capture["sequence"] += 1
    elif problem == "pub_time":
        pixel_capture["published_at"] -= 5
    elif problem == "direct":
        artifact.metadata["capture_evidence"] = dict(pixel_capture, generation=50)
    elif problem in ("epoch", "pose_epoch"):
        expected = "ptz_epoch_mismatch"
        current.metadata["ptz_motion_epoch"] = 2
        current.payload["pan_tilt_zoom_state"] = {
            "motion_epoch": 3 if problem == "pose_epoch" else 2,
            "geometry_safe": False,
        }
        if problem == "epoch":
            artifact.metadata["ptz_motion_epoch"] = 1
    else:
        del current.payload["capture_evidence"]
    runtime = BestFrameRuntime({"region": "full"})
    result = evaluate_frame(current, runtime.config)
    assert result.quality is None and result.reason == expected and result.gray is None
    assert asyncio.run(runtime.process_packet(current, None)) == []
    # The bad observation did not consume the first slot or advance the capture cursor.
    [output] = asyncio.run(runtime.process_packet(captured_packet(), None))
    assert output.payload["best_frame"]["reason"] == "first"


@pytest.mark.parametrize("has_packet_evidence", [False, True])
def test_old_sources_without_image_provenance_keep_their_existing_cadence(has_packet_evidence):
    current = captured_packet()
    current.artifacts["main"].metadata.clear()
    if not has_packet_evidence:
        del current.payload["capture_evidence"]
    runtime = BestFrameRuntime({})
    [output] = asyncio.run(runtime.process_packet(current, None))
    assert output.payload["best_frame"]["reason"] == (
        "first" if has_packet_evidence else "freshness_unknown"
    )
    assert asyncio.run(runtime.process_packet(current, None)) == []


def test_foreign_pixels_never_become_evidence_or_poison_the_next_valid_update():
    runtime = BestFrameRuntime({"strategy": "passage"})
    opening = captured_packet()
    opening.payload.update(
        event_id="one",
        subject={
            "id": "one",
            "type": "event",
            "bbox01": BOX,
            "lifecycle_epoch": "passages",
            "lifecycle_sequence": 1,
        },
    )
    opening = replace(opening, lifecycle=Lifecycle.OPEN)
    opening.artifacts["main"].metadata["image_geometry"]["capture_evidence"]["capture_instance"] = (
        "stale"
    )
    [event] = asyncio.run(runtime.process_packet(opening, None))
    assert event.lifecycle == Lifecycle.OPEN and "main" not in event.artifacts
    assert event.payload["best_frame"]["reason"] == "image_capture_mismatch"
    current = captured_packet()
    current.payload.update(event_id="one", subject=opening.payload["subject"])
    [update] = asyncio.run(runtime.process_packet(current, None))
    assert update.payload["best_frame"]["selected"] and "main" in update.artifacts
