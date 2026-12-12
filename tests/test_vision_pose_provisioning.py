"""Provisioning contract tests; constant ONNX fixtures do not qualify pose accuracy."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
from pathlib import Path

import numpy as np
import pytest

from toposync_ext_vision.processing.contracts import DetectionObject
from toposync_ext_vision.processing.runtime_backends import build_pose_backend
from toposync_ext_vision.processing.runtime_backends.catalog import collect_vision_runtime_backends
from toposync_ext_vision.registry import (
    ModelRegistry,
    ModelRegistryError,
    build_default_model_registry,
)
from toposync_ext_vision.registry.artifact_upload import upload_model_artifact
from toposync_ext_vision.registry.builtin_data import OFFICIAL_POSE_MODEL_IDS
from toposync_ext_vision.registry.installer import VisionModelInstallManager
from toposync_ext_vision.registry.model_store import import_custom_manifest, is_official_model_id
from toposync_ext_vision.registry.recommendations import (
    build_task_model_catalog,
    list_official_pose_shortlist,
    recommend_pose_models,
)


def _model(
    path: Path, *, input_shape=None, output_shape=None, output_dtype=None, input_name="input_1", landmark_x=128,
    wrist_logits=None,
) -> Path:
    import onnx
    from onnx import TensorProto, helper

    shape = input_shape or [1, 256, 256, 3]
    tensors = [
        ("Identity", output_shape or [1, 195]),
        ("Identity_1", [1, 1]),
        ("Identity_4", [1, 117]),
    ]
    nodes, outputs = [], []
    for name, dimensions in tensors:
        dtype = output_dtype or TensorProto.FLOAT
        values = np.full(dimensions, 0.9, dtype=np.float32)
        if name == "Identity" and dimensions == [1, 195]:
            points = values.reshape(39, 5)
            points[:, 0] = landmark_x
            points[:, 1] = 128
            if wrist_logits is not None:
                points[15:17, 3:5] = wrist_logits
        values = values.flatten().tolist()
        constant = helper.make_tensor(f"constant_{name}", dtype, dimensions, values)
        nodes.append(helper.make_node("Constant", inputs=[], outputs=[name], value=constant))
        outputs.append(helper.make_tensor_value_info(name, dtype, dimensions))
    graph = helper.make_graph(
        nodes,
        "pose_contract_fixture",
        [helper.make_tensor_value_info(input_name, TensorProto.FLOAT, shape)],
        outputs,
    )
    model = helper.make_model(graph, opset_imports=[helper.make_operatorsetid("", 13)])
    model.ir_version = 10
    onnx.save(model, path)
    return path


def _manifest(path: Path, *, official=False):
    manifest = (
        build_default_model_registry().get_manifest("mediapipe_pose_33").model_copy(deep=True)
    )
    manifest.artifact_path = str(path.resolve())
    manifest.sha256 = hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else ""
    if not official:
        manifest.model_id = "custom.pose.test"
    return manifest


def _catalog(manifest):
    return build_task_model_catalog(
        task="pose",
        execution_providers=["CPUExecutionProvider"],
        model_registry=ModelRegistry([manifest]),
    )["items"][0]


def test_builtin_pose_is_pinned_official_and_uses_managed_store(tmp_path, monkeypatch):
    monkeypatch.setenv("TOPOSYNC_DATA_DIR", str(tmp_path))
    registry = build_default_model_registry()
    manifest = registry.get_manifest("mediapipe_pose_33")
    assert manifest is not None and not registry.load_errors
    assert OFFICIAL_POSE_MODEL_IDS == ("mediapipe_pose_33", "rtmpose_halpe26")
    assert is_official_model_id(manifest.model_id)
    assert manifest.sha256 == "9d89c599319a18fb7d2e28451a883476164543182bafca5f09eb2cf767ed2f3f"
    assert manifest.provenance.source_ref == "47534e27c9851bb1128ccc0102f1145e27f23f98"
    assert manifest.provenance.source_ref in manifest.acquisition.source_url
    assert (
        manifest.resolve_artifact_path()
        == tmp_path / "vision-models/mediapipe/pose_estimation_mediapipe_2023mar.onnx"
    )
    assert manifest.license.code_license == "Apache-2.0"
    assert manifest.license.redistribution_allowed is True
    assert "GHUM" in manifest.license.dataset_notes
    assert manifest.hardware_profiles.cuda is False
    assert manifest.hardware_profiles.mps is False
    assert list_official_pose_shortlist(model_registry=registry)[0]["model_id"] == manifest.model_id
    recommendation = recommend_pose_models(
        model_registry=registry, execution_providers=["CPUExecutionProvider"]
    )
    item = recommendation["items"][0]
    assert item["source_kind"] == "official"
    assert item["availability"] == "manifest_only"
    manager = VisionModelInstallManager(data_dir=tmp_path)
    acquisition = manager.acquisition_info(manifest)
    assert acquisition["install_supported"] is True
    assert acquisition["install_source_kind"] == "download"
    assert acquisition["install_source_label"] == manifest.acquisition.source_url
    backends = {item["id"]: item for item in collect_vision_runtime_backends()}
    assert "pose" in backends["onnxruntime"]["tasks"]


def test_pose_catalog_checks_runtime_task_support_and_missing_artifact(tmp_path):
    manifest = _manifest(tmp_path / "absent.onnx")
    assert _catalog(manifest)["availability_reason"] == "artifact_missing"
    catalog = build_task_model_catalog(
        task="pose",
        execution_providers=["CPUExecutionProvider"],
        model_registry=ModelRegistry([manifest]),
        runtime_backends=[{"id": "onnxruntime", "available": True, "tasks": ["detection"]}],
    )
    assert catalog["items"][0]["availability_reason"] == "task_unsupported"
    with pytest.raises(FileNotFoundError, match="Pose model missing"):
        build_pose_backend(manifest)


def test_catalog_revalidates_modified_artifact_and_recovers(tmp_path):
    path = _model(tmp_path / "pose.onnx")
    manifest = _manifest(path)
    original = path.read_bytes()
    assert _catalog(manifest)["availability"] == "available"
    path.write_bytes(b"x" * len(original))
    invalid = _catalog(manifest)
    assert invalid["availability"] == "incompatible"
    assert "checksum mismatch" in invalid["availability_reason"].lower()
    path.write_bytes(original)
    assert _catalog(manifest)["availability"] == "available"


@pytest.mark.parametrize(
    "changes",
    [
        {"width": 128},
        {"layout": "nchw"},
        {"color_order": "bgr"},
        {"dtype": "uint8"},
        {"rescale_factor": 1.0},
        {"pad_value": 114},
        {"resize_mode": "letterbox"},
        {"tensor_name": "wrong"},
    ],
)
def test_pose_rejects_incompatible_manifest_input(tmp_path, changes):
    manifest = _manifest(_model(tmp_path / "pose.onnx"))
    manifest.input = manifest.input.model_copy(update=changes)
    with pytest.raises(ValueError, match="Incompatible pose manifest"):
        build_pose_backend(manifest)
    assert _catalog(manifest)["availability"] == "incompatible"


@pytest.mark.parametrize(
    "kwargs,reason",
    [
        ({"input_shape": [1, 3, 256, 256]}, "Incompatible pose input"),
        ({"input_name": "wrong"}, "Incompatible pose input"),
        ({"output_shape": [1, 99]}, "Incompatible pose outputs"),
        ({"output_dtype": 11}, "Incompatible pose outputs"),
    ],
)
def test_pose_rejects_incompatible_artifact_tensors(tmp_path, kwargs, reason):
    manifest = _manifest(_model(tmp_path / "pose.onnx", **kwargs))
    with pytest.raises(ValueError, match=reason):
        build_pose_backend(manifest)
    item = _catalog(manifest)
    assert item["availability"] == "incompatible" and reason in item["availability_reason"]


def test_corrupt_onnx_with_matching_checksum_has_actionable_error(tmp_path):
    path = tmp_path / "corrupt.onnx"
    path.write_bytes(b"not an ONNX protobuf")
    with pytest.raises(ValueError, match="Pose model could not be opened"):
        build_pose_backend(_manifest(path))


def test_custom_pose_import_validates_runtime_then_persists_and_protects_official_id(tmp_path):
    manifest = _manifest(_model(tmp_path / "pose.onnx"))
    result = import_custom_manifest(
        manifest_text=manifest.model_dump_json(), data_dir=tmp_path / "server"
    )
    saved = json.loads(Path(result["manifest_path"]).read_text())
    assert saved["task"] == "pose" and saved["sha256"] == manifest.sha256
    manifest.model_id = "mediapipe_pose_33"
    with pytest.raises(ModelRegistryError, match="cannot override first-party"):
        import_custom_manifest(
            manifest_text=manifest.model_dump_json(), data_dir=tmp_path / "server"
        )
    manifest.model_id = "custom.pose.invalid"
    manifest.input.layout = "nchw"
    with pytest.raises(ValueError, match="Incompatible pose manifest"):
        import_custom_manifest(
            manifest_text=manifest.model_dump_json(), data_dir=tmp_path / "server"
        )
    assert not (tmp_path / "server/vision-manifests/custom.pose.invalid.json").exists()


@pytest.mark.parametrize("valid", [True, False])
def test_existing_installer_validates_pose_before_replacing_target(tmp_path, monkeypatch, valid):
    async def scenario():
        source = _model(tmp_path / "source.onnx", output_shape=[1, 195] if valid else [1, 99])
        manifest = _manifest(source)
        target = tmp_path / "target.onnx"
        previous = b"previous artifact remains recoverable"
        target.write_bytes(previous)
        manifest.artifact_path = str(target)
        monkeypatch.setenv("TOPOSYNC_VISION_MODEL_SOURCE_CUSTOM_POSE_TEST", str(source))
        manager = VisionModelInstallManager(data_dir=tmp_path)
        job = manager.start_install(
            model_id=manifest.model_id, model_registry=ModelRegistry([manifest]), force=True
        )
        assert job["status"] == "queued"
        await manager._tasks[manifest.model_id]
        result = manager.get_job(manifest.model_id)
        assert result["status"] == ("completed" if valid else "failed")
        assert target.read_bytes() == (source.read_bytes() if valid else previous)
        assert not list(tmp_path.glob("*.part"))
        if not valid:
            assert "Incompatible pose outputs" in result["error"]

    asyncio.run(scenario())


def test_existing_corrupt_pose_is_not_reported_already_ready(tmp_path, monkeypatch):
    source = _model(tmp_path / "source.onnx")
    manifest = _manifest(source)
    target = tmp_path / "corrupt.onnx"
    target.write_bytes(b"corrupt")
    manifest.artifact_path = str(target)
    monkeypatch.setenv("TOPOSYNC_VISION_MODEL_SOURCE_CUSTOM_POSE_TEST", str(source))
    async def scenario():
        manager = VisionModelInstallManager(data_dir=tmp_path)
        job = manager.start_install(model_id=manifest.model_id, model_registry=ModelRegistry([manifest]))
        assert job["status"] == "queued"
        await manager._tasks[manifest.model_id]
        assert manager.get_job(manifest.model_id)["status"] == "failed"
        assert "Checksum mismatch" in manager.get_job(manifest.model_id)["error"]
        assert target.read_bytes() == b"corrupt"
    asyncio.run(scenario())


def test_pose_upload_validates_before_replacing_and_recovers(tmp_path):
    source = _model(tmp_path / "valid.onnx")
    manifest = _manifest(source)
    target = tmp_path / "target.onnx"
    target.write_bytes(b"previous")
    manifest.artifact_path = str(target)
    wrong = _model(tmp_path / "wrong.onnx", output_shape=[1, 99])
    manifest.sha256 = ""  # Custom upload still requires a compatible graph without a pinned hash.
    registry = ModelRegistry([manifest])
    with pytest.raises(ModelRegistryError, match="Uploaded pose model is incompatible"):
        upload_model_artifact(
            model_id=manifest.model_id,
            stream=io.BytesIO(wrong.read_bytes()),
            model_registry=registry,
        )
    assert target.read_bytes() == b"previous"
    assert not list(tmp_path.glob("*.part"))
    result = upload_model_artifact(
        model_id=manifest.model_id, stream=io.BytesIO(source.read_bytes()), model_registry=registry
    )
    assert result["artifact_exists"] and result["replaced"]
    assert target.read_bytes() == source.read_bytes()


def test_backend_retains_actor_reference_without_claiming_observation(tmp_path):
    manifest = _manifest(_model(tmp_path / "pose.onnx"))
    backend = build_pose_backend(manifest)
    options = backend._session.get_session_options()
    assert options.intra_op_num_threads == 2
    assert options.inter_op_num_threads == 1
    assert options.get_session_config_entry("session.intra_op.allow_spinning") == "0"
    detection = DetectionObject(
        label="person",
        label_id=0,
        score=0.9,
        bbox01=(0.1, 0.1, 0.9, 0.9),
        model_id="fixture",
        metadata={"actor_subject_id": "actor:123", "pose_detection_index": 4},
    )
    poses = backend.estimate_pose(np.zeros((100, 100, 3), dtype=np.uint8), detections=[detection])
    assert len(poses) == 1
    assert poses[0].metadata["actor_subject_id"] == "actor:123"
    assert poses[0].metadata["source_detection_index"] == 4
    assert all(point.visibility == "unknown" for point in poses[0].landmarks)
    assert not poses[0].metadata["relative_landmarks_3d"]["metric_calibrated"]


@pytest.mark.parametrize("invalid", [np.nan, np.inf, -np.inf])
def test_mediapipe_requires_finite_visibility_and_presence_for_joint_score(tmp_path, invalid):
    path = _model(tmp_path / "pose.onnx", wrist_logits=[(invalid, 0), (0, invalid)])
    backend = build_pose_backend(_manifest(path))
    detection = DetectionObject(
        label="person", label_id=0, score=0.9, bbox01=(0.1, 0.1, 0.9, 0.9), model_id="fixture",
    )
    pose, = backend.estimate_pose(np.zeros((100, 100, 3), dtype=np.uint8), detections=[detection])

    assert pose.metadata["visibility_scores"][15:17] == [None, 0.5]
    assert pose.metadata["presence_scores"][15:17] == [0.5, None]
    for index in (15, 16):
        assert pose.landmarks[index].position is not None
        assert pose.landmarks[index].model_score is None
        assert pose.keypoints[index][2] == 0.0
    assert pose.landmarks[14].model_score == pytest.approx(1 / (1 + np.exp(-0.9)))
    json.dumps([pose.metadata, pose.keypoints, [p.to_dict() for p in pose.landmarks]], allow_nan=False)


@pytest.mark.parametrize("landmark_x,expected", [(128, 1), (64, 0)])
def test_mediapipe_does_not_assign_neighbour_torso_to_requested_person(tmp_path, landmark_x, expected):
    backend = build_pose_backend(_manifest(_model(tmp_path / "pose.onnx", landmark_x=landmark_x)))
    detection = DetectionObject(label="person", label_id=0, score=0.9,
                                bbox01=(0.75, 0.1, 0.95, 0.9), model_id="fixture",
                                metadata={"actor_subject_id": "right-person"})
    poses = backend.estimate_pose(np.zeros((100, 100, 3), dtype=np.uint8), detections=[detection])
    assert len(poses) == expected


@pytest.mark.parametrize("detections", [None, [], [DetectionObject(
    label="car", label_id=2, score=0.9, bbox01=(0.1, 0.1, 0.9, 0.9), model_id="fixture"
)]])
def test_mediapipe_without_people_does_not_require_a_frame(tmp_path, detections):
    backend = build_pose_backend(_manifest(_model(tmp_path / "pose.onnx")))
    assert backend.estimate_pose(None, detections=detections) == []


def test_mediapipe_with_person_still_requires_a_valid_frame(tmp_path):
    backend = build_pose_backend(_manifest(_model(tmp_path / "pose.onnx")))
    detection = DetectionObject(
        label="person", label_id=0, score=0.9,
        bbox01=(0.1, 0.1, 0.9, 0.9), model_id="fixture",
    )
    with pytest.raises(ValueError, match="Pose requires a BGR image"):
        backend.estimate_pose(None, detections=[detection])


@pytest.mark.parametrize(
    ("label", "other_box", "masked_side"),
    [
        ("person", (.62, .1, .72, .9), "right"),
        ("person", (.28, .1, .38, .9), "left"),
        ("person", (.62, .4, .72, .6), None),  # Only the larger crop contains both centres.
        ("person", (.49, .1, .59, .9), None),  # Centres within the protected margins.
        ("person", (.62, .91, .72, 1.), None),
        ("car", (.62, .1, .72, .9), None),
    ],
)
def test_mediapipe_masks_only_mutual_lateral_person_context(tmp_path, label, other_box, masked_side):
    from toposync_ext_vision.processing.runtime_backends.mediapipe_pose import prepare_person_crop

    backend = build_pose_backend(_manifest(_model(tmp_path / "pose.onnx")))
    frame = np.full((101, 201, 3), 255, dtype=np.uint8)
    target = DetectionObject(
        label="person", label_id=0, score=.9, bbox01=(.45, .1, .55, .9), model_id="fixture",
    )
    other = DetectionObject(label=label, label_id=1, score=.9, bbox01=other_box, model_id="fixture")
    original, bounds = prepare_person_crop(frame, target.bbox01)
    session = backend._session
    inputs = []

    class CaptureInput:
        def run(self, names, feed):
            inputs.append(next(iter(feed.values())).copy())
            return session.run(names, feed)

    backend._session = CaptureInput()
    poses = backend.estimate_pose(frame, detections=[target, other])
    assert poses[0].metadata["crop_pixels"] == list(bounds)
    expected = original.copy()
    # Native target spans x=90..110. Its protected margin adds 2.5 pixels on either side.
    left, _, right, _ = bounds
    if masked_side == "right":
        expected[:, :, int(np.ceil((112.5 - left) * 256 / (right - left))):] = 0
    if masked_side == "left":
        expected[:, :, :int(np.floor((87.5 - left) * 256 / (right - left)))] = 0
    np.testing.assert_array_equal(inputs[0], expected)
    assert frame.min() == 255


@pytest.mark.parametrize("case", ["background", "mixed", "zero", "nonfinite", "trimmed"])
def test_only_complete_background_excludes_a_pointing_landmark(case):
    from types import SimpleNamespace
    from toposync_ext_vision.processing.runtime_backends.mediapipe_pose import _mark_head_and_hand_background

    marks = [SimpleNamespace(position=None) for _ in range(33)]
    marks[20] = SimpleNamespace(name="right_index", position=(128 / 255, 128 / 255))
    marks[7] = SimpleNamespace(name="left_ear", position=(64 / 255, 64 / 255))
    pose = SimpleNamespace(landmarks=marks, metadata={"crop_pixels": [0, 0, 256, 256]})
    mask = np.ones((256, 256), dtype=np.float32)
    mask[125:132, 125:132] = -1.
    if case in ("mixed", "zero", "nonfinite"):
        mask[128, 128] = {"mixed": 1., "zero": 0., "nonfinite": np.nan}[case]
    columns = (0, 129) if case == "trimmed" else (0, 256)
    _mark_head_and_hand_background(pose, mask, columns, 256, 256)
    assert pose.metadata.get("landmarks_outside_person_mask", []) == (["right_index"] if case == "background" else [])


@pytest.mark.parametrize("case", ["exclusive", "shared", "outside_detection", "trimmed", "nonfinite"])
def test_foot_conflict_requires_two_distinct_masks_at_the_same_native_pixels(tmp_path, case):
    from toposync_ext_vision.processing.runtime_backends.mediapipe_pose import _mark_foot_mask_conflicts

    backend = build_pose_backend(_manifest(_model(tmp_path / "pose.onnx")))
    other_box = (.62, .1, .75, .9) if case == "outside_detection" else (.45, .15, .8, .9)
    people = [DetectionObject(label="person", label_id=0, score=.9, bbox01=b, model_id="test")
              for b in [(.20, .10, .82, .90), other_box]]
    poses = backend.estimate_pose(np.zeros((201, 301, 3), np.uint8), detections=people)
    assert len(poses) == 2 and all("foot_mask_conflicts" not in p.metadata for p in poses)
    foot = poses[0].landmarks[31]
    original = foot.to_dict()
    x, y = np.multiply(foot.position, [300, 200])
    left, top, right, bottom = poses[1].metadata["crop_pixels"]
    col, row = np.rint([(x + .5 - left) * 256 / (right - left) - .5,
                        (y + .5 - top) * 256 / (bottom - top) - .5]).astype(int)
    other = np.full((256, 256), -1, np.float32)
    other[max(row-8, 0):row+9, max(col-8, 0):col+9] = 1
    if case == "nonfinite":
        other[row, col] = np.nan
    own = np.full((256, 256), 1 if case == "shared" else -1, np.float32)
    columns = (col, 256) if case == "trimmed" else (0, 256)
    _mark_foot_mask_conflicts(poses, [(own, (0, 256)), (other, columns)], 301, 201)
    conflicts = poses[0].metadata.get("foot_mask_conflicts", [])
    assert conflicts == (["left_heel", "right_heel", "left_foot_index", "right_foot_index"]
                         if case == "exclusive" else [])
    assert foot.to_dict() == original


@pytest.mark.parametrize(("case", "conflicted"), [
    ("outside", True), ("touching_own_box", False), ("partly_in_other_box", False),
    ("own_center_positive", False), ("own_majority_positive", False),
    ("own_majority_unknown", False), ("own_nonfinite", False), ("other_mixed", False),
])
def test_mixed_foot_mask_requires_independent_detector_and_mask_evidence(case, conflicted):
    from types import SimpleNamespace

    from toposync_ext_vision.processing.runtime_backends.mediapipe_pose import _mark_foot_mask_conflicts

    # Integer crop and 256-square source make the 7x7 native patch exactly [125, 131] on each axis.
    foot = SimpleNamespace(name="right_foot_index", position=(128 / 255, 128 / 255))
    own_bottom = 125 if case == "touching_own_box" else 120
    other_bottom = 130 if case == "partly_in_other_box" else 160
    metadata = {"crop_pixels": [0, 0, 256, 256]}
    target = SimpleNamespace(bbox01=(0, 0, 1, own_bottom / 255), landmarks=[None] * 29 + [foot],
                             metadata=metadata.copy())
    other = SimpleNamespace(bbox01=(0, 0, 1, other_bottom / 255), landmarks=[], metadata=metadata.copy())
    own_mask = np.full((256, 256), -1, np.float32)
    own_mask[125:132, 125:127] = 1
    other_mask = np.ones_like(own_mask)
    if case == "own_center_positive":
        own_mask[128, 128] = 1
    elif case in ("own_majority_positive", "own_majority_unknown"):
        own_mask[125:132, 127:131] = 1 if case == "own_majority_positive" else 0
        own_mask[128, 128] = -1
    elif case == "own_nonfinite":
        own_mask[131, 131] = np.nan
    elif case == "other_mixed":
        other_mask[131, 131] = -1

    _mark_foot_mask_conflicts([target, other], [(own_mask, (0, 256)), (other_mask, (0, 256))], 256, 256)

    assert target.metadata.get("foot_mask_conflicts", []) == ([foot.name] if conflicted else [])
    assert foot.position == (128 / 255, 128 / 255)
