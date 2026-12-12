"""Synthetic geometry and runtime contracts, not real-human accuracy qualification."""

import asyncio
from copy import deepcopy
from dataclasses import replace
import json
import time

import numpy as np
import pytest

from toposync.runtime.config_store import (
    Composition,
    CompositionElement,
    ConfigStore,
    UserDataPaths,
)
from toposync.runtime.pipelines.execution import PipelineRuntimeDependencies
from toposync.runtime.pipelines.runtime import Artifact, Lifecycle, Packet
from toposync.runtime.pipelines.image_geometry import image_geometry
from toposync_ext_cameras.pipelines.pointing import (
    PointingTargetRuntime, _check_image_axes, _current_pointing_gesture,
)
from toposync_ext_cameras.processing.person_pointing import aligned_pointing_ray, align_pose, pointing_ray, select_target
from test_metric_camera import known_camera
from test_person_ground import mapping_config
from toposync_ext_cameras.pipelines.postprocess import _parse_mapping_control_point_sets_from_props
from toposync_ext_cameras.processing.metric_camera import solve_metric_camera


def scene(scale=1.7, *, both_arms_extended=False):
    camera = replace(known_camera(), calibration_digest="a" * 64, check_errors_meters=(0.01, 0.01))
    coordinates = {
        11: ("left_shoulder", (-0.22, 1.394, 0)),
        12: ("right_shoulder", (0.22, 1.394, 0)),
        13: ("left_elbow", (-0.23, 1.05, 0.02)),
        14: ("right_elbow", (0.50, 1.394, 0)),
        15: ("left_wrist", (-0.15, 0.9, 0.2)),
        16: ("right_wrist", (0.80, 1.394, 0)),
        23: ("left_hip", (-0.16, 0.92, 0)),
        24: ("right_hip", (0.16, 0.92, 0)),
        29: ("left_heel", (-0.13, 0, -0.1)),
        30: ("right_heel", (0.13, 0, -0.1)),
        31: ("left_foot_index", (-0.13, 0, 0.13)),
        32: ("right_foot_index", (0.13, 0, 0.13)),
    }
    if both_arms_extended:
        coordinates[13] = ("left_elbow", (-0.50, 1.394, 0))
        coordinates[15] = ("left_wrist", (-0.80, 1.394, 0))
    relative, landmarks = [None] * 33, []
    for index, (name, world) in coordinates.items():
        relative[index] = (
            np.asarray(camera.world_to_camera) @ (np.asarray(world) - [0, 0.92, 0]) / scale
        ).tolist()
        landmarks.append(
            {
                "index": index,
                "name": name,
                "position": camera.project(world),
                "model_score": 0.95,
                "visibility": "unknown",
                "provenance": "image_estimate",
            }
        )
    pose = {
        "skeleton_id": "mediapipe_pose_33",
        "actor_subject_id": "person",
        "landmark_reference": "stream_image",
        "landmark_units": "image_fraction",
        "landmarks": landmarks,
        "metadata": {
            "actor_subject_id": "person",
            "image_estimate": {"artifact_name": "frame"},
            "relative_landmarks_3d": {
                "reference": "hip_center_camera_axes",
                "units": "model_meters",
                "axes": "x_right_y_down_z_away",
                "provenance": "image_estimate",
                "positions": relative,
            },
        },
    }
    ground = {
        "timestamp": 1.0,
        "body": {"hypotheses": [{"position": [0, 0, 0], "height_meters": 1.7}]},
        "feet": {
            side: {
                "position": [x, 0, 0.015],
                "provenance": "image_estimate",
                "anchor_type": "heel_toe_support_midpoint",
                "image_evidence_timestamp": 1.0,
                "uncertainty_radius_meters": 0.12,
                "contact": "stationary_support_hypothesis",
            }
            for side, x in (("left", -0.13), ("right", 0.13))
        },
    }
    return camera, pose, ground


def sightline_scene():
    camera, pose, ground = scene()
    for i, name, point in [
        (7, "left_ear", (-0.08, 1.65, 0)), (8, "right_ear", (0.08, 1.65, 0)),
        (20, "right_index", (0.96, 1.40, 0)),
    ]:
        pose["metadata"]["relative_landmarks_3d"]["positions"][i] = (
            np.asarray(camera.world_to_camera) @ (np.asarray(point) - [0, 0.92, 0]) / 1.7
        ).tolist()
        pose["landmarks"].append({
            "index": i, "name": name, "position": camera.project(point), "model_score": 0.95,
            "visibility": "unknown", "provenance": "image_estimate",
        })
    return camera, pose, ground


def sightline_pixels():
    pixels = np.indices((240, 320))[1].astype(np.uint8)
    return Artifact("frame", pixels, metadata={"image_geometry": image_geometry(320, 240, {"capture_instance": "sightline", "generation": 1, "sequence": 1})})


def test_head_index_uses_extended_arm_and_keeps_auxiliary_points_out_of_fit():
    camera, pose, ground = sightline_scene()
    args = camera, pose, ground, 0.65, 0.02, "auto"
    side, tip, axis, alignment = aligned_pointing_ray(*args, "head_index", pose_artifact=sightline_pixels())
    forearm_side, wrist, forearm, baseline = aligned_pointing_ray(*args, "forearm")
    assert side == forearm_side == "right"
    np.testing.assert_allclose(tip, [0.96, 1.40, 0], atol=1e-8)
    expected = tip - [0, 1.65, 0]
    np.testing.assert_allclose(axis, expected / np.linalg.norm(expected), atol=1e-8)
    assert not np.allclose(tip, wrist) and not np.allclose(axis, forearm)
    assert alignment["scale"] == baseline["scale"]
    assert alignment["root_camera_meters"] == baseline["root_camera_meters"]
    assert alignment["origin_uncertainty_meters"] >= baseline["origin_uncertainty_meters"]
    target = Composition(id="map", name="Map", elements=[volume()])
    assert select_target(target, tip, axis, 12, alignment["origin_uncertainty_meters"], 20)["selected_entity_id"] == "target"


def test_left_fingertip_uncertainty_agrees_with_independent_support_perturbations():
    camera, pose, ground = sightline_scene()
    # The left arm reaches away from the camera. The fingertip is more sensitive
    # to the support measurements than either wrist for this geometry.
    points = pose["metadata"]["relative_landmarks_3d"]["positions"]
    tip = next(p for p in pose["landmarks"] if p["index"] == 20)
    tip.update(index=19, name="left_index")
    for index, reach in ((13, 1), (15, 2), (19, 2.6)):
        point = (-0.22, 1.394 - 0.10 * reach, -0.28 * reach)
        points[index] = (
            np.asarray(camera.world_to_camera) @ (np.asarray(point) - [0, 0.92, 0]) / 1.7
        ).tolist()
        next(p for p in pose["landmarks"] if p["index"] == index)["position"] = camera.project(point)

    def ray(support, method):
        return aligned_pointing_ray(camera, pose, support, 0.65, 0.02, "auto", method, "left", pose_artifact=sightline_pixels())

    with pytest.raises(ValueError, match="pointing_arm_ambiguous"):
        aligned_pointing_ray(camera, pose, ground, 0.65, 0.02, "auto", "head_index")
    side, origin, _, alignment = ray(ground, "head_index")
    assert side == "left"
    bound = 0.
    for foot in ground["feet"]:
        columns = []
        for axis in range(3):
            perturbed = deepcopy(ground)
            perturbed["feet"][foot]["position"][axis] += 1e-5
            columns.append((ray(perturbed, "head_index")[1] - origin) / 1e-5)
        bound += np.linalg.norm(np.column_stack(columns), ord=2) * ground["feet"][foot]["uncertainty_radius_meters"]
    assert alignment["origin_uncertainty_meters"] == pytest.approx(bound, abs=1e-8)
    assert bound > ray(ground, "forearm")[3]["origin_uncertainty_meters"]


def test_head_index_requires_observable_pixels_at_each_auxiliary_landmark():
    camera, pose, ground = sightline_scene()
    args = camera, pose, ground, 0.65, 0.02, "right", "head_index"
    with pytest.raises(ValueError, match="head_index_pixels_required"):
        aligned_pointing_ray(*args)
    for landmark in (p for p in pose["landmarks"] if p["index"] in (7, 8, 20)):
        frame = sightline_pixels()
        x, y = np.rint(np.asarray(landmark["position"]) * [319, 239]).astype(int)
        frame.data[y - 2:y + 3, x - 2:x + 3] = 42
        with pytest.raises(ValueError, match="head_index_pixels_indistinguishable"):
            aligned_pointing_ray(*args, pose_artifact=frame)


def test_head_index_mask_conflict_only_applies_to_the_selected_evidence():
    camera, pose, ground = sightline_scene()
    args = camera, pose, ground, 0.65, 0.02, "right"
    pose["metadata"]["landmarks_outside_person_mask"] = ["left_index"]
    assert aligned_pointing_ray(*args, "head_index", pose_artifact=sightline_pixels())[0] == "right"
    pose["metadata"]["landmarks_outside_person_mask"] = ["right_index"]
    with pytest.raises(ValueError, match="head_index_outside_person_mask"):
        aligned_pointing_ray(*args, "head_index", pose_artifact=sightline_pixels())
    assert aligned_pointing_ray(*args, "forearm")[0] == "right"


@pytest.mark.parametrize("issue,reason", [
    ("ear_missing", "head_index_landmarks_required"),
    ("tip_occluded", "head_index_landmarks_required"),
    ("tip_weak", "head_index_landmarks_required"),
    ("left_tip", "head_index_landmarks_required"),
    ("reprojection", "head_index_reprojection_inconsistent"),
    ("duplicate", "duplicate_pose_landmark"),
    ("identity", "pose_landmark_identity_mismatch"),
    ("at_wrist", "head_index_geometry_inconsistent"),
    ("wide_ears", "head_index_geometry_inconsistent"),
    ("detached_head", "head_index_geometry_inconsistent"),
])
def test_head_index_abstains_on_bad_auxiliary_evidence_without_affecting_forearm(issue, reason):
    camera, pose, ground = sightline_scene()
    landmarks = pose["landmarks"]
    tip = next(p for p in landmarks if p["index"] == 20)
    if issue == "ear_missing":
        landmarks.remove(next(p for p in landmarks if p["index"] == 7))
    elif issue == "tip_occluded":
        tip["visibility"] = "occluded"
    elif issue == "tip_weak":
        tip["model_score"] = 0.64
    elif issue == "left_tip":
        tip.update(index=19, name="left_index")
    elif issue == "reprojection":
        tip["position"] = [0.05, 0.05]
    elif issue == "duplicate":
        landmarks.append(deepcopy(tip))
    elif issue == "identity":
        tip["name"] = "right_wrist"
    elif issue in ("wide_ears", "detached_head"):
        points = pose["metadata"]["relative_landmarks_3d"]["positions"]
        for ear in (p for p in landmarks if p["index"] in (7, 8)):
            sign = -1 if ear["index"] == 7 else 1
            xyz = (sign * 0.4, 1.65, 0) if issue == "wide_ears" else (sign * 0.08, 2.05, 0)
            points[ear["index"]] = (
                np.asarray(camera.world_to_camera) @ (np.asarray(xyz) - [0, 0.92, 0]) / 1.7
            ).tolist()
            ear["position"] = camera.project(xyz)
    else:
        points = pose["metadata"]["relative_landmarks_3d"]["positions"]
        points[20] = points[16]
        tip["position"] = next(p["position"] for p in landmarks if p["index"] == 16)
    args = camera, pose, ground, 0.65, 0.02, "right"
    with pytest.raises(ValueError, match=reason):
        aligned_pointing_ray(*args, "head_index", pose_artifact=sightline_pixels())
    assert aligned_pointing_ray(*args, "forearm")[0] == "right"


def volume(identifier="target", x=2.0, z=0.0):
    return CompositionElement(
        id=identifier,
        type="com.toposync.models.gltf",
        position={"x": x, "y": 0, "z": z},
        props={"size": {"x": 0.3, "y": 1.8, "z": 0.3}, "scale": 1.0},
    )


@pytest.mark.parametrize("depth", [0.4, 0.0])
def test_static_model_uses_viewport_rotation_and_grounded_pivot(depth):
    model = CompositionElement(
        id="panel", type="com.toposync.models.gltf",
        position={"x": 1.4, "y": 0.8, "z": -0.5},
        rotation={"x": 0.35, "y": -0.62, "z": 0.47},
        props={"size": {"x": 0.2, "y": 1.6, "z": depth}, "scale": 1.25},
    )
    scene = Composition(id="map", name="Map", elements=[model])
    # Three.js localToWorld applied to the local bounds centre and front normal.
    point = np.array([1.0314056090120558, 1.7277460297796707, -0.44147240684698197])
    normal = np.array([-0.5810351605373051, -0.2790771383248095, 0.7645352137631224])
    result = select_target(scene, point + normal * 2, -normal, 5, 0, 20)
    assert result["selected_entity_id"] == "panel"
    assert result["candidates"][0]["central_ray_distance_meters"] == pytest.approx(2 - depth * 1.25 / 2)
    other = select_target(scene, point + normal * 2 + [0, 3, 0], -normal, 5, 0, 20)
    assert other["status"] == "none"


def test_coplanar_ray_does_not_select_edge_of_planar_model():
    model = volume()
    model.props["size"]["z"] = 0
    scene = Composition(id="map", name="Map", elements=[model])
    result = select_target(scene, np.array([0, 1, 0]), np.array([1, 0, 0]), 5, 0, 20)
    assert result["status"] == "none"
    assert result["candidates"][0]["central_ray_distance_meters"] is None


@pytest.mark.parametrize("props", [
    {"size": {"x": 0, "y": 1, "z": 0}},
    {"size": {"x": -1, "y": 1, "z": 0}},
    {"scale": 0}, {"scale": True}, {"scale": 1001}, {"animation_enabled": True},
])
def test_unusable_model_bounds_keep_the_map_incomplete(props):
    model = volume()
    model.props.update(props)
    scene = Composition(id="map", name="Map", elements=[model])
    result = select_target(scene, np.array([0, 1, 0]), np.array([1, 0, 0]), 5, 0, 20)
    assert result["reason"] == "map_geometry_incomplete"
    assert result["selected_entity_id"] is None


def test_auto_arm_distinguishes_a_hanging_arm_from_pointing_down_and_out():
    world = {
        "left_shoulder": np.array([-0.2, 1.45, 0]),
        "left_elbow": np.array([-0.2, 1.17, 0]),
        "left_wrist": np.array([-0.2, 0.91, 0]),
        "left_hip": np.array([-0.16, 0.94, 0]),
    }
    with pytest.raises(ValueError, match="pointing_arm_alongside_body"):
        pointing_ray(world, "auto")
    assert pointing_ray(world, "left")[0] == "left"
    assert pointing_ray(world, "auto", preferred_side="left")[0] == "left"
    with pytest.raises(ValueError, match="pointing_arm_alongside_body"):
        pointing_ray(world, "auto", preferred_side="right")

    world.update(right_shoulder=np.array([0.2, 1.45, 0]), right_elbow=np.array([0.38, 1.25, 0.1]),
                 right_wrist=np.array([0.56, 1.05, 0.2]), right_hip=np.array([0.16, 0.94, 0]))
    assert pointing_ray(world, "auto")[0] == "right"
    assert pointing_ray(world, "auto", preferred_side="left")[0] == "left"


def test_gesture_side_only_resolves_two_geometrically_valid_arms():
    world = {
        f"{side}_{joint}": np.array([sign * x, 1.4, 0.0])
        for side, sign in (("left", -1), ("right", 1))
        for joint, x in (("shoulder", .22), ("elbow", .50), ("wrist", .80))
    }
    with pytest.raises(ValueError, match="pointing_arm_ambiguous"):
        pointing_ray(world, "auto")
    assert pointing_ray(world, "auto", preferred_side="right")[0] == "right"
    assert pointing_ray(world, "left", preferred_side="right")[0] == "left"
    del world["right_elbow"]
    assert pointing_ray(world, "auto", preferred_side="right")[0] == "left"
    del world["left_elbow"]
    with pytest.raises(ValueError, match="extended_arm_required"):
        pointing_ray(world, "auto", preferred_side="right")


def pointing_gesture(timestamp, frame, event):
    return {
        "schema_version": 1, "status": "active", "coordinate_basis": "body_relative_2d",
        "actor_subject_id": "person", "camera_id": "camera", "source_stream_id": "camera",
        "frame_ts": timestamp, "frame_packet_id": frame,
        "side_evidence": {"right": {"status": "available"}},
        "active": [{"name": "pointing_candidate", "side": "right", "event_id": event,
                    "evidence": "heuristic_2d", "evidence_current": True}],
    }


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (lambda gesture: None, "right"),
        (lambda gesture: gesture.update(actor_subject_id="other"), None),
        (lambda gesture: gesture.update(camera_id="other"), None),
        (lambda gesture: gesture.update(source_stream_id="other"), None),
        (lambda gesture: gesture.update(frame_ts=.9), None),
        (lambda gesture: gesture.update(frame_ts=float("nan")), None),
        (lambda gesture: gesture.update(schema_version=True), None),
        (lambda gesture: gesture.update(status="unknown"), None),
        (lambda gesture: gesture["active"][0].update(evidence_current=False), None),
        (lambda gesture: gesture["side_evidence"]["right"].update(status="unknown"), None),
        (lambda gesture: gesture["active"].append({**gesture["active"][0], "side": "left"}), None),
    ],
)
def test_gesture_arm_requires_current_evidence_for_the_same_subject_and_source(change, expected):
    packet = Packet.create(stream_id="camera")
    gesture = pointing_gesture(1.0, packet.packet_id, "point")
    change(gesture)
    vision = {"pose_frame_packet_id": packet.packet_id, "gestures": gesture}
    active = _current_pointing_gesture(vision, packet, actor="person", camera="camera",
                                       stream="camera", timestamp=1.0)
    assert (active and active["side"]) == expected


async def pointing_fixture(tmp_path, config, *, both_arms_extended=False):
    store = ConfigStore(
        paths=UserDataPaths(tmp_path, tmp_path / "config.json", tmp_path / "files")
    )
    placed_camera = CompositionElement(
        id="camera-placement",
        type="camera",
        props={"camera_id": "camera", "calibrated_views": mapping_config()["calibrated_views"]},
    )
    await store.set_active_composition(
        Composition(id="map", name="Map", elements=[volume(), placed_camera])
    )
    runtime = PointingTargetRuntime(config, PipelineRuntimeDependencies(config_store=store))
    _, pose, ground = scene(both_arms_extended=both_arms_extended)
    camera = solve_metric_camera(
        _parse_mapping_control_point_sets_from_props(placed_camera.props)[0].ground_projection
    )
    evidence = {
        "capture_instance": "fixture",
        "generation": 1,
        "sequence": 1,
        "published_at": time.time(),
        "physical_timestamp_verified": False,
    }
    sample = Packet.create(
        stream_id="camera",
        payload={
            "camera_id": "camera",
            "source": {"source_id": "recording", "view_id": "fixed"},
            "capture_evidence": evidence,
            "subject": {"id": "person"},
            "media": {"ts": 1.0},
            "vision": {"pose_media_ts": 1.0, "poses": [pose]},
        },
        artifacts={
            "frame": Artifact(
                "frame",
                np.zeros((20, 30, 3), dtype=np.uint8),
                metadata={"image_geometry": image_geometry(30, 20, evidence)},
            )
        },
    )
    ground.update(
        status="estimated",
        actor_subject_id="person",
        frame_packet_id=sample.packet_id,
        calibration_digest=camera.calibration_digest,
        units="meters",
        world_axes="x_y_up_z",
    )
    sample.payload["vision"]["pose_frame_packet_id"] = sample.packet_id
    sample.payload["spatial"] = {
        "person_ground": ground,
        "camera": {
            "status": "ready",
            "frame_packet_id": sample.packet_id,
            "camera_id": "camera",
            "source_stream_id": "camera",
            "composition_id": "map",
            "calibrated_view_id": "fixed",
            "physical_view_id": "fixed",
            "geometry": camera.to_dict(),
        },
    }
    return runtime, sample


@pytest.mark.parametrize("frame", ["foreign", None])
@pytest.mark.parametrize("arm", ["auto", "right"])
def test_single_arm_cannot_target_with_unverified_pose_frame(tmp_path, arm, frame):
    async def scenario():
        runtime, sample = await pointing_fixture(tmp_path, {"arm": arm})
        sample.payload["vision"]["pose_frame_packet_id"] = frame
        result, = await runtime.process_packet(sample, None)
        pointing = result.payload["spatial"]["pointing"]
        assert pointing["selected_entity_id"] is None
        assert pointing["reason"] == "current_pose_frame_required"
        await runtime.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize(("pose_frame", "gesture_frame", "expected_target"), [
    ("current", "current", "target"),
    ("parent", "parent", "target"),
    ("foreign", "foreign", None),
    ("current", "foreign", None),
    (None, None, None),
])
def test_auto_arm_only_resolves_ambiguity_with_gesture_from_pose_frame(
    tmp_path, pose_frame, gesture_frame, expected_target
):
    async def scenario():
        runtime, sample = await pointing_fixture(tmp_path, {"arm": "auto"}, both_arms_extended=True)
        sample = replace(sample, parent_packet_id="parent")
        vision = sample.payload["vision"]
        vision["pose_frame_packet_id"] = sample.packet_id if pose_frame == "current" else pose_frame
        frame = sample.packet_id if gesture_frame == "current" else gesture_frame
        vision["gestures"] = pointing_gesture(1.0, frame, "point")
        result = (await runtime.process_packet(sample, None))[0].payload["spatial"]["pointing"]
        assert result["selected_entity_id"] == expected_target
        if pose_frame in ("foreign", None):
            assert result["reason"] == "current_pose_frame_required"
        elif expected_target is None:
            assert result["reason"] == "pointing_arm_ambiguous"
        await runtime.shutdown()

    asyncio.run(scenario())


def gesture_sample(template, sequence, timestamp, event):
    frame = f"frame-{sequence}"
    sample = replace(deepcopy(template), packet_id=frame)
    evidence = sample.payload["capture_evidence"]
    evidence.update(sequence=sequence, published_at=time.time())
    sample.artifacts["frame"].metadata["image_geometry"] = image_geometry(30, 20, evidence)
    sample.payload["media"]["ts"] = timestamp
    ground = sample.payload["spatial"]["person_ground"]
    ground.update(timestamp=timestamp, frame_packet_id=frame)
    for foot in ground["feet"].values():
        foot["image_evidence_timestamp"] = timestamp
    sample.payload["spatial"]["camera"]["frame_packet_id"] = frame
    vision = sample.payload["vision"]
    vision.update(pose_media_ts=timestamp, pose_frame_packet_id=frame)
    if event:
        vision["gestures"] = pointing_gesture(timestamp, "other" if event == "foreign-frame" else frame, event)
    return sample


def test_gesture_target_requires_continuous_same_episode_and_frame_lineage(tmp_path):
    async def scenario():
        runtime, template = await pointing_fixture(tmp_path, {"arm": "gesture"})
        for sequence, (timestamp, event, expected) in enumerate([
            (1.0, None, "pointing_gesture_required"),
            (1.1, "foreign-frame", "pointing_gesture_required"),
            (1.2, "a", "target_dwell_pending"),
            (1.4, "a", "target_dwell_pending"),
            (1.5, "a", "intent_and_accuracy_not_confirmed"),
            (1.6, "b", "target_dwell_pending"),
            (2.0, "b", "target_dwell_pending"),
            (2.1, None, "pointing_gesture_required"),
            (2.2, "b", "target_dwell_pending"),
        ], start=1):
            sample = gesture_sample(template, sequence, timestamp, event)
            decision = (await runtime.process_packet(sample, None))[0].payload["spatial"]["pointing"]
            assert decision["reason"] == expected
            assert decision["selected_entity_id"] == ("target" if timestamp == 1.5 else None)
        await runtime.shutdown()
        assert not runtime.timestamps

    asyncio.run(scenario())


@pytest.mark.parametrize("field", ["view_id", "source_id"])
def test_returning_to_view_restarts_pointing_dwell(tmp_path, field):
    async def scenario():
        runtime, template = await pointing_fixture(tmp_path, {"arm": "gesture"})
        decisions = []
        for sequence, ts in enumerate([1.0, 1.15, 1.30, 1.45, 1.60], start=1):
            sample = gesture_sample(template, sequence, ts, "one")
            if sequence == 2:
                sample.payload["source"][field] = "different"
            result, = await runtime.process_packet(sample, None)
            decisions.append(result.payload["spatial"]["pointing"]["selected_entity_id"])
        assert decisions == [None, None, None, None, "target"]
        await runtime.process_packet(replace(sample, lifecycle=Lifecycle.CLOSE), None)
        assert not runtime.timestamps
        await runtime.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("clock_step", [0, 0.4])
def test_new_capture_on_different_view_supersedes_old_pointing_state(tmp_path, clock_step, monkeypatch):
    monkeypatch.setattr(time, "time", lambda: 1000.0)

    async def scenario():
        runtime, old = await pointing_fixture(tmp_path, {})
        await runtime.process_packet(old, None)
        new = gesture_sample(old, 2, 1.15, "one")
        new.payload["source"]["view_id"] = "different"
        new.payload["capture_evidence"]["generation"] = 2
        new.payload["capture_evidence"]["published_at"] -= clock_step
        new.artifacts["frame"].metadata["image_geometry"] = image_geometry(
            30, 20, new.payload["capture_evidence"]
        )
        changed, = await runtime.process_packet(new, None)
        assert changed.payload["spatial"]["pointing"]["reason"] == "metric_camera_source_scope_mismatch"
        assert await runtime.process_packet(replace(old, lifecycle=Lifecycle.CLOSE), None) == []
        stale, = await runtime.process_packet(old, None)
        assert stale.payload["spatial"]["pointing"]["reason"] == "superseded_capture_epoch"
        terminal, = await runtime.process_packet(replace(new, lifecycle=Lifecycle.CLOSE), None)
        assert terminal.payload["spatial"]["pointing"]["reason"] == "subject_closed"
        assert not runtime.timestamps
        await runtime.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("source_wide", [False, True])
@pytest.mark.parametrize("late", [False, True])
def test_close_without_view_releases_only_matching_capture(tmp_path, source_wide, late):
    async def scenario():
        runtime, sample = await pointing_fixture(tmp_path, {})
        await runtime.process_packet(sample, None)
        closing = replace(deepcopy(sample), lifecycle=Lifecycle.CLOSE, artifacts={})
        closing.payload.pop("source")
        if source_wide:
            closing.payload.pop("subject")
        if late:
            closing.payload["capture_evidence"]["generation"] = 0
        else:
            closing.payload.pop("capture_evidence")
        outputs = await runtime.process_packet(closing, None)
        if late:
            assert outputs == []
            assert len(runtime.timestamps) == 1
            assert not runtime.closed_subjects
        else:
            assert outputs[0].payload["spatial"]["pointing"]["reason"] == "subject_closed"
            assert not runtime.timestamps
        await runtime.shutdown()

    asyncio.run(scenario())


def test_closed_pointing_subject_cannot_reopen_but_new_identity_can(tmp_path):
    async def scenario():
        runtime, sample = await pointing_fixture(tmp_path, {})
        assert (await runtime.process_packet(sample, None))[0].payload["spatial"]["pointing"][
            "selected_entity_id"
        ] == "target"
        await runtime.process_packet(replace(sample, lifecycle=Lifecycle.CLOSE), None)
        for lifecycle, generation in (
            (Lifecycle.UPDATE, 1),
            (Lifecycle.OPEN, 1),
            (Lifecycle.UPDATE, 2),
        ):
            incoming = replace(deepcopy(sample), lifecycle=lifecycle)
            incoming.payload["capture_evidence"]["generation"] = generation
            incoming.artifacts["frame"].metadata["image_geometry"]["capture_evidence"] = dict(
                incoming.payload["capture_evidence"]
            )
            result = (await runtime.process_packet(incoming, None))[0].payload["spatial"][
                "pointing"
            ]
            assert result["reason"] == "subject_closed"
            assert result["selected_entity_id"] is None
            assert not runtime.timestamps
        newer = replace(deepcopy(sample), lifecycle=Lifecycle.OPEN)
        newer.payload["subject"]["id"] = "new-person"
        newer.payload["vision"]["poses"][0]["actor_subject_id"] = "new-person"
        newer.payload["spatial"]["person_ground"]["actor_subject_id"] = "new-person"
        newer.payload["capture_evidence"]["generation"] = 2
        newer.artifacts["frame"].metadata["image_geometry"]["capture_evidence"] = dict(
            newer.payload["capture_evidence"]
        )
        assert (await runtime.process_packet(newer, None))[0].payload["spatial"]["pointing"][
            "selected_entity_id"
        ] == "target"
        await runtime.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "runtime_type", [PointingTargetRuntime, pytest.param(None, id="person_ground")]
)
def test_closed_subject_ledger_saturates_without_forgetting_identity(runtime_type):
    from toposync_ext_cameras.pipelines.person_ground import PersonGroundRuntime

    runtime_type = runtime_type or PersonGroundRuntime

    async def scenario():
        runtime = runtime_type({}, PipelineRuntimeDependencies())
        for index in range(4097):
            await runtime.process_packet(
                Packet.create(
                    stream_id="camera",
                    lifecycle=Lifecycle.CLOSE,
                    payload={"camera_id": "camera", "subject": {"id": f"person-{index}"}},
                ),
                None,
            )
        assert len(runtime.closed_subjects) == 4096
        assert ("camera", "camera", "person-0") in runtime.closed_subjects
        incoming = Packet.create(
            stream_id="camera", payload={"camera_id": "camera", "subject": {"id": "new-person"}}
        )
        result = (await runtime.process_packet(incoming, None))[0].payload["spatial"]
        result = result["pointing" if runtime_type is PointingTargetRuntime else "person_ground"]
        assert result["reason"] == "closed_subject_capacity_reached"
        await runtime.shutdown()
        assert not runtime.closed_subjects
        assert not runtime.closed_subjects.capacity_reached

    asyncio.run(scenario())


def test_metric_scale_is_fitted_and_direction_is_camera_to_world():
    camera, pose, ground = scene()
    world, alignment = align_pose(camera, pose, ground, 0.65, 0.02)
    assert alignment["scale"] == pytest.approx(1.7, abs=1e-6)
    assert alignment["maximum_reprojection_error"] < 1e-7
    side, origin, direction = pointing_ray(world, "auto")
    assert side == "right"
    assert origin == pytest.approx([0.8, 1.394, 0], abs=1e-6)
    assert direction == pytest.approx([1, 0, 0], abs=1e-6)
    result = select_target(
        Composition(id="map", name="Map", elements=[volume()]), origin, direction, 12, 0.12, 20
    )
    assert result["selected_entity_id"] == "target"
    json.dumps({**result, "alignment": alignment}, allow_nan=False)


@pytest.mark.parametrize(
    "change,reason",
    [
        ("no_support", "current_stationary_metric_support_required"),
        ("old_support", "current_stationary_metric_support_required"),
        ("temporal_support", "current_stationary_metric_support_required"),
        ("candidate_support", "current_stationary_metric_support_required"),
        ("wrong_axes", "supported_image_3d_pose_required"),
        ("wrong_body", "metric_pose_body_inconsistent"),
        ("wrong_3d", "metric_pose_reprojection_inconsistent"),
    ],
)
def test_alignment_abstains_without_consistent_evidence(change, reason):
    camera, pose, ground = scene()
    if change == "no_support":
        ground["feet"] = {}
    if change == "old_support":
        for foot in ground["feet"].values():
            foot["image_evidence_timestamp"] = 0.0
    if change == "temporal_support":
        for foot in ground["feet"].values():
            foot["provenance"] = "temporal_prediction"
    if change == "candidate_support":
        for foot in ground["feet"].values():
            foot["contact"] = "candidate"
    if change == "wrong_axes":
        pose["metadata"]["relative_landmarks_3d"]["axes"] = "world"
    if change == "wrong_body":
        ground["body"]["hypotheses"][0]["position"] = [10, 0, 10]
    if change == "wrong_3d":
        pose["metadata"]["relative_landmarks_3d"]["positions"][16][2] += 3
    with pytest.raises(ValueError, match=reason):
        align_pose(camera, pose, ground, 0.65, 0.02)


def test_cone_ambiguity_none_occlusion_and_ground_area():
    origin, direction = np.array([0.8, 1.394, 0]), np.array([1.0, 0, 0])
    composition = Composition(id="map", name="Map", elements=[volume(), volume("far", 3)])
    result = select_target(composition, origin, direction, 12, 0.12, 20)
    assert result["status"] == "ambiguous"
    assert result["selected_entity_id"] is None
    assert result["candidates"][1]["occlusion"] == "blocked_on_central_ray"
    assert select_target(composition, origin, -direction, 12, 0.12, 20)["status"] == "none"
    area = CompositionElement(
        id="floor",
        type="com.toposync.structural.area",
        props={
            "vertices": [{"x": -1, "z": -1}, {"x": 1, "z": -1}, {"x": 1, "z": 1}, {"x": -1, "z": 1}]
        },
    )
    result = select_target(
        Composition(id="map", name="Map", elements=[area]),
        np.array([0.0, 1, 0]),
        np.array([0.0, -1, 0]),
        12,
        0.1,
        20,
    )
    assert result["selected_entity_id"] == "floor"


def test_single_possible_target_without_central_hit_is_distinct_from_empty_cone():
    composition = Composition(id="map", name="Map", elements=[volume(z=0.3)])
    origin, direction = np.array([0., 1., 0.]), np.array([1., 0., 0.])
    possible = select_target(composition, origin, direction, 12, 0.1, 20)
    empty = select_target(composition, origin, -direction, 12, 0.1, 20)
    assert possible["selected_entity_id"] is empty["selected_entity_id"] is None
    assert possible["status"] == empty["status"] == "none"
    assert possible["reason"] == "candidate_without_central_hit"
    assert [(c["entity_id"], c["central_ray_distance_meters"]) for c in possible["candidates"]] == [
        ("target", None)
    ]
    assert empty["reason"] == "no_supported_target"
    assert empty["candidates"] == []


def test_wall_requires_physical_height_and_openings_are_not_ignored():
    wall = CompositionElement(
        id="wall",
        type="com.toposync.structural.wall",
        props={"a": {"x": 1.5, "z": -1}, "b": {"x": 1.5, "z": 1}, "width": 0.15},
    )
    composition = Composition(id="map", name="Map", elements=[wall])
    args = (composition, np.array([0.8, 1.394, 0]), np.array([1.0, 0, 0]), 12, 0.1, 20)
    assert select_target(*args)["reason"] == "map_geometry_incomplete"
    wall.props["physical_height_meters"] = 2.4
    assert select_target(*args)["selected_entity_id"] == "wall"
    wall.props["openings"] = [{"kind": "door"}]
    assert select_target(*args)["selected_entity_id"] is None


@pytest.mark.parametrize("foreign_pose_field", ["camera_id", "source_stream_id"])
def test_runtime_preserves_subject_world_and_invalidates_time_map_and_close(
    tmp_path, foreign_pose_field
):
    async def run():
        store = ConfigStore(
            paths=UserDataPaths(tmp_path, tmp_path / "config.json", tmp_path / "files")
        )
        placed_camera = CompositionElement(
            id="camera-placement",
            type="camera",
            props={"camera_id": "camera", "calibrated_views": mapping_config()["calibrated_views"]},
        )
        composition = Composition(id="map", name="Map", elements=[volume(), placed_camera])
        await store.set_active_composition(composition)
        runtime = PointingTargetRuntime({}, PipelineRuntimeDependencies(config_store=store))
        camera, pose, ground = scene()
        projection = _parse_mapping_control_point_sets_from_props(placed_camera.props)[
            0
        ].ground_projection
        camera = solve_metric_camera(projection)
        evidence = {
            "capture_instance": "fixture",
            "generation": 1,
            "sequence": 1,
            "published_at": time.time(),
            "physical_timestamp_verified": False,
        }
        packet = Packet.create(
            stream_id="camera",
            payload={
                "camera_id": "camera",
                "source": {"source_id": "recording", "view_id": "fixed"},
                "capture_evidence": evidence,
                "subject": {"id": "person"},
                "world": {"x": 99},
                "media": {"ts": 1.0},
                "vision": {"pose_media_ts": 1.0, "poses": [pose]},
            },
            artifacts={
                "frame": Artifact(
                    name="frame",
                    data=np.zeros((20, 30, 3), dtype=np.uint8),
                    metadata={"image_geometry": image_geometry(30, 20, evidence)},
                )
            },
        )
        ground.update(
            status="estimated",
            actor_subject_id="person",
            frame_packet_id=packet.packet_id,
            calibration_digest=camera.calibration_digest,
            units="meters",
            world_axes="x_y_up_z",
        )
        packet.payload["vision"]["pose_frame_packet_id"] = packet.packet_id
        packet.payload["spatial"] = {
            "person_ground": ground,
            "camera": {
                "status": "ready",
                "frame_packet_id": packet.packet_id,
                "camera_id": "camera",
                "source_stream_id": "camera",
                "composition_id": "map",
                "calibrated_view_id": "fixed",
                "physical_view_id": "fixed",
                "geometry": camera.to_dict(),
            },
        }
        result = (await runtime.process_packet(packet, None))[0]
        pointing = result.payload["spatial"]["pointing"]
        assert pointing["selected_entity_id"] == "target", pointing
        assert pointing["actions_authorized"] is False
        assert result.payload["world"] == packet.payload["world"]
        assert result.payload["subject"] == packet.payload["subject"]
        assert (await runtime.process_packet(packet, None))[0].payload["spatial"]["pointing"][
            "reason"
        ] == "non_increasing_timestamp"
        await runtime.shutdown()
        await store.set_active_composition(
            composition.model_copy(update={"elements": [volume("new"), placed_camera]})
        )
        changed = (await runtime.process_packet(packet, None))[0].payload["spatial"]["pointing"]
        assert changed["map_revision"] != pointing["map_revision"]
        assert changed["selected_entity_id"] == "new"
        await runtime.shutdown()
        stale = deepcopy(packet)
        stale.payload["vision"]["pose_media_ts"] = 0.0
        assert (await runtime.process_packet(stale, None))[0].payload["spatial"]["pointing"][
            "reason"
        ] == "current_pose_timestamp_required"
        closed = replace(packet, lifecycle=Lifecycle.CLOSE)
        closed = (await runtime.process_packet(closed, None))[0].payload["spatial"]["pointing"]
        assert closed["reason"] == "subject_closed" and closed["selected_entity_id"] is None
        assert not runtime.timestamps
        # Subsequent assertions exercise independent provenance failures, not
        # permission to reuse an event identity after terminal CLOSE.
        await runtime.shutdown()

        foreign_pose = deepcopy(packet)
        foreign_pose.payload["vision"]["poses"][0][foreign_pose_field] = "foreign-source"
        rejected = (await runtime.process_packet(foreign_pose, None))[0].payload["spatial"][
            "pointing"
        ]
        assert rejected["status"] == "unavailable", rejected
        assert rejected["reason"] == "one_current_subject_pose_required"
        assert rejected["selected_entity_id"] is None
        await runtime.shutdown()
        matching_pose = deepcopy(packet)
        matching_pose.payload["source_stream_id"] = "original-source"
        matching_pose.payload["vision"]["poses"][0].update(
            camera_id="camera", source_stream_id="original-source"
        )
        matching_pose.payload["vision"]["poses"].append(foreign_pose.payload["vision"]["poses"][0])
        accepted = (await runtime.process_packet(matching_pose, None))[0].payload["spatial"][
            "pointing"
        ]
        assert accepted["selected_entity_id"] == "new"
        await runtime.shutdown()

        for field, replacement, reason in (
            ("camera_id", "other-camera", "current_metric_camera_required"),
            ("subject", {"id": "other-person"}, "current_person_ground_required"),
            (
                "source",
                {"source_id": "other-recording", "view_id": "fixed"},
                "metric_camera_source_scope_mismatch",
            ),
            (
                "source",
                {"source_id": "recording", "view_id": "other-view"},
                "metric_camera_source_scope_mismatch",
            ),
        ):
            foreign = deepcopy(packet)
            foreign.payload[field] = replacement
            rejected = (await runtime.process_packet(foreign, None))[0].payload["spatial"][
                "pointing"
            ]
            assert rejected["reason"] == reason
            assert rejected["selected_entity_id"] is None
        # Each actor/camera/source/view has its own time ordering, even on one stream.
        assert len(runtime.timestamps) == 4
        valid = (await runtime.process_packet(packet, None))[0].payload["spatial"]["pointing"]
        assert valid["selected_entity_id"] == "new"
        assert len(runtime.timestamps) == 5
        source_closed = deepcopy(packet)
        source_closed.payload["source"] = {"source_id": "other-recording", "view_id": "fixed"}
        source_closed.payload["subject"] = {}
        await runtime.process_packet(replace(source_closed, lifecycle=Lifecycle.CLOSE), None)
        assert len(runtime.timestamps) == 4
        # A close limited to the other source must not terminate this actor here.
        continued = gesture_sample(packet, 2, 1.1, None)
        output, = await runtime.process_packet(continued, None)
        assert output.payload["spatial"]["pointing"]["selected_entity_id"] == "new"
        await runtime.shutdown()
        edited_camera = placed_camera.model_copy(deep=True)
        edited_camera.props["calibrated_views"][0]["projection_model"]["lens"]["fx"] += 0.01
        await store.set_active_composition(
            composition.model_copy(update={"elements": [volume(), edited_camera]})
        )
        rejected = (await runtime.process_packet(packet, None))[0].payload["spatial"]["pointing"]
        assert rejected["reason"] == "metric_calibration_changed"
        assert rejected["selected_entity_id"] is None
        duplicate = deepcopy(packet)
        duplicate.payload["media"]["ts"] = 2.0
        assert (await runtime.process_packet(duplicate, None))[0].payload["spatial"]["pointing"][
            "reason"
        ] == "non_increasing_timestamp"

    asyncio.run(run())


@pytest.mark.parametrize(
    "matrix",
    [
        [[-1, 0, 30], [0, 1, 0], [0, 0, 1]],
        [[0, 1, 0], [-1, 0, 20], [0, 0, 1]],
        [[1, 0, 0], [0, 2, 0], [0, 0, 1]],
        [[1, 0, 0], [0, 1, 0], [0.01, 0, 1]],
    ],
)
def test_rotated_reflected_stretched_and_projective_pose_axes_abstain(matrix):
    _, pose, _ = scene()
    packet = Packet.create(
        stream_id="camera",
        artifacts={
            "frame": Artifact(
                name="frame",
                data=np.zeros((20, 30, 3), dtype=np.uint8),
                metadata={"image_geometry": {**image_geometry(30, 20, {}), "to_source": matrix}},
            )
        },
    )
    with pytest.raises(ValueError, match="pose_3d_source_orientation_not_supported"):
        _check_image_axes(packet, pose)


def test_upright_uniform_crop_keeps_camera_axes_but_unknown_geometry_does_not():
    _, pose, _ = scene()
    packet = Packet.create(
        stream_id="camera",
        artifacts={
            "frame": Artifact(
                name="frame",
                data=np.zeros((20, 30, 3), dtype=np.uint8),
                metadata={
                    "image_geometry": {
                        **image_geometry(30, 20, {}),
                        "to_source": [[2, 0, 60], [0, 2, 40], [0, 0, 1]],
                    }
                },
            )
        },
    )
    _check_image_axes(packet, pose)
    packet.artifacts.clear()
    with pytest.raises(ValueError, match="pose_3d_source_geometry_required"):
        _check_image_axes(packet, pose)


def test_elevated_single_foot_cannot_be_forced_to_floor_as_consistent_support():
    camera, pose, ground = scene()
    relative = pose["metadata"]["relative_landmarks_3d"]["positions"]
    forced = []
    for landmark in pose["landmarks"]:
        if landmark["index"] not in (29, 31):
            continue
        point = np.asarray(relative[landmark["index"]])
        point += np.asarray(camera.world_to_camera) @ np.array([0, 0.35, 0]) / 1.7
        relative[landmark["index"]] = point.tolist()
        physical = np.asarray(camera.world_to_camera).T @ (point * 1.7) + [0, 0.92, 0]
        landmark["position"] = camera.project(tuple(physical))
        forced.append(camera.point_at_height(landmark["position"], 0))
    ground["feet"]["left"]["position"] = np.mean(forced, axis=0).tolist()
    with pytest.raises(ValueError, match="metric_pose_support_inconsistent"):
        align_pose(camera, pose, ground, 0.65, 0.02)


def test_model_scale_is_not_an_independent_physical_measurement():
    camera, pose, ground = scene()
    _, first = align_pose(camera, pose, ground, 0.65, 0.02)
    relative = pose["metadata"]["relative_landmarks_3d"]["positions"]
    relative[:] = [(np.array(point) * 2).tolist() if point else None for point in relative]
    _, second = align_pose(camera, pose, ground, 0.65, 0.02)
    assert second["scale"] == pytest.approx(first["scale"] / 2)
    assert not first["metric_accuracy_qualified"] and not second["metric_accuracy_qualified"]


def test_temporal_landmarks_and_changed_capture_evidence_are_rejected():
    camera, pose, ground = scene()
    for landmark in pose["landmarks"]:
        landmark["provenance"] = "temporal_prediction"
    with pytest.raises(ValueError, match="torso_image_evidence_required"):
        align_pose(camera, pose, ground, 0.65, 0.02)
    packet = Packet.create(
        stream_id="camera",
        payload={"capture_evidence": {"capture_id": "new"}},
        artifacts={
            "frame": Artifact(
                name="frame",
                data=np.zeros((20, 30, 3), dtype=np.uint8),
                metadata={"image_geometry": image_geometry(30, 20, {"capture_id": "old"})},
            )
        },
    )
    with pytest.raises(ValueError, match="pose_3d_capture_evidence_mismatch"):
        _check_image_axes(packet, pose)


@pytest.mark.parametrize(
    "change,reason",
    [
        ("missing", "capture_evidence_missing"),
        ("stale", "frame_too_old"),
        ("future", "capture_clock_skew"),
    ],
)
def test_rewrapped_packet_never_renews_source_freshness(change, reason):
    evidence = {
        "capture_instance": "fixture",
        "generation": 1,
        "sequence": 1,
        "published_at": time.time() + (10 if change == "future" else -10),
        "physical_timestamp_verified": False,
    }
    packet = Packet.create(
        stream_id="camera",
        payload={
            "camera_id": "camera",
            "subject": {"id": "person"},
            "media": {"ts": 123},
            **({} if change == "missing" else {"capture_evidence": evidence}),
        },
    )
    runtime = PointingTargetRuntime({}, PipelineRuntimeDependencies())
    output = asyncio.run(runtime.process_packet(packet, None))[0].payload["spatial"]["pointing"]
    assert output["reason"] == reason
    assert output["selected_entity_id"] is None and not output["actions_authorized"]


@pytest.mark.parametrize("kind", ["box", "wall", "area"])
@pytest.mark.parametrize("nearest_x,expected", [(20.5, "target"), (20.05, None)])
def test_range_of_extended_competitor_includes_wrist_uncertainty(kind, nearest_x, expected):
    if kind == "box":
        competitor = volume("other", x=nearest_x + 0.15)
        competitor.props["size"]["z"] = 14
    elif kind == "wall":
        competitor = CompositionElement(id="other", type="com.toposync.structural.wall", props={
            "a": {"x": nearest_x + 0.1, "z": -7}, "b": {"x": nearest_x + 0.1, "z": 7},
            "width": 0.2, "physical_height_meters": 2,
        })
    else:
        competitor = CompositionElement(id="other", type="com.toposync.structural.area", props={
            "vertices": [{"x": x, "z": z} for x, z in
                         [(nearest_x, -7), (nearest_x, 7), (nearest_x + 1, 7), (nearest_x + 1, -7)]],
        })
    scene = Composition(id="map", name="Map", elements=[volume(), competitor])
    result = select_target(scene, np.array([0., 1., 0.]), np.array([1., 0., 0.]), 12, .12, 20)
    assert result["selected_entity_id"] == expected
    assert result["status"] == ("candidate" if expected else "ambiguous")


def test_central_target_beyond_distance_limit_is_never_selected():
    result = select_target(
        Composition(id="map", name="Map", elements=[volume(x=21.1)]),
        np.array([0.8, 1.394, 0]),
        np.array([1.0, 0, 0]),
        12,
        0.12,
        20,
    )
    assert result["selected_entity_id"] is None


@pytest.mark.parametrize("metadata", [None, "invalid", {"relative_landmarks_3d": []}])
def test_malformed_3d_metadata_fails_closed(metadata):
    camera, pose, ground = scene()
    pose["metadata"] = metadata
    with pytest.raises(ValueError, match="supported_image_3d_pose_required"):
        align_pose(camera, pose, ground, 0.65, 0.02)


def test_explicit_metric_calibration_is_independent_of_panorama_and_old_views():
    from toposync_ext_cameras.pipelines.postprocess import _parse_metric_calibrations_from_props
    original = mapping_config()["calibrated_views"]
    props = {"metric_calibrations": deepcopy(original), "panorama_mapping": {"job_id": "visual"},
             "calibrated_views": []}
    parsed = _parse_metric_calibrations_from_props(props)
    assert len(parsed) == 1
    assert solve_metric_camera(parsed[0].ground_projection).calibration_digest == solve_metric_camera(
        _parse_metric_calibrations_from_props({"calibrated_views": original})[0].ground_projection
    ).calibration_digest
    assert _parse_metric_calibrations_from_props({"metric_calibrations": [], "calibrated_views": original}) == []
    assert _parse_metric_calibrations_from_props({"panorama_mapping": {"job_id": "visual"}}) == []


@pytest.mark.parametrize("kind", ["wall", "area"])
def test_long_geometry_entirely_outside_pointing_cone_does_not_hide_target(kind):
    if kind == "wall":
        side = CompositionElement(
            id="side", type="com.toposync.structural.wall",
            props={"a": {"x": 1, "z": 3}, "b": {"x": 9, "z": 3},
                   "width": 0.1, "physical_height_meters": 2},
        )
    else:
        side = CompositionElement(
            id="side", type="com.toposync.structural.area",
            props={"vertices": [{"x": x, "z": z} for x, z in ((1, 3), (9, 3), (9, 4), (1, 4))]},
        )
    composition = Composition(id="map", name="Map", elements=[volume(), side])
    result = select_target(composition, np.array([0., 1., 0.]), np.array([1., 0., 0.]), 12, .12, 20)
    assert result["selected_entity_id"] == "target"
    assert [row["entity_id"] for row in result["candidates"]] == ["target"]


def test_uncertain_origin_can_reach_end_of_a_wall_centered_behind_the_wrist():
    wall = CompositionElement(
        id="wall", type="com.toposync.structural.wall",
        props={"a": {"x": -9, "z": .35}, "b": {"x": 1, "z": .35},
               "width": .1, "physical_height_meters": 2},
    )
    composition = Composition(id="map", name="Map", elements=[volume(), wall])
    args = (composition, np.array([0., 1., 0.]), np.array([1., 0., 0.]), 12)
    assert select_target(*args, .02, 20)["selected_entity_id"] == "target"
    result = select_target(*args, .12, 20)
    assert result["status"] == "ambiguous"
    assert result["selected_entity_id"] is None


def test_competing_foot_mask_excludes_only_that_landmark_from_metric_alignment():
    camera, pose, ground = scene()
    toe = next(p for p in pose["landmarks"] if p["name"] == "left_foot_index")
    toe["position"] = [0.8, 0.25]
    pose["metadata"]["foot_mask_conflicts"] = ["left_foot_index"]
    expected = {**pose, "landmarks": [p for p in pose["landmarks"] if p is not toe]}
    reference, alignment = align_pose(camera, expected, ground, 0.65, 0.02)

    world, actual = align_pose(camera, pose, ground, 0.65, 0.02)
    assert actual == alignment
    assert actual["support_count"] == 1
    assert world.keys() == reference.keys()
    for name, position in reference.items():
        np.testing.assert_allclose(world[name], position)
    assert toe["position"] == [0.8, 0.25]

    del ground["feet"]["right"]
    with pytest.raises(ValueError, match="current_stationary_metric_support_required"):
        align_pose(camera, pose, ground, 0.65, 0.02)


@pytest.mark.parametrize("source_wide", [False, True])
def test_old_close_does_not_remove_new_pointing_capture(tmp_path, source_wide):
    async def scenario():
        runtime, first = await pointing_fixture(tmp_path, {})
        for sequence in range(3):
            incoming = deepcopy(first)
            evidence = incoming.payload["capture_evidence"]
            evidence.update(generation=1 if sequence == 0 else 2, sequence=sequence + 1,
                            published_at=time.time())
            incoming.artifacts["frame"].metadata["image_geometry"]["capture_evidence"] = evidence.copy()
            ts = incoming.payload["media"]["ts"] + sequence * .1
            incoming.payload["media"]["ts"] = incoming.payload["vision"]["pose_media_ts"] = ts
            ground = incoming.payload["spatial"]["person_ground"]
            ground["timestamp"] = ts
            for foot in ground["feet"].values():
                foot["image_evidence_timestamp"] = ts
            current, = await runtime.process_packet(incoming, None)
            assert current.payload["spatial"]["pointing"]["selected_entity_id"] == "target"
            if sequence == 1:
                late = replace(deepcopy(first), lifecycle=Lifecycle.CLOSE)
                if source_wide:
                    late.payload["subject"] = {}
                assert await runtime.process_packet(late, None) == []
        await runtime.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("interruption", ["idle", "pause", "stale", "missing"])
def test_interrupted_target_needs_a_new_dwell(tmp_path, monkeypatch, interruption):
    async def scenario():
        runtime, template = await pointing_fixture(tmp_path, {"arm": "gesture"})
        now = 1000.0
        monkeypatch.setattr(time, "monotonic", lambda: now)
        monkeypatch.setattr(time, "time", lambda: now)

        async def decision(sequence, timestamp):
            sample = gesture_sample(template, sequence, timestamp, "one")
            output, = await runtime.process_packet(sample, None)
            return output.payload["spatial"]["pointing"]["selected_entity_id"]

        assert await decision(1, 1.0) is None
        assert await decision(2, 1.15) is None
        if interruption in ("idle", "pause"):
            now += 1.0
            if interruption == "idle":
                assert await runtime.on_idle(None) == []
                assert not runtime.timestamps
        else:
            invalid = gesture_sample(template, 3, 1.2, "one")
            if interruption == "missing":
                invalid.payload.pop("capture_evidence")
            else:
                invalid.payload["capture_evidence"]["published_at"] -= 1
            rejected, = await runtime.process_packet(invalid, None)
            assert rejected.payload["spatial"]["pointing"]["status"] == "unavailable"
        assert await decision(4, 1.30) is None
        assert await decision(5, 1.45) is None
        assert await decision(6, 1.60) == "target"
        await runtime.shutdown()

    asyncio.run(scenario())


def test_target_expires_while_reading_composition(tmp_path, monkeypatch):
    async def scenario():
        runtime, sample = await pointing_fixture(tmp_path, {})
        now = 1000.0
        monkeypatch.setattr(time, "monotonic", lambda: now)
        monkeypatch.setattr(time, "time", lambda: now)
        read = runtime.store.get_config

        async def delayed_read():
            nonlocal now
            now += 0.2
            return await read()

        monkeypatch.setattr(runtime.store, "get_config", delayed_read)
        first = gesture_sample(sample, 1, 1.0, None)
        now += 0.6
        output, = await runtime.process_packet(first, None)
        result = output.payload["spatial"]["pointing"]
        assert result["reason"] == "frame_too_old"
        assert result["frame_age_seconds"] == pytest.approx(0.8)
        assert result["selected_entity_id"] is None
        assert "direction" not in result
        fresh, = await runtime.process_packet(gesture_sample(sample, 2, 1.1, None), None)
        assert fresh.payload["spatial"]["pointing"]["selected_entity_id"] == "target"
        await runtime.shutdown()

    asyncio.run(scenario())
