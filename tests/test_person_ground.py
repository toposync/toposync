"""Contract and synthetic geometry tests, not human accuracy benchmarks."""

import asyncio
from dataclasses import asdict
import json
import time

import numpy as np
import pytest

from toposync.runtime.pipelines.execution import PipelineRuntimeDependencies
from toposync.runtime.pipelines.runtime import Artifact, Lifecycle, Packet
from toposync.runtime.pipelines.image_geometry import image_geometry
from toposync_ext_cameras.pipelines import person_ground as person_ground_module
from toposync_ext_cameras.pipelines.person_ground import (
    PersonGroundConfig,
    PersonGroundRuntime,
    estimate_body_and_feet,
)
from test_metric_camera import known_camera, projection_fixture


def person_pose(*, hidden=(), actor="person-a", seated=False, raised_left=0.0):
    camera = known_camera()
    positions = {
        "left_hip": (-0.16, 0.92, 0),
        "right_hip": (0.16, 0.92, 0),
        "left_shoulder": (-0.22, 1.394, 0),
        "right_shoulder": (0.22, 1.394, 0),
        "left_knee": (-0.14, 0.49, 0),
        "right_knee": (0.14, 0.49, 0),
        "left_ankle": (-0.13, 0.08, 0),
        "right_ankle": (0.13, 0.08, 0),
        "left_heel": (-0.13, 0, -0.1),
        "right_heel": (0.13, 0, -0.1),
        "left_foot_index": (-0.13, 0, 0.13),
        "right_foot_index": (0.13, 0, 0.13),
    }
    if seated:
        positions.update(
            {
                "left_hip": (-0.16, 0.4, -0.5),
                "right_hip": (0.16, 0.4, -0.5),
                "left_shoulder": (-0.22, 0.8, -0.5),
                "right_shoulder": (0.22, 0.8, -0.5),
            }
        )
    for name in ("left_heel", "left_foot_index"):
        x, y, z = positions[name]
        positions[name] = (x, y + raised_left, z)
    indices = {
        "left_shoulder": 11,
        "right_shoulder": 12,
        "left_hip": 23,
        "right_hip": 24,
        "left_knee": 25,
        "right_knee": 26,
        "left_ankle": 27,
        "right_ankle": 28,
        "left_heel": 29,
        "right_heel": 30,
        "left_foot_index": 31,
        "right_foot_index": 32,
    }
    relative = [None] * 33
    hip_center = np.mean([positions["left_hip"], positions["right_hip"]], axis=0)
    for name, position in positions.items():
        relative[indices[name]] = (
            np.asarray(camera.world_to_camera) @ (np.asarray(position) - hip_center)
        ).tolist()
    return {
        "landmark_reference": "stream_image",
        "landmark_units": "image_fraction",
        "skeleton_id": "mediapipe_pose_33",
        "metadata": {
            "actor_subject_id": actor,
            "image_estimate": {"artifact_name": "frame"},
            "relative_landmarks_3d": {
                "reference": "hip_center_camera_axes",
                "axes": "x_right_y_down_z_away",
                "units": "model_meters",
                "provenance": "image_estimate",
                "positions": relative,
            },
        },
        "landmarks": [
            {
                "index": indices[name],
                "name": name,
                "position": camera.project(point),
                "model_score": 0.95,
                "provenance": "image_estimate",
                "visibility": "occluded"
                if name.split("_")[0] in hidden and ("heel" in name or "foot" in name)
                else "unknown",
            }
            for name, point in positions.items()
        ],
    }


def mapping_config():
    projection = projection_fixture()
    return {
        "ptz_state_fetch": {"enabled": False},
        "calibrated_views": [
            {
                "id": "fixed",
                "stream_scope": {
                    "physical_view_id": "fixed",
                    "compatible_source_ids": ["recording"],
                },
                "projection_quality": {"status": "ready"},
                "projection_model": {
                    "type": "camera_ray_ground_v2",
                    "source_geometry": {"width": 1280, "height": 720},
                    "lens": asdict(projection.lens),
                    "correspondences": [
                        {
                            "id": p.id,
                            "role": p.role,
                            "image": {"x": p.image_u, "y": p.image_v},
                            "world": {"x": p.world_x, "z": p.world_z},
                        }
                        for p in projection.points
                    ],
                },
            }
        ],
    }


def packet(
    timestamp,
    *,
    hidden=(),
    actor="person-a",
    camera="camera-a",
    lifecycle=Lifecycle.UPDATE,
    source="recording",
):
    evidence = {
        "capture_instance": "fixture-decoder",
        "generation": 1,
        "sequence": max(1, int(timestamp * 1000000) + 1),
        "published_at": time.time(),
        "physical_timestamp_verified": False,
    }
    sample = Packet.create(
        stream_id=camera,
        lifecycle=lifecycle,
        artifacts={
            "frame": Artifact(
                "frame",
                np.zeros((720, 1280, 3), dtype=np.uint8),
                metadata={"image_geometry": image_geometry(1280, 720, evidence)},
            )
        },
        payload={
            "camera_id": camera,
            "capture_evidence": evidence,
            "source": {"source_id": source, "view_id": "fixed"},
            "media": {"ts": timestamp, "width": 1280, "height": 720},
            "subject": {"id": actor, "bbox01": [0.35, 0.15, 0.65, 0.6]},
            "world": {"x": 99, "z": 99},
            "vision": {
                "pose_media_ts": timestamp,
                "poses": [person_pose(hidden=hidden, actor=actor)],
            },
        },
    )
    sample.payload["vision"]["pose_frame_packet_id"] = sample.packet_id
    return sample


def test_separate_body_and_feet_estimates_preserve_model_uncertainty():
    result = estimate_body_and_feet(known_camera(), person_pose(), PersonGroundConfig())
    assert result["body"]["status"] == "estimated"
    assert result["body"]["anchor_type"] == "torso_vertical_ground_projection"
    assert result["body"]["uncertainty"]["calibrated"] is False
    for side, x in (("left", -0.13), ("right", 0.13)):
        foot = result["feet"][side]
        assert foot["position"] == pytest.approx([x, 0, 0.015])
        assert foot["contact"] == "candidate"
        assert foot["visibility"] != "visible"
        assert foot["uncertainty_radius_calibrated"] is False
    assert result["feet"]["left"]["position"] != result["feet"]["right"]["position"]
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize("size", [[], [1280], [1280, 720, 3], None])
def test_invalid_source_dimensions_clear_ground_history_until_next_valid_frame(size):
    async def scenario():
        runtime = PersonGroundRuntime({"mapping": mapping_config()}, PipelineRuntimeDependencies())
        await runtime.process_packet(packet(0.0), None)
        assert runtime.history
        incoming = packet(0.25)
        incoming.artifacts["frame"].metadata["image_geometry"]["source_size"] = size
        spatial = (await runtime.process_packet(incoming, None))[0].payload["spatial"]
        assert spatial["camera"]["reason"] == "metric_source_dimensions_required"
        assert "geometry" not in spatial["camera"]
        ground = spatial["person_ground"]
        assert ground["status"] == "unavailable"
        assert ground["feet"] == {"left": None, "right": None}
        assert not runtime.history
        recovered = (await runtime.process_packet(packet(0.5), None))[0].payload["spatial"]
        assert recovered["person_ground"]["status"] == "estimated"
        await runtime.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("rotated", [False, True])
def test_foreign_capture_evidence_cannot_become_current_ground_history(rotated):
    async def scenario():
        runtime = PersonGroundRuntime({"mapping": mapping_config()}, PipelineRuntimeDependencies())
        await runtime.process_packet(packet(0.0), None)
        incoming = packet(0.25)
        geometry = incoming.artifacts["frame"].metadata["image_geometry"]
        geometry["capture_evidence"]["capture_instance"] = "foreign-decoder"
        if rotated:
            geometry["to_source"] = [[0, 1, 0], [-1, 0, 1280], [0, 0, 1]]
        result = (await runtime.process_packet(incoming, None))[0].payload["spatial"][
            "person_ground"
        ]
        assert result["status"] == "unavailable"
        assert result["reason"] == "pose_capture_evidence_mismatch"
        assert result["body"] is None
        assert result["feet"] == {"left": None, "right": None}
        assert not runtime.history
        await runtime.shutdown()

    asyncio.run(scenario())


def test_unverified_pose_image_does_not_allow_2d_fallback():
    async def scenario():
        runtime = PersonGroundRuntime({"mapping": mapping_config()}, PipelineRuntimeDependencies())
        incoming = packet(0.0)
        incoming.artifacts["frame"].metadata["image_geometry"].pop("capture_evidence")
        result = (await runtime.process_packet(incoming, None))[0].payload["spatial"][
            "person_ground"
        ]
        assert result["reason"] == "pose_capture_evidence_required"
        assert not runtime.history
        await runtime.shutdown()

    asyncio.run(scenario())


def test_matching_capture_with_unsupported_3d_axes_preserves_explicit_2d_estimate():
    async def scenario():
        runtime = PersonGroundRuntime({"mapping": mapping_config()}, PipelineRuntimeDependencies())
        incoming = packet(0.0)
        incoming.artifacts["frame"].metadata["image_geometry"]["to_source"] = [
            [0, 1, 0],
            [-1, 0, 1280],
            [0, 0, 1],
        ]
        result = (await runtime.process_packet(incoming, None))[0].payload["spatial"][
            "person_ground"
        ]
        assert result["status"] == "estimated"
        assert result["support_geometry_reason"] == "pose_3d_source_orientation_not_supported"
        assert result["feet"]["left"]["support_consistency"] == "not_checked"
        assert result["feet"]["left"]["contact"] == "candidate"
        await runtime.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("bad_value", ["null_landmark", "string_relative"])
def test_malformed_optional_pose_geometry_abstains_without_runtime_error(bad_value):
    async def scenario():
        runtime = PersonGroundRuntime({"mapping": mapping_config()}, PipelineRuntimeDependencies())
        incoming = packet(0.0)
        pose = incoming.payload["vision"]["poses"][0]
        if bad_value == "null_landmark":
            pose["landmarks"].append(None)
        else:
            pose["metadata"]["relative_landmarks_3d"] = "invalid"
        result = (await runtime.process_packet(incoming, None))[0].payload["spatial"][
            "person_ground"
        ]
        assert result["status"] in ("estimated", "unavailable")
        assert all(
            foot is None or foot.get("contact") != "stationary_support_hypothesis"
            for foot in result["feet"].values()
        )
        await runtime.shutdown()

    asyncio.run(scenario())


def test_closed_ground_subject_cannot_reopen_but_new_identity_can():
    async def scenario():
        runtime = PersonGroundRuntime({"mapping": mapping_config()}, PipelineRuntimeDependencies())
        samples = [packet(0.0), packet(0.25)]
        for sample in samples:
            await runtime.process_packet(sample, None)
        await runtime.process_packet(packet(0.3, lifecycle=Lifecycle.CLOSE), None)
        attempts = [*samples, packet(0.4), packet(0.5, lifecycle=Lifecycle.OPEN), packet(0.0)]
        attempts[-1].payload["capture_evidence"]["generation"] = 2
        attempts[-1].artifacts["frame"].metadata["image_geometry"]["capture_evidence"] = dict(
            attempts[-1].payload["capture_evidence"]
        )
        for sample in attempts:
            result = (await runtime.process_packet(sample, None))[0].payload["spatial"][
                "person_ground"
            ]
            assert result["status"] == "unavailable"
            assert result["reason"] == "subject_closed"
            assert not runtime.history
        # The same label on another camera is a different scoped identity.
        other_camera = packet(0.0, camera="camera-b", lifecycle=Lifecycle.OPEN)
        result = (await runtime.process_packet(other_camera, None))[0].payload["spatial"][
            "person_ground"
        ]
        assert result["status"] == "estimated"
        newer = packet(0.0, actor="new-person", lifecycle=Lifecycle.OPEN)
        newer.payload["capture_evidence"]["generation"] = 2
        newer.artifacts["frame"].metadata["image_geometry"]["capture_evidence"] = dict(
            newer.payload["capture_evidence"]
        )
        result = (await runtime.process_packet(newer, None))[0].payload["spatial"]["person_ground"]
        assert result["status"] == "estimated"
        assert result["feet"]["left"]["contact"] == "candidate"
        await runtime.shutdown()

    asyncio.run(scenario())


def test_no_instantaneous_hidden_feet_are_fabricated_from_height_prior():
    result = estimate_body_and_feet(
        known_camera(), person_pose(hidden=("left", "right")), PersonGroundConfig()
    )
    assert result["body"]["status"] == "estimated"
    assert all(foot["position"] is None for foot in result["feet"].values())


@pytest.mark.parametrize("frame", ["foreign", None])
def test_unverified_pose_frame_cannot_establish_hidden_support(frame):
    async def scenario():
        runtime = PersonGroundRuntime(
            {"mapping": mapping_config(), "complete_hidden_feet": True},
            PipelineRuntimeDependencies(),
        )
        await runtime.process_packet(packet(0.0), None)
        incoming = packet(0.25)
        incoming.payload["vision"]["pose_frame_packet_id"] = frame
        rejected, = await runtime.process_packet(incoming, None)
        hidden, = await runtime.process_packet(packet(0.35, hidden=("left",)), None)
        assert hidden.payload["spatial"]["person_ground"]["feet"]["left"]["position"] is None
        ground = rejected.payload["spatial"]["person_ground"]
        assert ground["status"] == "unavailable" and ground["reason"] == "current_pose_frame_required"
        await runtime.shutdown()

    asyncio.run(scenario())


def test_temporal_hidden_feet_keep_original_evidence_and_expire():
    async def scenario():
        runtime = PersonGroundRuntime(
            {"mapping": mapping_config(), "complete_hidden_feet": True},
            PipelineRuntimeDependencies(),
        )
        for timestamp in (0.0, 0.1, 0.2, 0.3):
            result = (await runtime.process_packet(packet(timestamp), None))[0]
        assert (
            result.payload["spatial"]["person_ground"]["feet"]["left"]["contact"]
            == "stationary_support_hypothesis"
        )
        radii = []
        for timestamp in (0.5, 0.8, 1.09):
            output = (
                await runtime.process_packet(packet(timestamp, hidden=("left", "right")), None)
            )[0]
            assert output.payload["world"] == {"x": 99, "z": 99}
            for foot in output.payload["spatial"]["person_ground"]["feet"].values():
                assert foot["provenance"] == "temporal_prediction"
                assert foot["image_evidence_timestamp"] == 0.3
                assert foot["uncertainty_radius_calibrated"] is False
                assert foot["assumptions"] == [
                    "foot_on_calibrated_plane", "model_landmarks_correct",
                    "recent_stationary_support", "no_unseen_step",
                ]
                assert foot["contact"] == "retained_support_hypothesis"
            radii.append(
                output.payload["spatial"]["person_ground"]["feet"]["left"][
                    "uncertainty_radius_meters"
                ]
            )
        assert radii[0] < radii[1] < radii[2]
        [deadline] = await runtime.process_packet(packet(1.1, hidden=("left",)), None)
        ground = deadline.payload["spatial"]["person_ground"]
        assert ground["feet"]["left"]["position"] is None
        assert ground["feet"]["right"]["position"] is not None
        assert ground["body"]["position"] is not None
        assert ground["valid_for_seconds"] > 0
        expired = (await runtime.process_packet(packet(1.2, hidden=("left", "right")), None))[0]
        assert expired.payload["spatial"]["person_ground"]["feet"]["left"]["position"] is None
        await runtime.shutdown()
        assert not runtime.history

    asyncio.run(scenario())


@pytest.mark.parametrize("visible", ["left_heel", "left_foot_index"])
@pytest.mark.parametrize("shift, expected_retention", [(0.01, True), (0.45, False)])
def test_visible_endpoint_can_invalidate_but_never_refresh_hidden_support(
    visible, shift, expected_retention
):
    async def scenario():
        runtime = PersonGroundRuntime(
            {"mapping": mapping_config(), "complete_hidden_feet": True},
            PipelineRuntimeDependencies(),
        )
        try:
            await runtime.process_packet(packet(0.0), None)
            await runtime.process_packet(packet(0.25), None)
            incoming = packet(0.3, hidden=("left", "right"))
            landmarks = incoming.payload["vision"]["poses"][0]["landmarks"]
            endpoint = next(point for point in landmarks if point["name"] == visible)
            endpoint["visibility"] = "unknown"
            depth = -0.1 if visible == "left_heel" else 0.13
            endpoint["position"] = known_camera().project((-0.13 + shift, 0, depth))
            [output] = await runtime.process_packet(incoming, None)
            feet = output.payload["spatial"]["person_ground"]["feet"]
            assert feet["right"]["contact"] == "retained_support_hypothesis"
            if expected_retention:
                assert feet["left"]["contact"] == "retained_support_hypothesis"
                assert feet["left"]["image_evidence_timestamp"] == 0.25
            else:
                assert feet["left"]["position"] is None
                assert (
                    feet["left"]["reason"] == "visible_foot_landmark_conflicts_with_prior_support"
                )

            [hidden] = await runtime.process_packet(packet(0.4, hidden=("left", "right")), None)
            left = hidden.payload["spatial"]["person_ground"]["feet"]["left"]
            assert (left["position"] is not None) == expected_retention
            [expired] = await runtime.process_packet(packet(1.06, hidden=("left", "right")), None)
            assert expired.payload["spatial"]["person_ground"]["feet"]["left"]["position"] is None
        finally:
            await runtime.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "scene, expected_retention",
    [
        ("covered", True),
        ("edge_between", False),
        ("explicitly_visible", False),
        ("always_flat", False),
    ],
)
def test_conflicting_endpoint_requires_distinguishable_pixels(scene, expected_retention):
    async def scenario():
        runtime = PersonGroundRuntime(
            {"mapping": mapping_config(), "complete_hidden_feet": True},
            PipelineRuntimeDependencies(),
        )
        try:
            for timestamp in (0.0, 0.25):
                observed = packet(timestamp)
                if scene != "always_flat":
                    observed.artifacts["frame"].data[::2, ::2] = 135
                await runtime.process_packet(observed, None)
            incoming = packet(0.3, hidden=("left", "right"))
            camera = known_camera()
            points = incoming.payload["vision"]["poses"][0]["landmarks"]
            toe = next(point for point in points if point["name"] == "left_foot_index")
            toe["visibility"] = "visible" if scene == "explicitly_visible" else "unknown"
            toe["position"] = camera.project((0.32, 0, 0.13))
            if scene == "edge_between":
                start = np.array(camera.project((-0.13, 0, 0.015)))
                end = np.array(toe["position"])
                x, y = np.rint((start + end) / 2 * [1279, 719]).astype(int)
                incoming.artifacts["frame"].data[y, x] = 135
            [out] = await runtime.process_packet(incoming, None)
            feet = out.payload["spatial"]["person_ground"]["feet"]
            assert feet["right"]["contact"] == "retained_support_hypothesis"
            left = feet["left"]
            if expected_retention:
                assert left["contact"] == "retained_support_hypothesis"
                assert left["image_evidence_timestamp"] == 0.25
                assert left["reason"] == "foot_landmark_indistinguishable_in_image"
            else:
                assert left["position"] is None
            [end] = await runtime.process_packet(packet(1.06, hidden=("left", "right")), None)
            assert end.payload["spatial"]["person_ground"]["feet"]["left"]["position"] is None
        finally:
            await runtime.shutdown()

    asyncio.run(scenario())


def test_two_model_endpoints_in_a_uniform_occluder_cannot_renew_or_restart_support():
    async def scenario():
        runtime = PersonGroundRuntime(
            {"mapping": mapping_config(), "complete_hidden_feet": True},
            PipelineRuntimeDependencies(),
        )

        async def observe(timestamp, *, textured=False):
            incoming = packet(timestamp)
            if textured:
                incoming.artifacts["frame"].data[::2, ::2] = 135
            [output] = await runtime.process_packet(incoming, None)
            return output.payload["spatial"]["person_ground"]["feet"]["left"]

        try:
            await observe(0.0, textured=True)
            prior = await observe(0.25, textured=True)
            for timestamp in (0.35, 0.65, 0.95):
                foot = await observe(timestamp)
                assert foot["contact"] == "retained_support_hypothesis"
                assert foot["position"] == prior["position"]
                assert foot["image_evidence_timestamp"] == 0.25
            for timestamp in (1.1, 1.4, 1.7):
                foot = await observe(timestamp)
                assert foot["position"] is None
                assert foot["reason"] == "foot_landmark_indistinguishable_in_image"
            assert (await observe(1.8, textured=True))["contact"] == "candidate"
            assert (await observe(2.1, textured=True))["contact"] == "stationary_support_hypothesis"
        finally:
            await runtime.shutdown()

    asyncio.run(scenario())


def test_contrast_maps_source_coordinates_to_crop_and_excludes_padding():
    from toposync.runtime.pipelines.image_geometry import transformed_geometry

    evidence = {"capture_instance": "unit", "generation": 1, "sequence": 2}
    source = Artifact(
        "frame",
        np.zeros((51, 101, 3), dtype=np.uint8),
        metadata={"image_geometry": image_geometry(101, 51, evidence)},
    )
    crop = np.zeros((41, 61, 3), dtype=np.uint8)
    crop[20, 30] = 255
    transform = np.array([[1, 0, -20], [0, 1, -5], [0, 0, 1]])
    artifact = Artifact("crop", crop, metadata=transformed_geometry(source, transform, 61, 41))
    contrast = person_ground_module._has_pixel_contrast
    assert contrast(artifact, (0.5, 0.5), (0.5, 0.5)) is True
    assert contrast(artifact, (0.34, 0.5), (0.41, 0.5)) is False
    assert contrast(artifact, (0.05, 0.5), (0.34, 0.5)) is None
    # Returning to the source dimensions keeps the intermediate crop domain.
    padded = Artifact(
        "padded",
        source.data,
        metadata=transformed_geometry(artifact, np.linalg.inv(transform), 101, 51),
    )
    assert contrast(padded, (0.05, 0.5), (0.34, 0.5)) is None
    assert contrast(padded, (0.34, 0.5), (0.41, 0.5)) is False


@pytest.mark.parametrize("toe_depth", [-0.1, 0.5])
def test_impossible_current_sole_length_cannot_retain_previous_support(toe_depth):
    async def scenario():
        runtime = PersonGroundRuntime(
            {"mapping": mapping_config(), "complete_hidden_feet": True},
            PipelineRuntimeDependencies(),
        )
        try:
            await runtime.process_packet(packet(0), None)
            await runtime.process_packet(packet(0.25), None)
            incoming = packet(0.3)
            points = incoming.payload["vision"]["poses"][0]["landmarks"]
            toe = next(point for point in points if point["name"] == "left_foot_index")
            toe["position"] = known_camera().project((-0.13, 0.0, toe_depth))
            [output] = await runtime.process_packet(incoming, None)
            left = output.payload["spatial"]["person_ground"]["feet"]["left"]
            assert left["position"] is None
            assert left["reason"] == "foot_support_length_inconsistent"
        finally:
            await runtime.shutdown()

    asyncio.run(scenario())


def test_current_foot_outside_calibrated_ground_invalidates_its_retention():
    async def scenario():
        runtime = PersonGroundRuntime(
            {"mapping": mapping_config(), "complete_hidden_feet": True},
            PipelineRuntimeDependencies(),
        )
        try:
            await runtime.process_packet(packet(0.0), None)
            [stationary] = await runtime.process_packet(packet(0.25), None)
            assert (
                stationary.payload["spatial"]["person_ground"]["feet"]["left"]["contact"]
                == "stationary_support_hypothesis"
            )
            incoming = packet(0.30, hidden=("right",))
            camera = known_camera()
            outside = camera.project((-2.2, 0, -0.1))
            assert outside is not None and all(0 <= value <= 1 for value in outside)
            assert camera.point_at_height(outside, 0) is None
            landmarks = incoming.payload["vision"]["poses"][0]["landmarks"]
            next(point for point in landmarks if point["name"] == "left_heel")["position"] = outside
            [output] = await runtime.process_packet(incoming, None)
            feet = output.payload["spatial"]["person_ground"]["feet"]
            assert feet["right"]["contact"] == "retained_support_hypothesis"
            assert feet["left"]["position"] is None
            assert feet["left"]["reason"] == "foot_projection_unavailable"
            [hidden] = await runtime.process_packet(packet(0.4, hidden=("left", "right")), None)
            assert hidden.payload["spatial"]["person_ground"]["feet"]["left"]["position"] is None
        finally:
            await runtime.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("offsets", "expected"),
    [
        ([0.007, -0.007] * 5, "stationary_support_hypothesis"),
        ([0.008 * index for index in range(10)], "candidate"),
    ],
)
def test_support_distinguishes_frame_jitter_from_accumulated_motion(offsets, expected):
    async def scenario():
        runtime = PersonGroundRuntime(
            {"mapping": mapping_config(), "complete_hidden_feet": True},
            PipelineRuntimeDependencies(),
        )
        camera = known_camera()
        for index, offset in enumerate(offsets):
            timestamp = index / 30
            incoming = packet(timestamp)
            landmarks = incoming.payload["vision"]["poses"][0]["landmarks"]
            for name, depth in (("left_heel", -0.10), ("left_foot_index", 0.13)):
                landmark = next(point for point in landmarks if point["name"] == name)
                landmark["position"] = camera.project((-0.13 + offset, 0, depth))
            [output] = await runtime.process_packet(incoming, None)
            foot = output.payload["spatial"]["person_ground"]["feet"]["left"]
            if expected == "candidate" or timestamp < 0.20:
                assert foot["contact"] == "candidate"
        assert foot["contact"] == expected
        [hidden] = await runtime.process_packet(packet(10 / 30, hidden=("left",)), None)
        hidden_foot = hidden.payload["spatial"]["person_ground"]["feet"]["left"]
        if expected == "stationary_support_hypothesis":
            assert hidden_foot["contact"] == "retained_support_hypothesis"
            assert hidden_foot["image_evidence_timestamp"] == 9 / 30
            [visible] = await runtime.process_packet(packet(11 / 30), None)
            visible_foot = visible.payload["spatial"]["person_ground"]["feet"]["left"]
            assert visible_foot["contact"] == "candidate"
        else:
            assert hidden_foot["position"] is None
        await runtime.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("torso_shift", "nominal_shift", "expected_contact"),
    [
        (0.0, 0.30, "retained_support_hypothesis"),
        (0.35, 0.0, "unknown"),
    ],
)
def test_retention_checks_observed_torso_motion_at_consistent_heights(
    monkeypatch, torso_shift, nominal_shift, expected_contact
):
    def substitute_nominal(camera, pose, config, **kwargs):
        estimate = estimate_body_and_feet(camera, pose, config, **kwargs)
        # Isolate the nominal anchor from both the observed torso and the support check.
        assert estimate["body"]["status"] == "estimated"
        estimate["body"]["position"] = [pose["metadata"].get("nominal_shift", 0.0), 0.0, 0.0]
        return estimate

    monkeypatch.setattr(person_ground_module, "estimate_body_and_feet", substitute_nominal)

    async def scenario():
        runtime = PersonGroundRuntime(
            {"mapping": mapping_config(), "complete_hidden_feet": True},
            PipelineRuntimeDependencies(),
        )
        await runtime.process_packet(packet(0.0), None)
        await runtime.process_packet(packet(0.25), None)
        incoming = packet(0.30, hidden=("left", "right"))
        pose = incoming.payload["vision"]["poses"][0]
        pose["metadata"]["nominal_shift"] = nominal_shift
        camera = known_camera()
        for landmark in pose["landmarks"]:
            side, joint = landmark["name"].split("_", 1)
            if joint in ("hip", "shoulder"):
                offset, height = (0.16, 0.92) if joint == "hip" else (0.22, 1.394)
                x = torso_shift + (-offset if side == "left" else offset)
                landmark["position"] = camera.project((x, height, 0.0))
        [output] = await runtime.process_packet(incoming, None)
        feet = output.payload["spatial"]["person_ground"]["feet"]
        assert all(foot["contact"] == expected_contact for foot in feet.values())
        await runtime.shutdown()

    asyncio.run(scenario())


def test_state_isolation_close_out_of_order_and_view_change():
    async def scenario():
        runtime = PersonGroundRuntime(
            {"mapping": mapping_config(), "complete_hidden_feet": True},
            PipelineRuntimeDependencies(),
        )
        for timestamp in (0.0, 0.25):
            await runtime.process_packet(packet(timestamp), None)
        separate = (
            await runtime.process_packet(
                packet(0.5, camera="camera-b", hidden=("left", "right")), None
            )
        )[0]
        assert separate.payload["spatial"]["person_ground"]["feet"]["left"]["position"] is None
        stale = (await runtime.process_packet(packet(0.1), None))[0]
        assert (
            stale.payload["spatial"]["person_ground"]["reason"] == "non_increasing_capture_sequence"
        )
        changed = (await runtime.process_packet(packet(0.6, source="other"), None))[0]
        assert changed.payload["spatial"]["person_ground"]["status"] == "unavailable"
        assert len(runtime.history) == 1
        await runtime.process_packet(
            packet(0.7, camera="camera-b", lifecycle=Lifecycle.CLOSE), None
        )
        assert not runtime.history
        await runtime.shutdown()

    asyncio.run(scenario())


def test_completion_is_opt_in_and_missing_pose_cannot_replay_stale_landmarks():
    async def scenario():
        runtime = PersonGroundRuntime({"mapping": mapping_config()}, PipelineRuntimeDependencies())
        for timestamp in (0.0, 0.25):
            await runtime.process_packet(packet(timestamp), None)
        hidden = (await runtime.process_packet(packet(0.5, hidden=("left",)), None))[0]
        assert hidden.payload["spatial"]["person_ground"]["feet"]["left"]["position"] is None
        incoming = packet(0.6)
        incoming.payload["vision"]["pose_media_ts"] = 0.25
        result = (await runtime.process_packet(incoming, None))[0]
        assert (
            result.payload["spatial"]["person_ground"]["reason"]
            == "current_pose_timestamp_required"
        )
        await runtime.shutdown()

    asyncio.run(scenario())


def test_real_tracker_subject_identity_reaches_person_ground():
    from toposync_ext_vision.processing.tasks.tracking import VisionTrackRuntime
    from test_vision_pose_tracking_integration import Context

    async def scenario():
        dependencies = PipelineRuntimeDependencies()
        tracker = VisionTrackRuntime({"default_interval_seconds": 0}, dependencies)
        runtime = PersonGroundRuntime({"mapping": mapping_config()}, dependencies)
        incoming = packet(1.0)
        incoming.payload.pop("subject")
        incoming.payload["vision"]["detections"] = [
            {
                "label": "person",
                "label_id": 0,
                "score": 0.95,
                "bbox01": [0.35, 0.15, 0.65, 0.6],
                "model_id": "fixture",
            }
        ]
        pose = incoming.payload["vision"]["poses"][0]
        pose.update(label="person", bbox01=[0.35, 0.15, 0.65, 0.6])
        pose["metadata"].pop("actor_subject_id")
        pose["metadata"]["source_detection_index"] = 0
        tracked = (await tracker.process_packet(incoming, Context()))[0]
        assert (
            tracked.payload["vision"]["poses"][0]["actor_subject_id"]
            == tracked.payload["subject"]["id"]
        )
        output = (await runtime.process_packet(tracked, Context()))[0]
        assert output.payload["spatial"]["person_ground"]["status"] == "estimated"
        await runtime.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "field,value",
    [
        ("actor_subject_id", "other-person"),
        ("camera_id", "other-camera"),
        ("source_stream_id", "other-source"),
    ],
)
def test_conflicting_explicit_pose_identity_cannot_use_legacy_fallback(field, value):
    async def scenario():
        runtime = PersonGroundRuntime({"mapping": mapping_config()}, PipelineRuntimeDependencies())
        incoming = packet(0.0)
        pose = incoming.payload["vision"]["poses"][0]
        pose[field] = value
        output = (await runtime.process_packet(incoming, None))[0]
        assert output.payload["spatial"]["person_ground"]["status"] == "unavailable"
        assert not runtime.history
        await runtime.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("provenance", ["temporal_prediction", "geometric_hypothesis", None])
def test_inferred_landmarks_never_become_fresh_image_support(provenance):
    async def scenario():
        runtime = PersonGroundRuntime({"mapping": mapping_config()}, PipelineRuntimeDependencies())
        for timestamp in (0.0, 0.1, 0.2, 0.3):
            incoming = packet(timestamp)
            for point in incoming.payload["vision"]["poses"][0]["landmarks"]:
                point["provenance"] = provenance
                point["image_evidence_timestamp"] = -100
            output = (await runtime.process_packet(incoming, None))[0]
            result = output.payload["spatial"]["person_ground"]
            assert result["status"] == "unavailable"
            assert all(foot["position"] is None for foot in result["feet"].values())
        await runtime.shutdown()

    asyncio.run(scenario())


def test_retained_foot_validity_counts_down_from_original_image():
    async def scenario():
        runtime = PersonGroundRuntime(
            {"mapping": mapping_config(), "complete_hidden_feet": True},
            PipelineRuntimeDependencies(),
        )
        for timestamp in (0.0, 0.1, 0.2, 0.3):
            await runtime.process_packet(packet(timestamp), None)
        output = (await runtime.process_packet(packet(0.8, hidden=("left",)), None))[0]
        result = output.payload["spatial"]["person_ground"]
        assert result["feet"]["left"]["valid_for_seconds"] == pytest.approx(0.3)
        assert result["feet"]["right"]["valid_for_seconds"] == pytest.approx(0.8)
        assert result["valid_for_seconds"] == pytest.approx(0.3)
        await runtime.shutdown()

    asyncio.run(scenario())


def test_raised_foot_is_not_projected_into_ground_contact():
    result = estimate_body_and_feet(
        known_camera(),
        person_pose(raised_left=0.35),
        PersonGroundConfig(),
        relative_axes_validated=True,
    )
    assert result["body"]["status"] == "estimated"
    assert result["feet"]["left"]["position"] is None
    assert result["feet"]["left"]["reason"] == "foot_above_other_support"
    assert result["feet"]["right"]["position"] is not None


def test_seated_leg_geometry_invalidates_upright_hypotheses():
    result = estimate_body_and_feet(
        known_camera(), person_pose(seated=True), PersonGroundConfig(), relative_axes_validated=True
    )
    assert result["body"]["status"] == "unavailable"
    assert result["body"]["reason"] == "non_upright_leg_geometry"
    assert all(foot["position"] is None for foot in result["feet"].values())


def test_old_capture_is_rejected_even_in_a_new_packet_envelope():
    async def scenario():
        runtime = PersonGroundRuntime({"mapping": mapping_config()}, PipelineRuntimeDependencies())
        incoming = packet(time.time() - 3600)
        incoming.payload["capture_evidence"]["published_at"] = time.time() - 3600
        assert incoming.age_ms() < 750
        output = (await runtime.process_packet(incoming, None))[0]
        assert output.payload["spatial"]["person_ground"]["reason"] == "frame_too_old"
        assert not runtime.history
        await runtime.shutdown()

    asyncio.run(scenario())


def test_absent_capture_evidence_does_not_invent_freshness_from_media_clock():
    async def scenario():
        runtime = PersonGroundRuntime({"mapping": mapping_config()}, PipelineRuntimeDependencies())
        incoming = packet(time.time())
        incoming.payload.pop("capture_evidence")
        output = (await runtime.process_packet(incoming, None))[0]
        assert output.payload["spatial"]["person_ground"]["reason"] == "capture_evidence_missing"
        await runtime.shutdown()

    asyncio.run(scenario())


def test_stationary_pixels_without_relative_geometry_do_not_establish_support():
    async def scenario():
        runtime = PersonGroundRuntime({"mapping": mapping_config()}, PipelineRuntimeDependencies())
        for timestamp in (0.0, 0.1, 0.2, 0.3):
            incoming = packet(timestamp)
            incoming.payload["vision"]["poses"][0]["metadata"].pop("relative_landmarks_3d")
            output = (await runtime.process_packet(incoming, None))[0]
            feet = output.payload["spatial"]["person_ground"]["feet"]
            assert all(foot["contact"] == "candidate" for foot in feet.values())
            assert all(foot["physical_contact_verified"] is False for foot in feet.values())
        await runtime.shutdown()

    asyncio.run(scenario())


def test_raised_foot_cannot_reuse_a_previous_stationary_support():
    async def scenario():
        runtime = PersonGroundRuntime(
            {"mapping": mapping_config(), "complete_hidden_feet": True},
            PipelineRuntimeDependencies(),
        )
        for timestamp in (0.0, 0.1, 0.2, 0.3):
            await runtime.process_packet(packet(timestamp), None)
        incoming = packet(0.4)
        incoming.payload["vision"]["poses"] = [person_pose(raised_left=0.35)]
        output = (await runtime.process_packet(incoming, None))[0]
        foot = output.payload["spatial"]["person_ground"]["feet"]["left"]
        assert foot["position"] is None
        assert foot["reason"] == "foot_above_other_support"
        await runtime.shutdown()

    asyncio.run(scenario())


def test_duplicate_sample_cannot_build_history_and_decoder_restart_clears_support():
    async def scenario():
        runtime = PersonGroundRuntime(
            {"mapping": mapping_config(), "complete_hidden_feet": True},
            PipelineRuntimeDependencies(),
        )
        await runtime.process_packet(packet(0.0), None)
        duplicate = packet(0.25)
        duplicate.payload["capture_evidence"]["sequence"] = 1
        output = (await runtime.process_packet(duplicate, None))[0]
        assert (
            output.payload["spatial"]["person_ground"]["reason"]
            == "non_increasing_capture_sequence"
        )
        await runtime.process_packet(packet(0.25), None)
        restarted = packet(0.0, hidden=("left", "right"))
        restarted.payload["capture_evidence"]["generation"] = 2
        restarted.artifacts["frame"].metadata["image_geometry"]["capture_evidence"] = (
            restarted.payload["capture_evidence"].copy()
        )
        output = (await runtime.process_packet(restarted, None))[0]
        assert output.payload["spatial"]["person_ground"]["status"] == "estimated"
        assert all(
            foot["position"] is None
            for foot in output.payload["spatial"]["person_ground"]["feet"].values()
        )
        await runtime.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize(("instance", "generation", "published_at"), [
    ("fixture-decoder", 2, 999.9),
    ("fixture-decoder", 2, 999.3),
    ("new-decoder", 1, 999.9),
])
def test_superseded_capture_generation_cannot_resurrect_foot_history(
    monkeypatch, instance, generation, published_at
):
    # A decoder increments its generation even if its publication clock steps back.
    monkeypatch.setattr(time, "time", lambda: 1000.0)

    def sample(timestamp, generation, sequence, published_at, *, decoder="fixture-decoder", hidden=()):
        incoming = packet(timestamp, hidden=hidden)
        incoming.payload["capture_evidence"].update(
            capture_instance=decoder, generation=generation, sequence=sequence, published_at=published_at
        )
        incoming.artifacts["frame"].metadata["image_geometry"]["capture_evidence"] = (
            incoming.payload["capture_evidence"].copy()
        )
        return incoming

    async def scenario():
        runtime = PersonGroundRuntime(
            {"mapping": mapping_config(), "complete_hidden_feet": True},
            PipelineRuntimeDependencies(),
        )
        try:
            first = sample(0.0, generation, 1, published_at, decoder=instance)
            current, = await runtime.process_packet(first, None)
            assert current.payload["spatial"]["person_ground"]["status"] == "estimated"
            history_key = next(iter(runtime.history))
            current_history = runtime.history[history_key]
            results = []
            for incoming in (
                sample(10.0, 1, 101, 999.4),
                sample(10.25, 1, 102, 999.5),
                sample(10.5, 1, 103, 999.6, hidden=("left", "right")),
            ):
                output = (await runtime.process_packet(incoming, None))[0]
                results.append(output.payload["spatial"]["person_ground"])
            observed = {
                "statuses": [result["status"] for result in results],
                "contacts": [(result["feet"]["left"] or {}).get("contact") for result in results],
                "last_provenance": (results[-1]["feet"]["left"] or {}).get("provenance"),
                "history_generation": runtime.history[history_key].capture_generation,
            }
            assert all(result["status"] == "unavailable" for result in results), observed
            assert all(result["reason"] == "superseded_capture_epoch" for result in results)
            assert runtime.history[history_key] is current_history
        finally:
            await runtime.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("history", [False, True])
def test_competing_person_mask_prevents_new_foot_support(history):
    async def scenario():
        runtime = PersonGroundRuntime(
            {"mapping": mapping_config(), "complete_hidden_feet": history},
            PipelineRuntimeDependencies(),
        )
        try:
            for timestamp in (0.0, 0.25):
                await runtime.process_packet(packet(timestamp), None)
            for timestamp in (0.35, 0.65, 1.1):
                incoming = packet(timestamp)
                pose = incoming.payload["vision"]["poses"][0]
                pose["metadata"]["foot_mask_conflicts"] = ["left_foot_index"]
                raw = json.dumps(pose, sort_keys=True)
                [result] = await runtime.process_packet(incoming, None)
                assert json.dumps(result.payload["vision"]["poses"][0], sort_keys=True) == raw
                feet = result.payload["spatial"]["person_ground"]["feet"]
                left = feet["left"]
                assert left["reason"] == "foot_landmark_mask_conflict"
                if history and timestamp < 1:
                    assert left["contact"] == "retained_support_hypothesis"
                    assert left["image_evidence_timestamp"] == 0.25
                else:
                    assert left["position"] is None
                assert feet["right"]["image_evidence_timestamp"] == timestamp
            [reacquired] = await runtime.process_packet(packet(1.2), None)
            assert reacquired.payload["spatial"]["person_ground"]["feet"]["left"]["contact"] == "candidate"
        finally:
            await runtime.shutdown()

    asyncio.run(scenario())


def test_conflicting_heel_does_not_lower_the_other_foot_support_reference():
    camera = known_camera()
    pose = person_pose()
    relative = pose["metadata"]["relative_landmarks_3d"]["positions"]
    lower = np.asarray(camera.world_to_camera) @ [0.0, -0.35, 0.0]
    relative[29] = (np.asarray(relative[29]) + lower).tolist()

    def estimate():
        return estimate_body_and_feet(camera, pose, PersonGroundConfig(), relative_axes_validated=True)["feet"]

    assert estimate()["right"]["reason"] == "foot_above_other_support"
    pose["metadata"]["foot_mask_conflicts"] = ["left_heel"]
    feet = estimate()
    assert feet["left"]["reason"] == "foot_landmark_mask_conflict"
    assert feet["right"]["support_consistency"] == "relative_3d_compatible"

    # The unflagged toe can still contradict a proposed support on the other side.
    toe = np.asarray(relative[31])
    relative[31] = (toe + lower).tolist()
    assert estimate()["right"]["reason"] == "foot_above_other_support"

    # An elevated unflagged endpoint also rules out retaining its own stationary sole.
    relative[31] = (toe - lower).tolist()
    assert estimate()["left"]["reason"] == "foot_above_other_support"


def test_rejected_torso_keeps_independent_foot_failure():
    pose = person_pose()
    for point in pose["landmarks"]:
        if point["name"] == "left_shoulder":
            point["visibility"] = "occluded"
    pose["metadata"]["foot_mask_conflicts"] = ["right_heel"]

    result = estimate_body_and_feet(known_camera(), pose, PersonGroundConfig())

    assert result["body"]["reason"] == "torso_image_evidence_insufficient"
    assert result["feet"]["left"]["reason"] == result["body"]["reason"]
    assert result["feet"]["right"]["reason"] == "foot_landmark_mask_conflict"
    assert all(foot["position"] is None and foot["contact"] == "unknown" for foot in result["feet"].values())


@pytest.mark.parametrize("source_wide", [False, True])
def test_old_close_does_not_remove_new_ground_capture(source_wide):
    async def scenario():
        runtime = PersonGroundRuntime({"mapping": mapping_config()}, PipelineRuntimeDependencies())
        for ts in (1, 2, 2.1):
            incoming = packet(ts)
            if ts > 1:
                ev = incoming.payload["capture_evidence"]
                ev["generation"] = 2
                incoming.artifacts["frame"].metadata["image_geometry"]["capture_evidence"] = ev.copy()
            current, = await runtime.process_packet(incoming, None)
            assert current.payload["spatial"]["person_ground"]["status"] == "estimated"
            if ts == 2:
                late = packet(1.1, lifecycle=Lifecycle.CLOSE)
                if source_wide:
                    late.payload["subject"] = {}
                assert await runtime.process_packet(late, None) == []
        await runtime.shutdown()

    asyncio.run(scenario())


def test_ground_expires_during_mapping_without_renewing_support(monkeypatch):
    async def scenario():
        runtime = PersonGroundRuntime({"mapping": mapping_config()}, PipelineRuntimeDependencies())
        now = 1000.0
        monkeypatch.setattr(time, "monotonic", lambda: now)
        monkeypatch.setattr(time, "time", lambda: now)
        project = runtime.mapping.process_packet

        async def delayed_mapping(incoming, context):
            nonlocal now
            now += 0.2
            return await project(incoming, context)

        monkeypatch.setattr(runtime.mapping, "process_packet", delayed_mapping)
        first = packet(1.0)
        now += 0.6
        output, = await runtime.process_packet(first, None)
        ground = output.payload["spatial"]["person_ground"]
        assert ground["status"] == "unavailable" and ground["reason"] == "frame_too_old"
        assert ground["frame_age_seconds"] == pytest.approx(0.8)
        assert ground["body"] is None and not runtime.history
        fresh, = await runtime.process_packet(packet(1.1), None)
        assert fresh.payload["spatial"]["person_ground"]["status"] == "estimated"
        assert runtime.history
        now += 1
        assert await runtime.on_idle(None) == []
        assert not runtime.history
        await runtime.shutdown()

    asyncio.run(scenario())


def test_slow_media_cannot_extend_publication_deadline_of_hidden_foot(monkeypatch):
    async def scenario():
        runtime = PersonGroundRuntime(
            {"mapping": mapping_config(), "complete_hidden_feet": True},
            PipelineRuntimeDependencies(),
        )
        now = 1000.0
        monkeypatch.setattr(time, "time", lambda: now)
        monkeypatch.setattr(time, "monotonic", lambda: now)
        for timestamp in (0.0, 0.25):
            await runtime.process_packet(packet(timestamp), None)
        now += 0.6
        first, = await runtime.process_packet(packet(0.35, hidden=("left",)), None)
        left = first.payload["spatial"]["person_ground"]["feet"]["left"]
        assert left["age_seconds"] == pytest.approx(0.1)
        assert left["valid_for_seconds"] == pytest.approx(0.2)
        now += 0.3
        second, = await runtime.process_packet(packet(0.45, hidden=("left",)), None)
        feet = second.payload["spatial"]["person_ground"]["feet"]
        assert feet["left"]["position"] is None
        assert feet["right"]["position"] is not None
        await runtime.shutdown()

    asyncio.run(scenario())
