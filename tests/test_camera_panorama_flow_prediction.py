"""An optical estimate refines the existing detector forecast without renewing it."""

from copy import deepcopy
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from toposync_ext_cameras import panorama_navigation as navigation
from toposync_ext_cameras.panorama_target_motion import TargetMotion
from toposync_ext_cameras.processing.panorama_mapping import image_pixel_to_ray
from test_camera_panorama_target_compensation import scenario


def prepared(monkeypatch, kind="both"):
    monkeypatch.setattr(navigation.time, "monotonic", lambda: 100.3)
    seed, frame, geometry, _, _ = scenario(kind)
    lens = seed.frame_geometry["lens"]
    ray = np.asarray(
        image_pixel_to_ray(
            0.45 * (lens["width"] - 1),
            0.4 * (lens["height"] - 1),
            lens,
            rotation_matrix=seed.frame_geometry["rotation_matrix"],
        )
    )
    scope = ["front", "wide", "job", 1, "artifact", "geometry"]
    seed.framing["panorama"].update(job_id="job", revision=1, center_ray=ray.tolist())
    motion = TargetMotion()
    basis = np.array([[0, 0, 1], [1, 0, 0], [0, -1, 0]])
    for sequence, timestamp in ((2, 99.6), (3, 99.8), (4, 100.0)):
        rotation = cv2.Rodrigues(np.array([0.0, 0.04 * (timestamp - 100.0), 0.0]))[0]
        observed = basis @ rotation @ basis.T @ ray
        motion.observe(
            dict(
                scope=scope,
                capture_instance="decoder",
                generation=1,
                sequence=sequence,
                observed_monotonic=timestamp,
            ),
            observed,
            timestamp,
        )
    flow = seed.measure(frame, now=1000.3, frame_geometry=geometry)
    assert flow["status"] == "measured" and flow["camera_compensation"]["status"] == "estimated"
    record = dict(
        capture_evidence=deepcopy(frame["capture_evidence"]),
        frame_geometry=deepcopy(geometry),
        target_flow=flow,
    )
    scanner = SimpleNamespace(checkpoint={"navigation_motion_observations": [record]})
    localizer = SimpleNamespace(
        lens=lens,
        coverage_mask=np.ones((20, 40), np.uint8),
        target_reference=lambda ray: {"id": "reference"},
    )
    navigator = navigation.VisualNavigator(scanner, localizer)
    return navigator, motion, geometry, flow


def test_measured_optical_rate_refines_existing_forecast_without_mutating_detector_history(
    monkeypatch,
):
    navigator, motion, geometry, flow = prepared(monkeypatch)
    before = deepcopy(list(motion.samples))
    identity = motion.identity
    updates = deepcopy(motion.updates)
    baseline = motion.predict_rate(100.3)
    forecast, measurement = navigator._predict_target(motion, geometry, 12, None)
    decision = navigator.scanner.checkpoint["navigation_prediction_attempts"][-1]
    assert decision["flow_refinement"]["status"] == "accepted"
    assert forecast["prediction_source"] == "detector_confirmed_visual_flow"
    assert np.linalg.norm(np.asarray(forecast["ray"]) - baseline["ray"]) > 1e-4
    for key in (
        "horizon_seconds",
        "observation_age_seconds",
        "sequence",
        "observed_start_ray",
        "observed_end_ray",
    ):
        assert forecast[key] == baseline[key]
    assert forecast["physical_capture_verified"] is False
    assert decision["flow_refinement"]["detector_sequence"] == 4
    assert decision["flow_refinement"]["flow_sequence"] == 5
    assert (
        decision["flow_refinement"]["quality_budget_pixels"]
        + decision["flow_refinement"]["detector_disagreement_pixels"]
        <= 6
    )
    assert (
        motion.identity == identity
        and motion.updates == updates
        and len(motion.samples) == len(before)
    )
    for old, new in zip(before, motion.samples):
        assert old[:2] == new[:2]
        np.testing.assert_array_equal(old[2], new[2])


@pytest.mark.parametrize(
    "failure",
    [
        "scope",
        "seed_sequence",
        "seed_ray",
        "epoch",
        "destination",
        "future",
        "interval",
        "low_motion",
        "reversed",
        "pose_noise",
        "spread",
        "fast_rate",
        "invalid_score",
        "missing_compensation",
        "shape",
    ],
)
def test_unqualified_estimate_preserves_detector_prediction(monkeypatch, failure):
    navigator, motion, geometry, flow = prepared(monkeypatch)
    compensated = flow["camera_compensation"]
    if failure == "scope":
        flow["seed_scope"][4] = "other"
    elif failure == "seed_sequence":
        flow["seed_capture_evidence"]["sequence"] = 3
    elif failure == "seed_ray":
        flow["seed_ray"] = [1.0, 0.0, 0.0]
    elif failure == "epoch":
        flow["capture_evidence"]["generation"] = 2
    elif failure == "destination":
        flow["capture_evidence"]["sequence"] = 6
    elif failure == "future":
        flow["publication_interval_seconds"] = 0.4
        flow["capture_evidence"]["published_at"] = 1000.4
        geometry["capture_evidence"]["published_at"] = 1000.4
        record = navigator.scanner.checkpoint["navigation_motion_observations"][0]
        record["capture_evidence"]["published_at"] = 1000.4
        record["frame_geometry"]["capture_evidence"]["published_at"] = 1000.4
    elif failure == "interval":
        flow["publication_interval_seconds"] = float("nan")
    elif failure == "low_motion":
        compensated["source_residual_pixels"] = [0, 0]
    elif failure == "reversed":
        for key in ("world_direction_delta", "world_direction_rate_per_second"):
            compensated[key] = (-np.asarray(compensated[key])).tolist()
    elif failure == "pose_noise":
        compensated["pose_validation_error_sum_pixels"] = 20
    elif failure == "spread":
        compensated["residual_spread_p95_pixels"] = 20
    elif failure == "fast_rate":
        for key in ("world_direction_delta", "world_direction_rate_per_second"):
            compensated[key] = (10 * np.asarray(compensated[key])).tolist()
    elif failure == "invalid_score":
        compensated["pose_validation_error_sum_pixels"] = -1
    elif failure == "missing_compensation":
        compensated["status"] = "unavailable"
    elif failure == "shape":
        compensated["world_direction_rate_per_second"] = [1, 2]
    baseline = motion.predict_rate(100.3)
    result = navigator._predict_target(motion, geometry, 12, None)
    assert result is not None
    assert result[0]["ray"] == baseline["ray"]
    assert "prediction_source" not in result[0]
    assert (
        navigator.scanner.checkpoint["navigation_prediction_attempts"][-1]["flow_refinement"][
            "status"
        ]
        == "unavailable"
    )


def test_background_following_does_not_supply_motion_for_a_walking_detector_target(monkeypatch):
    navigator, motion, geometry, flow = prepared(monkeypatch, "camera_only")
    result = navigator._predict_target(motion, geometry, 12, None)
    assert result[0]["ray"] == motion.predict_rate(100.3)["ray"]
    decision = navigator.scanner.checkpoint["navigation_prediction_attempts"][-1]["flow_refinement"]
    assert decision["reason"] == "target_flow_below_pose_resolution"


@pytest.mark.parametrize("case", ["expired", "short_history", "new_detection"])
def test_flow_never_rescues_expired_identity_or_bootstraps_detector_history(monkeypatch, case):
    navigator, motion, geometry, flow = prepared(monkeypatch)
    if case == "expired":
        monkeypatch.setattr(navigation.time, "monotonic", lambda: 101.1)
    elif case == "short_history":
        motion.samples.popleft()
    else:
        sample = deepcopy(motion.samples[-1][2])
        sample[1] += 0.01
        sample /= np.linalg.norm(sample)
        motion.observe(
            dict(
                scope=list(motion.identity[0]),
                capture_instance="decoder",
                generation=1,
                sequence=6,
                observed_monotonic=100.25,
            ),
            sample,
            100.25,
        )
    result = navigator._predict_target(motion, geometry, 12, None)
    if case == "new_detection":
        assert result is not None and result[0]["sequence"] == 6
        assert "prediction_source" not in result[0]
        assert (
            navigator.scanner.checkpoint["navigation_prediction_attempts"][-1]["flow_refinement"][
                "reason"
            ]
            == "target_flow_binding_mismatch"
        )
    else:
        assert result is None
        assert (
            navigator.scanner.checkpoint["navigation_prediction_attempts"][-1]["outcome"]
            == "motion_prediction_unavailable"
        )


def test_refinement_still_requires_existing_coverage_and_reference_checks(monkeypatch):
    navigator, motion, geometry, flow = prepared(monkeypatch)
    navigator.localizer.coverage_mask.fill(0)
    assert navigator._predict_target(motion, geometry, 12, None) is None
    decision = navigator.scanner.checkpoint["navigation_prediction_attempts"][-1]
    assert "flow_refinement" not in decision and decision["outcome"] == "target_unreachable"


def test_refinement_changes_existing_following_feedback_without_transport_or_new_samples(
    monkeypatch,
):
    navigator, motion, geometry, flow = prepared(monkeypatch)
    navigator.motion_prediction = lambda geometry, seconds: navigator._predict_target(
        motion, geometry, 12, seconds
    )
    model = {"observed_response_seconds": 0.1, "interval_seconds": 0.1, "rate": np.array([0.04, 0])}
    result = navigator._following_control(motion.samples[-1][2], geometry, model, 0.05)
    assert result is not None
    navigator.scanner.checkpoint["navigation_motion_observations"] = []
    baseline = navigator._following_control(motion.samples[-1][2], geometry, model, 0.05)
    assert result["target_rate"][0] == pytest.approx(0.009 / 0.2, abs=0.001)
    assert baseline["target_rate"][0] == pytest.approx(0.04, abs=0.001)
    assert result["desired_rate"][0] < baseline["desired_rate"][0]
    assert result["target_observation_age_seconds"] == baseline["target_observation_age_seconds"]
    assert len(motion.samples) == 3


def test_completed_flow_remains_usable_when_newer_pose_is_published_before_its_flow(monkeypatch):
    navigator, motion, geometry, flow = prepared(monkeypatch)
    newer = deepcopy(geometry)
    newer["capture_evidence"].update(sequence=6, published_at=1000.25)
    # Pose is published first; the new optional flow is still processing.
    navigator.scanner.checkpoint["navigation_motion_observations"].append(
        {"capture_evidence": deepcopy(newer["capture_evidence"]), "frame_geometry": deepcopy(newer)}
    )
    result = navigator._predict_target(motion, newer, 12, None)
    assert result[0].get("prediction_source") == "detector_confirmed_visual_flow"
    decision = navigator.scanner.checkpoint["navigation_prediction_attempts"][-1]["flow_refinement"]
    assert decision["flow_sequence"] == 5 and decision["projection_sequence"] == 6
    assert result[0]["sequence"] == 4


@pytest.mark.parametrize(
    "change", ["older", "epoch", "source", "lens", "same_capture_pose", "future"]
)
def test_later_projection_cannot_rebind_or_rejuvenate_flow(monkeypatch, change):
    navigator, motion, geometry, flow = prepared(monkeypatch)
    if change == "older":
        geometry["capture_evidence"]["sequence"] = 3
    elif change == "epoch":
        geometry["capture_evidence"]["generation"] = 2
    elif change == "source":
        geometry["source_binding"]["source_id"] = "zoom"
    elif change == "lens":
        geometry["lens"]["fx"] *= 1.1
    elif change == "same_capture_pose":
        geometry["rotation_matrix"] = np.eye(3).tolist()
    else:
        geometry["capture_evidence"].update(sequence=6, published_at=1001.0)
    result = navigator._predict_target(motion, geometry, 12, None)
    assert result is not None and "prediction_source" not in result[0]
    assert (
        navigator.scanner.checkpoint["navigation_prediction_attempts"][-1]["flow_refinement"][
            "status"
        ]
        == "unavailable"
    )


def test_recent_flow_rejection_is_not_hidden_by_an_older_usable_estimate(monkeypatch):
    navigator, motion, geometry, flow = prepared(monkeypatch)
    navigator.scanner.checkpoint["navigation_motion_observations"].append(
        {
            "capture_evidence": dict(geometry["capture_evidence"], sequence=6),
            "target_flow": {"status": "unavailable", "reason": "target_flow_inconsistent"},
        }
    )
    result = navigator._predict_target(motion, geometry, 12, None)
    assert result is not None and "prediction_source" not in result[0]
    assert (
        navigator.scanner.checkpoint["navigation_prediction_attempts"][-1]["flow_refinement"][
            "reason"
        ]
        == "target_flow_not_estimated"
    )


def test_completed_flow_projects_on_new_camera_pose_through_existing_feedback(monkeypatch):
    navigator, motion, geometry, flow = prepared(monkeypatch)
    newer = deepcopy(geometry)
    newer["capture_evidence"].update(sequence=6, published_at=1000.25)
    rotation = cv2.Rodrigues(np.array([0.0, 0.002, 0.0]))[0] @ np.asarray(newer["rotation_matrix"])
    newer["rotation_matrix"] = rotation.tolist()
    navigator.scanner.checkpoint["navigation_motion_observations"].append(
        {"capture_evidence": deepcopy(newer["capture_evidence"]), "frame_geometry": deepcopy(newer)}
    )
    navigator.motion_prediction = lambda geometry, seconds: navigator._predict_target(
        motion, geometry, 12, seconds
    )
    model = {
        "observed_response_seconds": 0.1,
        "interval_seconds": 0.1,
        "rate": np.array([-0.04, 0.0]),
    }
    result = navigator._following_control(motion.samples[-1][2], newer, model, 0.05)
    assert result["target_rate"][0] == pytest.approx(0.045, abs=0.001)
    decision = navigator.scanner.checkpoint["navigation_prediction_attempts"][-1]["flow_refinement"]
    assert (
        decision["status"] == "accepted"
        and decision["projection_sequence"] == 6
        and decision["flow_sequence"] == 5
    )
    assert motion.samples[-1][0] == 4


def test_optical_refinement_cannot_rescue_detector_velocity_disagreement(monkeypatch):
    navigator, motion, geometry, flow = prepared(monkeypatch)
    basis = np.array([[0, 0, 1], [1, 0, 0], [0, -1, 0]])
    rotation = cv2.Rodrigues(np.array([0.0, -0.028, 0.0]))[0]
    oldest = motion.samples[0]
    motion.samples[0] = (oldest[0], oldest[1], basis @ rotation @ basis.T @ motion.samples[-1][2])
    assert motion.predict_rate(100.3) is not None
    baseline = deepcopy(navigator.scanner.checkpoint["navigation_motion_observations"])
    navigator.scanner.checkpoint["navigation_motion_observations"] = []
    assert navigator._predict_target(motion, geometry, 12, None) is None
    navigator.scanner.checkpoint["navigation_motion_observations"] = baseline
    assert navigator._predict_target(motion, geometry, 12, None) is None
    assert (
        navigator.scanner.checkpoint["navigation_prediction_attempts"][-1]["outcome"]
        == "velocity_disagreement"
    )


def test_refinement_outside_reference_keeps_the_valid_detector_forecast(monkeypatch):
    navigator, motion, geometry, flow = prepared(monkeypatch)
    baseline = motion.predict_rate(100.3)
    refined, decision = navigator._refine_target_prediction(motion, baseline, geometry, 100.3, 12)
    assert decision["status"] == "accepted"
    navigator.localizer.target_reference = (
        lambda ray: None
        if np.allclose(ray, refined["ray"], atol=1e-8, rtol=0)
        else {"id": "reference"}
    )
    result = navigator._predict_target(motion, geometry, 12, None)
    assert result[0]["ray"] == baseline["ray"] and "prediction_source" not in result[0]
    diagnostic = navigator.scanner.checkpoint["navigation_prediction_attempts"][-1]
    assert diagnostic["outcome"] == "accepted"
    assert diagnostic["flow_refinement"]["reason"] == "target_flow_target_unreachable"
    assert navigator.target_prediction_uncertain is False


def test_refinement_cannot_widen_agreement_with_detector_history(monkeypatch):
    navigator, motion, geometry, flow = prepared(monkeypatch)
    basis = np.array([[0, 0, 1], [1, 0, 0], [0, -1, 0]])
    rotation = cv2.Rodrigues(np.array([0.0, -0.026, 0.0]))[0]
    oldest = motion.samples[0]
    motion.samples[0] = (oldest[0], oldest[1], basis @ rotation @ basis.T @ motion.samples[-1][2])
    for key in (
        "world_direction_rate_per_second",
        "world_direction_delta",
        "source_residual_pixels",
    ):
        flow["camera_compensation"][key] = (
            np.asarray(flow["camera_compensation"][key]) * 2 / 3
        ).tolist()
    baseline = motion.predict_rate(100.3)
    result = navigator._predict_target(motion, geometry, 12, None)
    assert result is not None and result[0]["ray"] == baseline["ray"]
    diagnostic = navigator.scanner.checkpoint["navigation_prediction_attempts"][-1]
    assert diagnostic["flow_refinement"]["reason"] == "target_flow_velocity_disagreement"
    assert diagnostic["outcome"] == "accepted" and navigator.target_prediction_uncertain is False
