"""Known pinhole rotations isolate flow/geometry from detection and pose fitting."""

import asyncio
from copy import deepcopy
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from toposync.runtime.pipelines.image_geometry import image_geometry, transformed_geometry
from toposync.runtime.pipelines.runtime import Artifact
from toposync_ext_cameras.panorama_target_motion import TargetImageSeed
from toposync_ext_cameras.panorama_navigation import MotionFrameObservations
from toposync_ext_cameras.processing.panorama_correspondences import track_image_points


def scenario(kind, crop=False, width=320, axis=1):
    height = width * 9 // 16
    lens = dict(
        width=width,
        height=height,
        fx=width * 0.8,
        fy=width * 0.75,
        cx=(width - 1) * 0.48,
        cy=(height - 1) * 0.52,
    )
    matrix = np.array([[lens["fx"], 0, lens["cx"]], [0, lens["fy"], lens["cy"]], [0, 0, 1.0]])
    capture = dict(capture_instance="decoder", generation=1, sequence=4, published_at=1000.0)
    current_capture = capture | dict(sequence=5, published_at=1000.2)
    binding = dict(
        camera_id="front",
        source_id="wide",
        source_artifact_id="artifact",
        geometry_digest="geometry",
    )
    seed_rotation = cv2.Rodrigues(np.array([0.03, -0.04, 0.01]))[0]
    camera_delta = np.zeros(3)
    camera_delta[axis] = 0.018 if kind != "target_only" else 0
    target_delta = np.zeros(3)
    target_delta[axis] = 0.009 if kind != "camera_only" else 0
    current_rotation = cv2.Rodrigues(camera_delta)[0] @ seed_rotation
    target_rotation = cv2.Rodrigues(target_delta)[0]
    transform = (
        matrix @ current_rotation.T @ target_rotation @ seed_rotation @ np.linalg.inv(matrix)
    )
    static = matrix @ current_rotation.T @ seed_rotation @ np.linalg.inv(matrix)
    raster = cv2.resize(
        np.random.default_rng(1729 + width).integers(0, 256, (45, 80), np.uint8), (width, height)
    )
    current = cv2.warpPerspective(raster, transform, (width, height))
    framing = capture | dict(
        camera_id="front",
        source_id="wide",
        source_width=width,
        source_height=height,
        bbox01=[0.3, 0.2, 0.6, 0.6],
        panorama={"source_artifact_id": "artifact", "geometry_digest": "geometry"},
    )
    origin_geometry = dict(
        capture_evidence=capture,
        lens=lens,
        rotation_matrix=seed_rotation.tolist(),
        analysis_width=width,
        validation_matches=20,
        validation_p95_pixels=0.1,
        inlier_fraction=0.9,
        source_binding=binding,
        reference_id="reference",
    )
    current_geometry = deepcopy(origin_geometry)
    current_geometry.update(
        capture_evidence=deepcopy(current_capture), rotation_matrix=current_rotation.tolist()
    )
    geometry = image_geometry(width, height, capture)
    if crop:
        x, y = width // 8, height // 10
        original = Artifact("main", raster, metadata={"image_geometry": geometry})
        raster = raster[y : height - y, x : width - x].copy()
        geometry = transformed_geometry(
            original, [[1, 0, -x], [0, 1, -y], [0, 0, 1]], raster.shape[1], raster.shape[0]
        )["image_geometry"]
    seed = TargetImageSeed(raster, geometry, framing, frame_geometry=origin_geometry)
    frame = dict(image=current, capture_evidence=current_capture, received_monotonic=10.0)
    return seed, frame, current_geometry, transform, static


def project(points, transform):
    homogeneous = np.column_stack((points, np.ones(len(points)))) @ transform.T
    return homogeneous[:, :2] / homogeneous[:, 2:]


@pytest.mark.parametrize("kind", ["camera_only", "target_only", "both"])
@pytest.mark.parametrize("crop", [False, True])
@pytest.mark.parametrize("width", [320, 1280])
@pytest.mark.parametrize("axis", [0, 1])
def test_flow_compensates_rotation_with_independent_pinhole_oracle(kind, crop, width, axis):
    seed, frame, geometry, transform, static = scenario(kind, crop, width, axis)
    pairs = []
    result = seed.measure(frame, now=1000.3, frame_geometry=geometry, retain_inputs=pairs.extend)
    assert result["status"] == "measured"
    compensated = result["camera_compensation"]
    assert compensated["status"] == "estimated"
    _, valid = track_image_points(pairs[0][0], pairs[1][0], seed.points, 0.75)
    points = (seed.points[valid] + seed.region[:2]) / seed.scale
    expected = np.median(project(points, transform) - project(points, static), axis=0)
    assert compensated["source_residual_pixels"] == pytest.approx(expected, abs=0.35)
    assert compensated["pose_validation_error_sum_pixels"] == pytest.approx(0.2)
    assert compensated["control_eligible"] is False and compensated["identity_verified"] is False
    assert compensated["physical_capture_verified"] is False
    if kind == "camera_only":
        assert np.linalg.norm(result["source_displacement_pixels"]) > 1
        assert np.linalg.norm(compensated["source_residual_pixels"]) < 0.35
        assert np.linalg.norm(compensated["world_direction_delta"]) < 0.002
    else:
        assert np.linalg.norm(compensated["source_residual_pixels"]) > 1
        # Publication timing remains an explicit assumption, never exposure timing.
        assert compensated["world_direction_rate_per_second"] == pytest.approx(
            np.asarray(compensated["world_direction_delta"]) / 0.2
        )
    assert pairs[0][1]["frame_geometry"] == seed.frame_geometry


@pytest.mark.parametrize("which", ["origin", "current"])
@pytest.mark.parametrize(
    "failure",
    [
        "missing",
        "sequence",
        "epoch",
        "timestamp",
        "camera",
        "source",
        "artifact",
        "model",
        "lens",
        "rotation",
        "quality",
        "matches",
    ],
)
def test_unqualified_pose_never_turns_raw_flow_into_world_motion(which, failure):
    seed, frame, current, _, _ = scenario("both")
    geometry = seed.frame_geometry if which == "origin" else current
    if failure == "missing":
        if which == "origin":
            seed.frame_geometry = None
        else:
            current = None
    elif failure == "sequence":
        geometry["capture_evidence"]["sequence"] += 1
    elif failure == "epoch":
        geometry["capture_evidence"]["capture_instance"] = "other"
    elif failure == "timestamp":
        geometry["capture_evidence"]["published_at"] -= 0.1
    elif failure in ("camera", "source", "artifact", "model"):
        key = {
            "camera": "camera_id",
            "source": "source_id",
            "artifact": "source_artifact_id",
            "model": "geometry_digest",
        }[failure]
        geometry["source_binding"][key] = "other"
    elif failure == "lens":
        geometry["lens"]["fx"] *= 1.1
    elif failure == "rotation":
        geometry["rotation_matrix"][0][0] *= 2
    elif failure == "quality":
        geometry["validation_p95_pixels"] = 100
    elif failure == "matches":
        geometry["validation_matches"] = 3
    result = seed.measure(frame, now=1000.3, frame_geometry=current)
    assert result["status"] == "measured"
    assert result["camera_compensation"]["status"] == "unavailable"
    assert "world_direction_rate_per_second" not in result["camera_compensation"]


def test_compensated_measurement_reaches_existing_observer_without_steering(monkeypatch):
    from toposync_ext_cameras import panorama_navigation as navigation

    monkeypatch.setattr(navigation.time, "monotonic", lambda: 10.0)
    monkeypatch.setattr(navigation.time, "time", lambda: 1000.3)
    seed, frame, geometry, _, _ = scenario("camera_only", True)
    model = SimpleNamespace(
        lens=geometry["lens"],
        source_binding=geometry["source_binding"],
        locate=lambda image, evidence: geometry | {"status": "localized"},
    )
    records = []

    async def run():
        observer = MotionFrameObservations(model, records, 1, target_image_provider=lambda: seed)
        observer.offer(frame)
        await observer.worker
        await observer.close()
        assert observer.target_inputs[0][1]["frame_geometry"] == seed.frame_geometry
        assert (
            observer.target_inputs[1][1]["frame_geometry"]["source_binding"]
            == geometry["source_binding"]
        )
        assert observer.latest is records[0]

    asyncio.run(run())
    result = records[0]["target_flow"]["camera_compensation"]
    assert result["status"] == "estimated" and result["control_eligible"] is False
    assert np.linalg.norm(result["source_residual_pixels"]) < 0.35
    assert records[0]["arrival_verified"] is False


@pytest.mark.parametrize("moving", [False, True])
@pytest.mark.parametrize("distortion", [[-0.15, 0.03, 0, 0, 0], [0.1, -0.02, 0.001, -0.002, 0]])
def test_world_direction_compensation_with_distortion_has_independent_3d_oracle(moving, distortion):
    seed, frame, current, _, _ = scenario("both", True, 1280)
    lens = seed.frame_geometry["lens"]
    lens["distortion"] = distortion
    current["lens"] = deepcopy(lens)
    matrix = np.array([[lens["fx"], 0, lens["cx"]], [0, lens["fy"], lens["cy"]], [0, 0, 1.0]])
    rays = np.array([[x, y, 1.0] for x in [-0.2, -0.1, 0.1, 0.2] for y in [-0.1, -0.05, 0.05, 0.1]])
    start_rotation = np.asarray(seed.frame_geometry["rotation_matrix"])
    end_rotation = np.asarray(current["rotation_matrix"])
    target_rotation = cv2.Rodrigues(np.array([0.003, 0.007, -0.002]) if moving else np.zeros(3))[0]
    before = cv2.projectPoints(rays, np.zeros(3), np.zeros(3), matrix, np.array(distortion))[
        0
    ].reshape(-1, 2)
    end_rays = rays @ start_rotation.T @ target_rotation.T @ end_rotation
    after = cv2.projectPoints(end_rays, np.zeros(3), np.zeros(3), matrix, np.array(distortion))[
        0
    ].reshape(-1, 2)
    seed.points = ((before * seed.scale) - seed.region[:2]).astype(np.float32)
    following = ((after * seed.scale) - seed.region[:2]).astype(np.float32)
    result = seed._compensated_flow(
        following, np.ones(len(rays), bool), frame["capture_evidence"], current
    )
    assert result["status"] == "estimated"
    basis = np.array([[0, 0, 1], [1, 0, 0], [0, -1, 0]])
    rays = rays / np.linalg.norm(rays, axis=1)[:, None]
    expected = np.median(
        (rays @ start_rotation.T @ target_rotation.T - rays @ start_rotation.T) @ basis.T, axis=0
    )
    assert result["world_direction_delta"] == pytest.approx(expected, abs=1e-6)
    if not moving:
        assert result["source_residual_pixels"] == pytest.approx([0, 0], abs=0.001)


@pytest.mark.parametrize("texture_seed", [3, 51, 791, 2087])
@pytest.mark.parametrize("size", [(320, 180), (256, 144), (640, 360)])
def test_small_images_keep_bidirectional_correspondence_without_relaxing_error(texture_seed, size):
    width, height = size
    image = cv2.resize(
        np.random.default_rng(texture_seed).integers(0, 256, (45, 80), np.uint8), size
    )
    current = cv2.warpAffine(image, np.float32([[1, 0, 3], [0, 1, 4]]), size)
    mask = np.zeros_like(image)
    mask[height // 4 : 3 * height // 4, width // 4 : 3 * width // 4] = 255
    points = cv2.goodFeaturesToTrack(image, 80, 0.01, 4, mask=mask).reshape(-1, 2)
    following, valid = track_image_points(image, current, points, 0.75)
    assert valid.sum() >= 0.6 * len(points)
    assert np.median(following[valid] - points[valid], axis=0) == pytest.approx([3, 4], abs=0.1)
    _, lost = track_image_points(image, np.zeros_like(image), points, 0.75)
    assert lost.sum() < 0.6 * len(points)


def test_loaded_reference_binding_uses_verified_artifact_digest_not_localizer_telemetry(
    tmp_path, monkeypatch
):
    from collections import OrderedDict
    import json
    from toposync_ext_cameras import panorama
    from toposync_ext_cameras.processing import panorama_localization

    service = object.__new__(panorama.PanoramaService)
    service.root = tmp_path / "panorama"
    service._localizers = OrderedDict()
    service._localization_lock = asyncio.Lock()
    artifact_id, job_id = "a" * 32, "b" * 32
    artifact_directory = tmp_path / "source-panorama" / "artifacts" / artifact_id
    job_directory = tmp_path / "source-panorama" / "jobs" / job_id
    artifact_directory.mkdir(parents=True)
    job_directory.mkdir(parents=True)
    model = {"lens": {"width": 320, "height": 180}, "captures": []}
    (artifact_directory / "model.json").write_text(json.dumps(model))
    (artifact_directory / "artifact.json").write_text(
        json.dumps(
            {"_job_id": job_id, "_files": {"model": "model.json", "coverage": "coverage.png"}}
        )
    )
    (job_directory / "job.json").write_text(
        json.dumps({"camera_id": "front", "source_id": "wide", "_captures": []})
    )
    assert cv2.imwrite(str(artifact_directory / "coverage.png"), np.zeros((10, 10), np.uint8))
    digest = panorama._digest(model)
    binding = {
        "id": artifact_id,
        "geometry": {"model_digest": digest, "projection": "equirectangular"},
    }
    monkeypatch.setattr(
        panorama_localization,
        "PanoramaLocalizer",
        lambda *args, **kwargs: SimpleNamespace(
            model_digest="telemetry-uses-different-json-format"
        ),
    )

    async def run():
        localizer = await service.reference_localizer("front", "wide", binding)
        assert localizer.source_binding == {
            "camera_id": "front",
            "source_id": "wide",
            "source_artifact_id": artifact_id,
            "geometry_digest": digest,
        }
        assert await service.reference_localizer("front", "wide", binding) is localizer
        with pytest.raises(ValueError, match="geometry changed"):
            await service.reference_localizer(
                "front",
                "wide",
                {
                    "id": artifact_id,
                    "geometry": {"model_digest": "changed", "projection": "equirectangular"},
                },
            )

    asyncio.run(run())


def test_projection_outside_current_view_refuses_world_motion():
    seed, frame, current, _, _ = scenario("both")
    current["rotation_matrix"] = cv2.Rodrigues(np.array([0.0, 1.5, 0.0]))[0].tolist()
    result = seed.measure(frame, now=1000.3, frame_geometry=current)
    assert result["status"] == "measured"
    assert result["camera_compensation"]["status"] == "unavailable"
    assert result["camera_compensation"]["reason"] == "target_static_projection_outside"


def test_reversed_motion_changes_estimate_direction_instead_of_reusing_previous_vector():
    seed, frame, current, _, _ = scenario("target_only")
    first = seed.measure(frame, now=1000.3, frame_geometry=current)["camera_compensation"]
    lens = current["lens"]
    matrix = np.array([[lens["fx"], 0, lens["cx"]], [0, lens["fy"], lens["cy"]], [0, 0, 1.0]])
    rotation = np.asarray(current["rotation_matrix"])
    transform = (
        matrix
        @ rotation.T
        @ cv2.Rodrigues(np.array([0.0, -0.009, 0.0]))[0]
        @ rotation
        @ np.linalg.inv(matrix)
    )
    frame["image"] = cv2.warpPerspective(seed.gray, transform, (lens["width"], lens["height"]))
    # Counterfactual on the same seed/capture schedule, not a new observed world trail.
    opposite = seed.measure(frame, now=1000.3, frame_geometry=current)["camera_compensation"]
    assert first["status"] == opposite["status"] == "estimated"
    assert np.dot(first["world_direction_delta"], opposite["world_direction_delta"]) < 0
    assert opposite["control_eligible"] is False


@pytest.mark.parametrize("capture", [None, []])
def test_malformed_pose_provenance_preserves_raw_flow(capture):
    seed, frame, current, _, _ = scenario("both")
    current["capture_evidence"] = capture
    result = seed.measure(frame, now=1000.3, frame_geometry=current)
    assert result["status"] == "measured"
    assert result["camera_compensation"]["status"] == "unavailable"
