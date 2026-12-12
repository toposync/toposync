from __future__ import annotations

import asyncio

import pytest

from toposync.runtime.pipelines.execution import PipelineRuntimeDependencies
from toposync.runtime.pipelines.runtime import Artifact, Packet
from toposync_ext_vision.pipelines import ModelRegistry, PoseObject, VisionPoseEstimateRuntime
from toposync_ext_vision.registry import ModelManifest


class _Context:
    async def run_blocking(self, func, /, *args, **kwargs):  # noqa: ANN001
        kwargs = dict(kwargs)
        kwargs.pop("concurrency_key", None)
        return func(*args, **kwargs)


def _build_registry() -> ModelRegistry:
    return ModelRegistry(
        [
            ModelManifest(
                model_id="fake.pose",
                display_name="Fake Pose",
                task="pose",
                runtime="onnxruntime",
                artifact_format="onnx",
                artifact_path="fake://pose",
            )
        ]
    )


def test_vision_pose_estimate_runtime_annotates_packet_and_links_tracking_ids() -> None:
    async def scenario() -> None:
        class _Backend:
            backend_id = "fake_pose"

            def estimate_pose(self, frame, *, detections=None):  # noqa: ANN001
                _ = frame
                assert isinstance(detections, list)
                assert detections and detections[0].label == "person"
                return [
                    PoseObject(
                        label="Person",
                        score=0.88,
                        bbox01=(0.2, 0.25, 0.8, 0.75),
                        keypoints=[(0.25, 0.25, 0.95), (0.75, 0.75, 0.80)],
                        model_id="",
                        metadata={"source": "fake"},
                    )
                ]

        deps = PipelineRuntimeDependencies(
            pose_backend_factory=lambda manifest: _Backend(),
            vision_model_registry=_build_registry(),
        )
        runtime = VisionPoseEstimateRuntime({"model_id": "fake.pose"}, deps)
        packet = Packet.create(
            stream_id="camera:test",
            payload={
                "frame_crop": {
                    "bbox01": [0.25, 0.1, 0.75, 0.9],
                    "output_artifact_name": "main",
                },
                "vision": {
                    "task": "tracking",
                    "detections": [
                        {
                            "label": "person",
                            "label_id": 0,
                            "score": 0.93,
                            "bbox01": [0.2, 0.25, 0.8, 0.75],
                            "model_id": "fake.detector",
                        }
                    ],
                    "tracks": [
                        {
                            "tracking_id": "trk:camera:test:7",
                            "label": "person",
                            "bbox01": [0.35, 0.3, 0.65, 0.7],
                            "model_id": "fake.detector",
                            "tracker_id": "simple_iou_kalman",
                        }
                    ],
                },
            },
            artifacts={
                "main": Artifact(name="main", data=object(), mime_type="image/raw"),
            },
        )

        out_packets = await runtime.process_packet(packet, _Context())
        assert len(out_packets) == 1
        out = out_packets[0]
        vision = out.payload.get("vision", {})
        assert vision.get("task") == "pose"
        assert vision.get("model_id") == "fake.pose"
        assert vision.get("runtime") == "fake_pose"
        poses = vision.get("poses")
        assert isinstance(poses, list)
        assert poses[0]["tracking_id"] == "trk:camera:test:7"
        assert poses[0]["bbox01"] == [0.35, 0.30000000000000004, 0.65, 0.7000000000000001]
        assert poses[0]["keypoints"] == [
            [0.375, 0.30000000000000004, 0.95],
            [0.625, 0.7000000000000001, 0.8],
        ]
        assert out.payload.get("tracking_id") == "trk:camera:test:7"

    asyncio.run(scenario())


@pytest.mark.parametrize("backend", ["mediapipe", "halpe"])
def test_capped_pose_keeps_neighbours_and_selected_geometry_when_hands_fail(backend):
    import numpy as np
    from toposync.runtime.pipelines.image_geometry import image_geometry
    from toposync_ext_vision.processing.runtime_backends.mediapipe_pose import MediaPipePoseBackend
    from toposync_ext_vision.processing.runtime_backends.rtmpose_halpe26 import RTMPoseHalpe26Backend

    first, second = (.26, .15, .44, .88), (.48, .15, .66, .88)

    body_type = MediaPipePoseBackend if backend == "mediapipe" else RTMPoseHalpe26Backend

    class Body(body_type):
        def __init__(self):
            pass

        def estimate_pose(self, frame, *, detections, neighbour_boxes):
            assert [item.bbox01 for item in detections] == [first]
            assert neighbour_boxes == [first, second]
            return [PoseObject("person", .98, first, [(.33, .3, .9)], "fake.pose")]

    class Hands:
        def estimate_person_hands(self, frame, detections):
            raise ValueError("Hand proposal capacity exceeded")

    deps = PipelineRuntimeDependencies(vision_model_registry=_build_registry(),
                                       pose_backend_factory=lambda manifest: Body())
    runtime = VisionPoseEstimateRuntime(
        {"model_id": "fake.pose", "estimate_hands": True, "max_poses_per_frame": 1}, deps,
    )
    runtime._hands_backend = Hands()
    def image(name, width, height):
        return Artifact(name, np.zeros((height, width, 3), np.uint8),
                        metadata={"image_geometry": image_geometry(width, height, {})})

    tracks = [dict(label="person", bbox01=first, tracking_id=name) for name in ("A", "B")]
    detections = [dict(label="person", label_id=0, score=score, bbox01=bbox, model_id="test")
                  for score, bbox in ((.98, first), (.78, second))]
    for ordered in (tracks, tracks[::-1]):
        source = Packet.create(stream_id="camera", artifacts={
            "reference": image("reference", 200, 800), "main": image("main", 400, 320),
        }, payload={"vision": {"tracks": ordered, "detections": detections}})
        result, = asyncio.run(runtime.process_packet(source, _Context()))
        vision = result.payload["vision"]
        assert vision["pose_source_size"] == [400, 320] and vision["pose_status"] == "ready"
        assert vision["hand_status"] == "inference_failed"
        pose, = vision["poses"]
        assert "tracking_id" not in pose and "hands" not in pose


def test_extrapolated_wrist_inside_stream_remains_outside_the_selected_image():
    from toposync_ext_vision.processing.pose_landmarks import PoseLandmark

    registry = _build_registry()
    operator = VisionPoseEstimateRuntime(
        {"model_id": "fake.pose"}, PipelineRuntimeDependencies(vision_model_registry=registry)
    )
    packet = Packet.create(stream_id="camera:test", payload={
        "frame_crop": {"output_artifact_name": "main", "bbox01": [0, 0.1, 1, 1]},
    })
    points = [
        PoseLandmark(0, "right_wrist", (0.7, -0.04), 0.95),
        PoseLandmark(1, "left_wrist", (0.3, 0), 0.95),
    ]
    pose = PoseObject("person", 0.98, (0.1, 0, 0.9, 0.9), [], "fake.pose", landmarks=points)
    [projected] = operator._normalize_poses(
        [pose], packet=packet, manifest=registry.get_manifest("fake.pose"),
        track_hints=[], selected_artifact_name="main",
    )
    right, left = projected.landmarks
    assert right.position == pytest.approx((0.7, 0.064))
    assert right.visibility == "outside_image"
    assert left.visibility == "unknown"
    assert projected.metadata["image_estimate"]["landmarks"] == [p.to_dict() for p in points]
