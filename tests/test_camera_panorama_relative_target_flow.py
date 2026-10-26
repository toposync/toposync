"""Fixed detector-image background motion complements the qualified world anchor."""

from copy import deepcopy

import cv2
import numpy as np
import pytest

from test_camera_panorama_target_compensation import scenario, project


def independent_scene(kind="both", *, crop=False, width=640, global_error=3.0, axis=1):
    seed, frame, geometry, target, camera = scenario(kind, crop=crop, width=width, axis=axis)
    # Recover the exact deterministic source, not pixels from a later observation.
    raster = cv2.resize(
        np.random.default_rng(1729 + width).integers(0, 256, (45, 80), np.uint8),
        (width, width * 9 // 16),
    )
    mask = np.zeros_like(raster)
    lower, upper = (
        np.asarray(seed.framing["bbox01"]).reshape(2, 2) * (np.array(raster.shape[::-1]) - 1)
    ).astype(int)
    mask[lower[1] : upper[1] + 1, lower[0] : upper[0] + 1] = 255
    current_mask = cv2.warpPerspective(mask, target, raster.shape[::-1])
    background = cv2.warpPerspective(raster, camera, raster.shape[::-1])
    foreground = cv2.warpPerspective(raster, target, raster.shape[::-1])
    frame["image"] = np.where(current_mask > 0, foreground, background).astype(np.uint8)
    seed.frame_geometry["validation_p95_pixels"] = global_error
    geometry["validation_p95_pixels"] = global_error
    return seed, frame, geometry, target, camera


def test_relative_background_compensation_is_used_without_changing_world_pose():
    seed, frame, geometry, target, camera = independent_scene()
    original = deepcopy(seed.frame_geometry)
    current = deepcopy(geometry)
    result = seed.measure(frame, now=1000.3, frame_geometry=geometry)
    compensation = result["camera_compensation"]
    assert compensation.get("method") == "relative_background_rotation"
    assert (
        compensation["camera_motion_error_pixels"]
        < compensation["pose_validation_error_sum_pixels"]
    )
    assert seed.frame_geometry == original and geometry == current
    points = (seed.points + seed.region[:2]) / seed.scale
    expected = np.median(project(points, target) - project(points, camera), axis=0)
    assert compensation["source_residual_pixels"] == pytest.approx(expected, abs=0.6)


@pytest.mark.parametrize("kind", ["camera_only", "target_only", "both"])
@pytest.mark.parametrize("crop", [False, True])
@pytest.mark.parametrize("axis", [0, 1])
def test_independent_background_and_target_keep_fixed_anchor(kind, crop, axis):
    seed, frame, geometry, target, camera = independent_scene(kind, crop=crop, axis=axis)
    before = (
        seed.gray.copy(),
        seed.points.copy(),
        seed.background_points.copy(),
        deepcopy(seed.framing),
    )
    pairs = []
    result = seed.measure(frame, now=1000.3, frame_geometry=geometry, retain_inputs=pairs.extend)
    compensated = result["camera_compensation"]
    assert compensated["method"] == "relative_background_rotation"
    assert compensated["relative_camera_motion"]["admitted"] is True
    points = (seed.points + seed.region[:2]) / seed.scale
    expected = np.median(project(points, target) - project(points, camera), axis=0)
    assert compensated["source_residual_pixels"] == pytest.approx(expected, abs=0.6)
    assert pairs[0][1]["background_points"] == seed.background_points.tolist()
    for actual, original in zip((seed.gray, seed.points, seed.background_points), before[:3]):
        np.testing.assert_array_equal(actual, original)
        assert not actual.flags.writeable
    assert seed.framing == before[3]
    if kind == "camera_only":
        assert np.linalg.norm(compensated["source_residual_pixels"]) < 0.6
        assert np.linalg.norm(compensated["world_direction_rate_per_second"]) < 0.005


def test_target_is_excluded_from_background_windows_at_both_ends():
    seed, frame, geometry, _, _ = independent_scene()
    box = (
        np.asarray(seed.framing["bbox01"]).reshape(2, 2) * (np.asarray(seed.size) - 1)
        - seed.region[:2]
    )
    assert np.all(
        np.any(
            (seed.background_points < box[0] - 11) | (seed.background_points > box[1] + 11), axis=1
        )
    )
    result = seed.measure(frame, now=1000.3, frame_geometry=geometry)
    relative = result["camera_compensation"]["relative_camera_motion"]
    assert relative["fit"]["validation_matches"] >= 12
    assert relative["fit"]["tracked_points"] <= len(seed.background_points)


@pytest.mark.parametrize(
    "failure", ["missing_background", "clustered_background", "inconsistent_global_pose"]
)
def test_relative_refusal_preserves_qualified_global_compensation(failure):
    seed, frame, geometry, _, _ = independent_scene()
    if failure == "missing_background":
        seed.background_points = np.empty((0, 2), np.float32)
    elif failure == "clustered_background":
        # Valid pixels confined to one corner must not qualify global camera rotation.
        seed.background_points = np.tile(np.array([[20, 20], [24, 24]], np.float32), (50, 1))
    else:
        geometry["rotation_matrix"] = (
            cv2.Rodrigues(np.array([0, 0.04, 0]))[0] @ np.asarray(geometry["rotation_matrix"])
        ).tolist()
    result = seed.measure(frame, now=1000.3, frame_geometry=geometry)
    compensated = result["camera_compensation"]
    assert compensated["status"] == "estimated" and compensated["method"] == "global_frame_poses"
    assert (
        compensated["camera_motion_error_pixels"] == compensated["pose_validation_error_sum_pixels"]
    )


def test_global_pose_disagreement_is_recorded_without_overwriting_either_pose():
    seed, frame, geometry, _, _ = independent_scene()
    geometry["rotation_matrix"] = (
        cv2.Rodrigues(np.array([0, 0.04, 0]))[0] @ np.asarray(geometry["rotation_matrix"])
    ).tolist()
    before = deepcopy(geometry)
    result = seed.measure(frame, now=1000.3, frame_geometry=geometry)
    relative = result["camera_compensation"]["relative_camera_motion"]
    assert relative["status"] == "estimated" and relative["admitted"] is False
    assert relative["global_disagreement_source_pixels"] > 6
    assert geometry == before


def test_relative_estimate_reaches_existing_forecast_and_feedback(monkeypatch):
    import test_camera_panorama_flow_prediction as prediction

    monkeypatch.setattr(prediction, "scenario", lambda kind: independent_scene(kind, width=320))
    navigator, motion, geometry, flow = prediction.prepared(monkeypatch)
    assert flow["camera_compensation"]["method"] == "relative_background_rotation"
    original = deepcopy(list(motion.samples))
    result = navigator._predict_target(motion, geometry, 12, None)
    assert result[0].get("prediction_source") == "detector_confirmed_visual_flow"
    navigator.motion_prediction = lambda geometry, seconds: navigator._predict_target(
        motion, geometry, 12, seconds
    )
    model = {"observed_response_seconds": 0.1, "interval_seconds": 0.1, "rate": np.array([0.04, 0])}
    control = navigator._following_control(motion.samples[-1][2], geometry, model, 0.05)
    assert control["target_rate"][0] == pytest.approx(0.045, abs=0.002)
    flow["camera_compensation"]["method"] = "global_frame_poses"
    fallback = navigator._predict_target(motion, geometry, 12, None)
    assert "prediction_source" not in fallback[0]
    for old, new in zip(original, motion.samples):
        assert old[:2] == new[:2]
        np.testing.assert_array_equal(old[2], new[2])


def test_unadmitted_relative_estimate_cannot_supply_its_lower_error(monkeypatch):
    import test_camera_panorama_flow_prediction as prediction

    monkeypatch.setattr(prediction, "scenario", lambda kind: independent_scene(kind, width=320))
    navigator, motion, geometry, flow = prediction.prepared(monkeypatch)
    flow["camera_compensation"]["relative_camera_motion"]["admitted"] = False
    result = navigator._predict_target(motion, geometry, 12, None)
    assert "prediction_source" not in result[0]
    assert (
        navigator.scanner.checkpoint["navigation_prediction_attempts"][-1]["flow_refinement"][
            "reason"
        ]
        == "target_flow_relative_unqualified"
    )


def test_replay_preserves_background_points_and_reproduces_relative_fit():
    from copy import copy

    seed, frame, geometry, _, _ = independent_scene()
    pairs = []
    expected = seed.measure(frame, now=1000.3, frame_geometry=geometry, retain_inputs=pairs.extend)
    restored = copy(seed)
    restored.gray = pairs[0][0].copy()
    restored.points = np.array(pairs[0][1]["points"], np.float32)
    restored.background_points = np.array(pairs[0][1]["background_points"], np.float32)
    restored.frame_geometry = deepcopy(pairs[0][1]["frame_geometry"])
    actual = restored.measure(frame, now=1000.3, frame_geometry=geometry)
    assert actual == expected


def test_small_material_crop_does_not_fabricate_distributed_background():
    from toposync.runtime.pipelines.image_geometry import image_geometry, transformed_geometry
    from toposync.runtime.pipelines.runtime import Artifact
    from toposync_ext_cameras.panorama_target_motion import TargetImageSeed

    seed, frame, geometry, _, _ = independent_scene()
    width, height = seed.size
    left, top, right, bottom = (
        int(0.29 * width),
        int(0.19 * height),
        int(0.61 * width),
        int(0.61 * height),
    )
    cropped = seed.gray[top:bottom, left:right].copy()
    full = image_geometry(width, height, seed.frame_geometry["capture_evidence"])
    crop_geometry = transformed_geometry(
        Artifact("main", seed.gray, metadata={"image_geometry": full}),
        [[1, 0, -left], [0, 1, -top], [0, 0, 1]],
        cropped.shape[1],
        cropped.shape[0],
    )["image_geometry"]
    cropped_seed = TargetImageSeed(
        cropped, crop_geometry, seed.framing, frame_geometry=seed.frame_geometry
    )
    result = cropped_seed.measure(frame, now=1000.3, frame_geometry=geometry)
    assert result["status"] == "measured"
    assert result["camera_compensation"]["method"] == "global_frame_poses"


def test_occluded_target_cannot_be_replaced_by_well_tracked_background():
    seed, frame, geometry, target, _ = independent_scene()
    width, height = seed.size
    rectangle = np.array([[0.3, 0.2], [0.6, 0.2], [0.6, 0.6], [0.3, 0.6]]) * [width - 1, height - 1]
    polygon = np.rint(project(rectangle, target)).astype(np.int32)
    cv2.fillConvexPoly(frame["image"], polygon, 0)
    result = seed.measure(frame, now=1000.3, frame_geometry=geometry)
    assert result["status"] == "unavailable"
    assert "camera_compensation" not in result


def test_relative_radial_fit_does_not_silently_ignore_other_brown_coefficients():
    seed, frame, geometry, _, _ = independent_scene()
    for pose in [seed.frame_geometry, geometry]:
        pose["lens"]["distortion"] = [0.0, 0.0, 0.001, 0.0, 0.0]
    result = seed.measure(frame, now=1000.3, frame_geometry=geometry)
    compensation = result["camera_compensation"]
    assert compensation["method"] == "global_frame_poses"
    assert compensation["relative_camera_motion"]["reason"] == "target_relative_lens_unsupported"


def test_forecast_rejects_relative_error_inconsistent_with_its_fit(monkeypatch):
    import test_camera_panorama_flow_prediction as prediction

    monkeypatch.setattr(prediction, "scenario", lambda kind: independent_scene(kind, width=320))
    navigator, motion, geometry, flow = prediction.prepared(monkeypatch)
    assert flow["camera_compensation"]["camera_motion_error_pixels"] > 0
    flow["camera_compensation"]["camera_motion_error_pixels"] = 0
    result = navigator._predict_target(motion, geometry, 12, None)
    assert "prediction_source" not in result[0]
