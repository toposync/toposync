from __future__ import annotations

import asyncio
from typing import Any

import numpy as np

from toposync.runtime.pipelines.execution import PipelineRuntimeDependencies
from toposync.runtime.pipelines.runtime import Artifact, Lifecycle, Packet
from toposync_ext_vision.pipelines import DetectionObject, ModelManifest, ModelRegistry
from toposync_ext_vision.processing.tasks import VisionCropObjectsRuntime, VisionDetectRuntime


class _Context:
    async def run_blocking(self, func, /, *args, **kwargs):  # noqa: ANN001
        kwargs = dict(kwargs)
        kwargs.pop("concurrency_key", None)
        return func(*args, **kwargs)


def test_capture_union_masks_are_current_and_keep_transparency():
    async def scenario():
        capture = {'capture_instance': 'fixture', 'generation': 1, 'sequence': 1}
        image = np.full((20, 20, 3), 150, dtype=np.uint8)
        masks = [np.zeros((20, 20), dtype=np.uint8) for _ in range(2)]
        masks[0][2:18, 2:6] = 1
        masks[1][2:18, 12:16] = 1
        source = Packet.create(stream_id='group', payload={'subject': {'id': 'group', 'bbox01': [0, 0, 1, 1]},
            'capture_evidence': capture, 'association': {'group': {'members': ['first', 'second']}},
            'vision': {'segmentations': [{'actor_subject_id': 'group', 'mask_artifact_name': str(index)} for index in range(2)]}},
            artifacts={'main': Artifact('main', image), **{str(index): Artifact(str(index), mask,
                metadata={'capture_evidence': capture}) for index, mask in enumerate(masks)}})
        runtime = VisionCropObjectsRuntime({'output_artifact_name': 'activity_capture', 'use_segmentation': True})
        [output] = await runtime.process_packet(source, None)
        crop = output.artifacts['activity_capture']
        assert crop.metadata['kind'] == 'segmentation' and crop.data.shape == (20, 20, 4)
        assert crop.data[5, 3, 3] == 255 and crop.data[5, 14, 3] == 255 and crop.data[5, 9, 3] == 0
        assert crop.metadata['members'] == ['first', 'second']
        source.payload['capture_evidence'] = {**capture, 'sequence': 2}
        [fallback] = await runtime.process_packet(source, None)
        assert fallback.artifacts['activity_capture'].metadata['kind'] == 'rectangle'
        private = source.with_artifact(Artifact('main', image, private=True))
        assert await runtime.process_packet(private, None) == []
    asyncio.run(scenario())


class _OneObjectDetector:
    backend_id = "fake_detector"

    def detect(self, frame: Any, *, categories: set[str] | None = None) -> list[DetectionObject]:  # noqa: ARG002
        detection = DetectionObject(
            label="person",
            label_id=0,
            score=0.92,
            bbox01=(0.20, 0.30, 0.50, 0.70),
            model_id="fake.detector",
        )
        if categories and detection.label not in categories:
            return []
        return [detection]


def _model_registry() -> ModelRegistry:
    return ModelRegistry(
        [
            ModelManifest(
                model_id="fake.detector",
                display_name="Fake Detector",
                task="detection",
                runtime="fake",
                artifact_format="fake",
                artifact_path="fake://detector",
            )
        ]
    )


def test_vision_detect_events_feed_object_crop_without_tracking() -> None:
    async def scenario() -> None:
        deps = PipelineRuntimeDependencies(
            detector_backend_factory=lambda _manifest: _OneObjectDetector(),
            vision_model_registry=_model_registry(),
        )
        detect = VisionDetectRuntime({"model_id": "fake.detector", "emit_mode": "events"}, deps)
        crop = VisionCropObjectsRuntime({"padding_ratio": 0.0, "min_crop_size_px": 1})

        packet = Packet.create(
            stream_id="camera:test",
            lifecycle=Lifecycle.UPDATE,
            payload={"frame_ts": 1.0},
            artifacts={
                "main": Artifact(
                    name="main",
                    data=np.zeros((100, 100, 3), dtype=np.uint8),
                    mime_type="image/raw",
                )
            },
        )

        detection_events = await detect.process_packet(packet, _Context())
        assert [event.lifecycle for event in detection_events] == [Lifecycle.OPEN, Lifecycle.CLOSE]

        cropped: list[Packet] = []
        for event in detection_events:
            cropped.extend(await crop.process_packet(event, _Context()))

        assert [event.lifecycle for event in cropped] == [Lifecycle.OPEN, Lifecycle.CLOSE]
        assert cropped[0].stream_id == cropped[1].stream_id
        assert cropped[0].payload.get("event_id") == cropped[1].payload.get("event_id")
        assert cropped[0].payload.get("correlation_id") == cropped[1].payload.get("correlation_id")
        assert cropped[0].payload.get("tracking_id") is None
        assert "main" in cropped[0].artifacts
        assert tuple(cropped[0].artifacts["main"].data.shape[:2]) == (40, 30)
        assert "main" not in cropped[1].artifacts

    asyncio.run(scenario())


def test_vision_crop_objects_reads_vision_detection_bbox_fallback() -> None:
    async def scenario() -> None:
        crop = VisionCropObjectsRuntime(
            {
                "bbox_field": "missing_bbox",
                "output_artifact_name": "object",
                "padding_ratio": 0.0,
                "min_crop_size_px": 1,
            }
        )
        packet = Packet.create(
            stream_id="obj:camera:test:1",
            lifecycle=Lifecycle.UPDATE,
            payload={
                "event_id": "trk-1",
                "tracking_id": "trk-1",
                "correlation_id": "corr-1",
                "vision": {
                    "detections": [
                        {
                            "label": "person",
                            "score": 0.9,
                            "bbox01": [0.10, 0.20, 0.30, 0.60],
                        }
                    ]
                },
            },
            artifacts={
                "main": Artifact(
                    name="main",
                    data=np.zeros((50, 100, 3), dtype=np.uint8),
                    mime_type="image/raw",
                )
            },
        )

        out = (await crop.process_packet(packet, _Context()))[0]

        assert out.stream_id == packet.stream_id
        assert out.payload.get("event_id") == "trk-1"
        assert out.payload.get("tracking_id") == "trk-1"
        assert out.payload.get("correlation_id") == "corr-1"
        assert "object" in out.artifacts
        assert tuple(out.artifacts["object"].data.shape[:2]) == (20, 20)

    asyncio.run(scenario())


def test_vision_crop_objects_reads_group_event_subject_bbox() -> None:
    async def scenario() -> None:
        crop = VisionCropObjectsRuntime(
            {
                "padding_ratio": 0.0,
                "min_crop_size_px": 1,
            }
        )
        packet = Packet.create(
            stream_id="group:camera:test:1",
            lifecycle=Lifecycle.UPDATE,
            payload={
                "event_id": "grp:camera:test:1",
                "group_event_id": "grp:camera:test:1",
                "subject": {
                    "type": "group_event",
                    "id": "grp:camera:test:1",
                    "lifecycle": "update",
                    "bbox01": [0.10, 0.20, 0.60, 0.80],
                    "member_event_ids": ["evt:camera:test:1", "evt:camera:test:2"],
                },
            },
            artifacts={
                "main": Artifact(
                    name="main",
                    data=np.zeros((100, 100, 3), dtype=np.uint8),
                    mime_type="image/raw",
                )
            },
        )

        out = (await crop.process_packet(packet, _Context()))[0]

        assert out.stream_id == packet.stream_id
        assert out.payload.get("event_id") == "grp:camera:test:1"
        assert "main" in out.artifacts
        assert tuple(out.artifacts["main"].data.shape[:2]) == (60, 50)
        assert out.artifacts["main"].metadata["bbox_source"] == "payload:subject.bbox01"

    asyncio.run(scenario())


def test_strict_optional_crop_preserves_event_without_using_neighbor_or_old_crop():
    async def scenario():
        frame = np.zeros((100, 100, 3), dtype=np.uint8)
        packet = Packet.create(stream_id="visitor", payload={
            "subject": {"id": "visitor"},
            "vision": {"detections": [{"bbox01": [.2, .2, .8, .8]}]},
        }, artifacts={"main": Artifact(name="main", data=frame),
                      "visitor": Artifact(name="visitor", data=frame)})
        runtime = VisionCropObjectsRuntime({"bbox_field": "subject.bbox01",
            "output_artifact_name": "visitor", "fallback_to_detections": False,
            "missing_policy": "pass_through", "padding_ratio": 0})
        output = (await runtime.process_packet(packet, None))[0]
        assert output.payload == packet.payload
        assert output.lifecycle == packet.lifecycle
        assert output.artifacts["main"] is packet.artifacts["main"]
        assert "visitor" not in output.artifacts
        packet.payload["subject"]["bbox01"] = [.1, .2, .5, .8]
        cropped = (await runtime.process_packet(packet, None))[0]
        assert cropped.artifacts["visitor"].data.shape == (60, 40, 3)
        assert cropped.artifacts["main"] is packet.artifacts["main"]
    asyncio.run(scenario())


def test_second_detection_uses_source_pixels_after_object_crop() -> None:
    from toposync.runtime.pipelines.image_geometry import image_geometry

    async def scenario() -> None:
        evidence = {"capture_instance": "source", "generation": 1, "sequence": 7}
        source = Packet.create(
            stream_id="camera:test",
            payload={"capture_evidence": evidence, "subject": {"bbox01": [.2, .3, .6, .7]}},
            artifacts={"main": Artifact("main", np.zeros((100, 100, 3), dtype=np.uint8),
                                        metadata={"image_geometry": image_geometry(100, 100, evidence)})},
        )
        crop = VisionCropObjectsRuntime({"padding_ratio": 0, "output_artifact_name": "detail"})
        [detail] = await crop.process_packet(source, _Context())
        assert detail.artifacts["main"] is source.artifacts["main"]
        detector = VisionDetectRuntime(
            {"model_id": "fake.detector", "emit_mode": "annotate", "input_artifact_name": "detail"},
            PipelineRuntimeDependencies(
                detector_backend_factory=lambda _: _OneObjectDetector(),
                vision_model_registry=_model_registry(),
            ),
        )
        [result] = await detector.process_packet(detail, _Context())
        [person] = result.payload["vision"]["detections"]
        expected = ([20, 30, 20, 30] + 39 * np.array([.2, .3, .5, .7])) / 99
        np.testing.assert_allclose(person["bbox01"], expected)
        shape = person["metadata"]["source_shape"]
        assert shape["capture_evidence"] == evidence
        np.testing.assert_allclose(shape["base01"], [(expected[0] + expected[2]) / 2, expected[3]])
        assert source.artifacts["main"].metadata["image_geometry"]["image_size"] == [100, 100]

    asyncio.run(scenario())


def test_legacy_object_crop_composes_the_selected_image_only() -> None:
    from toposync_ext_vision.processing.artifact_helpers import project_detection_bbox_to_stream_space

    async def scenario() -> None:
        window = [.25, .25, .75, .75]
        box = [.375, .375, .625, .625]
        packet = Packet.create(
            stream_id="camera:test",
            payload={"subject": {"bbox01": box}, "frame_crop": {"bbox01": window, "output_artifact_name": "main"}},
            artifacts={"main": Artifact("main", np.zeros((80, 80, 3), dtype=np.uint8))},
        )
        for name in ("main", "detail"):
            crop = VisionCropObjectsRuntime({"padding_ratio": 0, "output_artifact_name": name})
            [out] = await crop.process_packet(packet, None)
            assert "image_geometry" not in out.artifacts[name].metadata
            assert out.artifacts[name].data.shape[:2] == (40, 40)
            full = (0., 0., 1., 1.)
            assert project_detection_bbox_to_stream_space(full, out, selected_artifact_name=name) == tuple(box)
            assert project_detection_bbox_to_stream_space(full, packet) == tuple(window)
            if name != "main":
                assert project_detection_bbox_to_stream_space(full, out) == tuple(window)

    asyncio.run(scenario())
