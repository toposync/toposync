from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from toposync_ext_vision.processing import get_last_benchmark
import toposync_ext_vision.processing.runtime_backends.onnxruntime_backend as ort_backend_mod
from toposync_ext_vision.processing.runtime_backends import (
    OnnxRuntimeClassificationBackend,
    OnnxRuntimeDetectorBackend,
    OnnxRuntimeSegmentationBackend,
    available_onnxruntime_execution_providers,
    resolve_onnxruntime_execution_providers,
)
from toposync_ext_vision.registry import ModelManifest, build_default_model_registry


def _write_constant_detection_model(path: Path) -> Path:
    import onnx
    from onnx import TensorProto, helper

    input_tensor = helper.make_tensor_value_info("images", TensorProto.FLOAT, [1, 3, 4, 4])
    output_tensor = helper.make_tensor_value_info("boxes", TensorProto.FLOAT, [1, 1, 6])
    constant_boxes = helper.make_tensor(
        "constant_boxes",
        TensorProto.FLOAT,
        [1, 1, 6],
        [0.1, 0.2, 0.4, 0.8, 0.95, 0.0],
    )
    graph = helper.make_graph(
        [helper.make_node("Constant", inputs=[], outputs=["boxes"], value=constant_boxes)],
        "toposync_constant_detector",
        [input_tensor],
        [output_tensor],
    )
    model = helper.make_model(graph, opset_imports=[helper.make_operatorsetid("", 13)])
    model.ir_version = 10
    onnx.save(model, path)
    return path


def _write_manifest(path: Path, model_path: Path) -> Path:
    payload = {
        "model_id": "constant.detector",
        "display_name": "Constant Detector",
        "task": "detection",
        "runtime": "onnxruntime",
        "artifact_format": "onnx",
        "artifact_path": str(model_path),
        "input": {
            "width": 4,
            "height": 4,
            "layout": "nchw",
            "color_order": "rgb",
            "tensor_name": "images",
            "normalization": {"mean": [0.0, 0.0, 0.0], "std": [1.0, 1.0, 1.0]},
        },
        "postprocess": {
            "type": "generic_boxes",
            "output_name": "boxes",
            "box_format": "xyxy01",
            "confidence_threshold_default": 0.4,
            "iou_threshold_default": 0.6,
        },
        "classes": {"source": "test", "labels": ["person"]},
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _write_constant_classification_model(path: Path) -> Path:
    import onnx
    from onnx import TensorProto, helper

    input_tensor = helper.make_tensor_value_info("pixel_values", TensorProto.FLOAT, [1, 3, 4, 4])
    output_tensor = helper.make_tensor_value_info("logits", TensorProto.FLOAT, [1, 2])
    constant_logits = helper.make_tensor("constant_logits", TensorProto.FLOAT, [1, 2], [0.1, 2.4])
    graph = helper.make_graph(
        [helper.make_node("Constant", inputs=[], outputs=["logits"], value=constant_logits)],
        "toposync_constant_classifier",
        [input_tensor],
        [output_tensor],
    )
    model = helper.make_model(graph, opset_imports=[helper.make_operatorsetid("", 13)])
    model.ir_version = 10
    onnx.save(model, path)
    return path


def _write_constant_segmentation_model(path: Path) -> Path:
    import onnx
    from onnx import TensorProto, helper

    input_tensor = helper.make_tensor_value_info("images", TensorProto.FLOAT, [1, 3, 4, 4])
    boxes_tensor = helper.make_tensor_value_info("boxes", TensorProto.FLOAT, [1, 1, 6])
    masks_tensor = helper.make_tensor_value_info("masks", TensorProto.FLOAT, [1, 1, 4, 4])
    constant_boxes = helper.make_tensor(
        "constant_boxes",
        TensorProto.FLOAT,
        [1, 1, 6],
        [0.1, 0.2, 0.8, 0.9, 0.95, 0.0],
    )
    constant_masks = helper.make_tensor(
        "constant_masks",
        TensorProto.FLOAT,
        [1, 1, 4, 4],
        [
            0.0,
            1.0,
            1.0,
            0.0,
            1.0,
            1.0,
            1.0,
            1.0,
            1.0,
            1.0,
            1.0,
            1.0,
            0.0,
            1.0,
            1.0,
            0.0,
        ],
    )
    graph = helper.make_graph(
        [
            helper.make_node("Constant", inputs=[], outputs=["boxes"], value=constant_boxes),
            helper.make_node("Constant", inputs=[], outputs=["masks"], value=constant_masks),
        ],
        "toposync_constant_segmenter",
        [input_tensor],
        [boxes_tensor, masks_tensor],
    )
    model = helper.make_model(graph, opset_imports=[helper.make_operatorsetid("", 13)])
    model.ir_version = 10
    onnx.save(model, path)
    return path


def _write_classification_manifest(path: Path, model_path: Path) -> Path:
    payload = {
        "model_id": "constant.classifier",
        "display_name": "Constant Classifier",
        "task": "classification",
        "runtime": "onnxruntime",
        "artifact_format": "onnx",
        "artifact_path": str(model_path),
        "input": {
            "width": 4,
            "height": 4,
            "layout": "nchw",
            "color_order": "rgb",
            "tensor_name": "pixel_values",
            "normalization": {"mean": [0.0, 0.0, 0.0], "std": [1.0, 1.0, 1.0]},
        },
        "postprocess": {
            "adapter_family": "image_classification_logits",
            "output_name": "logits",
        },
        "classes": {"source": "test", "labels": ["normal", "nsfw"]},
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _write_segmentation_manifest(path: Path, model_path: Path) -> Path:
    payload = {
        "model_id": "constant.segmenter",
        "display_name": "Constant Segmenter",
        "task": "segmentation",
        "runtime": "onnxruntime",
        "artifact_format": "onnx",
        "artifact_path": str(model_path),
        "input": {
            "width": 4,
            "height": 4,
            "layout": "nchw",
            "color_order": "rgb",
            "tensor_name": "images",
            "normalization": {"mean": [0.0, 0.0, 0.0], "std": [1.0, 1.0, 1.0]},
        },
        "postprocess": {
            "adapter_family": "generic_segmentation_masks",
            "output_name": "boxes",
            "mask_output_name": "masks",
            "box_format": "xyxy01",
            "mask_format": "full_frame_binary",
        },
        "classes": {"source": "test", "labels": ["person"]},
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_onnxruntime_disables_native_telemetry_before_creating_sessions(tmp_path, monkeypatch):
    import builtins
    import os

    monkeypatch.setenv("ORT_DISABLE_TELEMETRY", "0")
    original_import = builtins.__import__
    imports = []

    def checked_import(name, *args, **kwargs):
        if name == "onnxruntime":
            assert os.environ["ORT_DISABLE_TELEMETRY"] == "1"
            imports.append(name)
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", checked_import)
    ort = ort_backend_mod._import_onnxruntime()
    assert imports
    calls = []
    disable, session = ort.disable_telemetry_events, ort.InferenceSession

    def disable_telemetry():
        calls.append("disable")
        disable()

    def create_session(*args, **kwargs):
        assert calls and calls[-1] == "disable"
        calls.append("session")
        return session(*args, **kwargs)

    monkeypatch.setattr(ort, "disable_telemetry_events", disable_telemetry)
    monkeypatch.setattr(ort, "InferenceSession", create_session)
    from test_visual_state_embeddings import model_manifest
    from toposync_ext_vision.processing.runtime_backends import build_embedding_backend
    backend = build_embedding_backend(model_manifest(tmp_path))
    backend.embed(np.ones((4, 4, 3), dtype=np.uint8))
    backend.close()
    assert not _sessions(backend._manifest)
    assert calls.count("session") == 1


def test_onnxruntime_backend_runs_on_cpu_and_benchmarks(tmp_path: Path, monkeypatch) -> None:  # noqa: ANN001
    model_path = _write_constant_detection_model(tmp_path / "constant_detector.onnx")
    manifest_path = _write_manifest(tmp_path / "constant_detector.json", model_path)
    monkeypatch.setenv("TOPOSYNC_VISION_MANIFESTS_DIR", str(tmp_path))

    registry = build_default_model_registry()
    manifest = registry.resolve_detector_manifest("constant.detector")

    backend = OnnxRuntimeDetectorBackend(manifest)
    providers = available_onnxruntime_execution_providers()
    assert "CPUExecutionProvider" in providers
    assert "CPUExecutionProvider" in backend.providers

    frame = np.zeros((4, 4, 3), dtype=np.float32)
    detections = backend.detect(frame)
    assert len(detections) == 1
    assert detections[0].label == "person"
    assert detections[0].bbox01 == pytest.approx((0.1, 0.2, 0.4, 0.8), abs=1e-6)
    assert detections[0].score == pytest.approx(0.95, abs=1e-6)

    benchmark = backend.benchmark(frame=frame, iterations=3, warmup_runs=1)
    assert benchmark["model_id"] == "constant.detector"
    assert benchmark["iterations"] == 3
    assert benchmark["avg_latency_ms"] >= 0.0
    assert benchmark["p95_latency_ms"] >= 0.0
    assert get_last_benchmark() is not None

    loaded_manifest = ModelManifest.model_validate(json.loads(manifest_path.read_text(encoding="utf-8")))
    assert loaded_manifest.model_id == "constant.detector"


def test_prepare_onnx_input_applies_rescale_factor_before_normalization() -> None:
    manifest = ModelManifest.model_validate(
        {
            "model_id": "rescale.detector",
            "display_name": "Rescale Detector",
            "task": "detection",
            "runtime": "onnxruntime",
            "artifact_format": "onnx",
            "artifact_path": "/tmp/rescale.detector.onnx",
            "input": {
                "width": 1,
                "height": 1,
                "layout": "nchw",
                "color_order": "bgr",
                "rescale_factor": 1.0 / 255.0,
                "normalization": {"mean": [0.5, 0.5, 0.5], "std": [0.5, 0.5, 0.5]},
            },
            "postprocess": {"type": "generic_boxes"},
        }
    )

    tensor, meta = ort_backend_mod.prepare_onnx_input(np.asarray([[[255.0, 127.5, 0.0]]], dtype=np.float32), manifest)

    assert tensor.shape == (1, 3, 1, 1)
    assert meta["input_width"] == 1
    assert tensor[0, 0, 0, 0] == pytest.approx(1.0, abs=1e-6)
    assert tensor[0, 1, 0, 0] == pytest.approx(0.0, abs=1e-6)
    assert tensor[0, 2, 0, 0] == pytest.approx(-1.0, abs=1e-6)


@pytest.mark.parametrize("dtype", [np.uint8, np.uint16, np.float32, np.float64])
@pytest.mark.parametrize("channels", [None, 1, 3, 4])
@pytest.mark.parametrize("resize_mode", ["stretch", "letterbox"])
@pytest.mark.parametrize("layout", ["nchw", "nhwc"])
def test_prepare_onnx_input_preserves_pixels_when_conversion_follows_resize(
    dtype, channels, resize_mode, layout, monkeypatch
):
    shape = (11, 17) if channels is None else (11, 17, channels)
    frame = (np.random.default_rng(42).random(shape) * 255).astype(dtype)[::2, ::2]
    manifest = ModelManifest.model_validate({
        "model_id": "preprocess.detector", "display_name": "Preprocess Detector",
        "task": "detection", "runtime": "onnxruntime", "artifact_format": "onnx",
        "artifact_path": "/tmp/preprocess.onnx",
        "input": {"width": 4, "height": 4, "layout": layout, "resize_mode": resize_mode,
                  "color_order": "rgb", "pad_value": 114.25, "rescale_factor": 1 / 255,
                  "normalization": {"mean": [0.1, 0.2, 0.3], "std": [0.5, 0.6, 0.7]}},
        "postprocess": {"type": "generic_boxes"},
    })
    original = ort_backend_mod._frame_to_hwc_array
    observed_dtypes = []

    def observe(frame):
        array = original(frame)
        observed_dtypes.append(array.dtype)
        return array

    monkeypatch.setattr(ort_backend_mod, "_frame_to_hwc_array", observe)
    actual, actual_meta = ort_backend_mod.prepare_onnx_input(frame, manifest)
    assert observed_dtypes == [frame.dtype]
    # The previous path rounded pixels before selecting/resizing them.
    monkeypatch.setattr(ort_backend_mod, "_frame_to_hwc_array",
                        lambda value: np.asarray(original(value), dtype=np.float32))
    expected, expected_meta = ort_backend_mod.prepare_onnx_input(frame, manifest)
    np.testing.assert_array_equal(actual, expected)
    assert actual.dtype == np.float32
    assert actual_meta == expected_meta


@pytest.mark.parametrize("layout", ["nchw", "nhwc"])
@pytest.mark.parametrize("color_order", ["bgr", "rgb"])
def test_prepare_onnx_input_owns_contiguous_normalized_pixels(tmp_path: Path, layout: str, color_order: str) -> None:
    path = _write_manifest(tmp_path / "model.json", tmp_path / "model.onnx")
    manifest = ModelManifest.model_validate_json(path.read_bytes())
    manifest.input.layout = layout
    manifest.input.color_order = color_order
    manifest.input.normalization.mean = [1.0, 2.0, 3.0]
    manifest.input.normalization.std = [0.0, 2.0, 4.0]
    frame = np.arange(4 * 4 * 3, dtype=np.float32).reshape(4, 4, 3)
    frame.setflags(write=False)

    tensor, _ = ort_backend_mod.prepare_onnx_input(frame, manifest)

    pixels = frame[:, :, ::-1] if color_order == "rgb" else frame
    expected = (pixels - [1.0, 2.0, 3.0]) / [1.0, 2.0, 4.0]
    if layout == "nchw":
        expected = expected.transpose(2, 0, 1)
    np.testing.assert_array_equal(tensor, expected[None, ...])
    assert tensor.flags.c_contiguous
    assert not np.shares_memory(frame, tensor)


@pytest.mark.parametrize("layout", ["nchw", "nhwc"])
def test_antialiased_resize_normalizes_in_the_resized_buffer(tmp_path: Path, layout: str, monkeypatch) -> None:
    path = _write_manifest(tmp_path / "model.json", tmp_path / "model.onnx")
    manifest = ModelManifest.model_validate_json(path.read_bytes())
    manifest.input.resize_interpolation = "bilinear_antialias"
    manifest.input.layout = layout
    manifest.input.normalization.mean = [3.0, 2.0, 1.0]
    frame = np.broadcast_to(np.array([1, 2, 3], dtype=np.uint8), (8, 9, 3))
    original_resize = ort_backend_mod._resize_image_for_manifest
    buffers = []

    def resize(image, manifest):
        resized, geometry = original_resize(image, manifest)
        buffers.append(resized)
        return resized, geometry

    monkeypatch.setattr(ort_backend_mod, "_resize_image_for_manifest", resize)
    tensor, _ = ort_backend_mod.prepare_onnx_input(frame, manifest)

    assert tensor.shape == ((1, 3, 4, 4) if layout == "nchw" else (1, 4, 4, 3))
    np.testing.assert_array_equal(tensor, 0.0)
    assert tensor.flags.c_contiguous
    assert np.shares_memory(tensor, buffers[0])


@pytest.mark.parametrize("resize_mode", ["stretch", "letterbox"])
def test_antialiased_resize_matches_fractional_reference_pixels(tmp_path: Path, resize_mode: str) -> None:
    path = _write_manifest(tmp_path / "model.json", tmp_path / "model.onnx")
    manifest = ModelManifest.model_validate_json(path.read_bytes())
    manifest.input.width = 3
    manifest.input.height = 3 if resize_mode == "letterbox" else 1
    manifest.input.resize_mode = resize_mode
    manifest.input.pad_value = 114.25
    plane = np.array([[0, 0, 0, 255, 0, 0], [255, 0, 0, 0, 0, 255]], dtype=np.uint8)
    frame = np.repeat(plane[:, :, None], 3, axis=2)
    row = 1 if resize_mode == "letterbox" else 0

    nearest, geometry = ort_backend_mod.prepare_onnx_input(frame, manifest)
    np.testing.assert_array_equal(nearest[0, 0, row], [0, 0, 0])

    manifest.input.resize_interpolation = "bilinear_antialias"
    filtered, filtered_geometry = ort_backend_mod.prepare_onnx_input(frame, manifest)
    # torchvision.transforms.functional.resize on the float plane, as used by RF-DETR.
    np.testing.assert_allclose(filtered[0, 0, row], [54.642857, 47.8125, 72.857143], atol=1e-5)
    assert filtered_geometry == geometry
    if resize_mode == "letterbox":
        np.testing.assert_array_equal(filtered[0, :, [0, 2], :], 114.25)


def test_onnxruntime_classification_backend_runs_and_normalizes_logits(tmp_path: Path, monkeypatch) -> None:  # noqa: ANN001
    model_path = _write_constant_classification_model(tmp_path / "constant_classifier.onnx")
    _write_classification_manifest(tmp_path / "constant_classifier.json", model_path)
    monkeypatch.setenv("TOPOSYNC_VISION_MANIFESTS_DIR", str(tmp_path))

    registry = build_default_model_registry()
    manifest = registry.resolve_classifier_manifest("constant.classifier")

    backend = OnnxRuntimeClassificationBackend(manifest)
    frame = np.zeros((4, 4, 3), dtype=np.float32)
    result = backend.classify(frame)

    assert result.top_label is not None
    assert result.top_label.label == "nsfw"
    assert result.top_label.score == pytest.approx(0.908877, abs=1e-5)
    assert [item.label for item in result.labels] == ["nsfw", "normal"]


def test_onnxruntime_segmentation_backend_runs_generic_masks(tmp_path: Path, monkeypatch) -> None:  # noqa: ANN001
    model_path = _write_constant_segmentation_model(tmp_path / "constant_segmenter.onnx")
    _write_segmentation_manifest(tmp_path / "constant_segmenter.json", model_path)
    monkeypatch.setenv("TOPOSYNC_VISION_MANIFESTS_DIR", str(tmp_path))

    registry = build_default_model_registry()
    manifest = registry.resolve_segmenter_manifest("constant.segmenter")

    backend = OnnxRuntimeSegmentationBackend(manifest)
    frame = np.zeros((4, 4, 3), dtype=np.float32)
    result = backend.segment(frame)

    assert len(result) == 1
    assert result[0].label == "person"
    assert result[0].mask_artifact_name == "mask_0"
    assert result[0].bbox01 == pytest.approx((0.1, 0.2, 0.8, 0.9), abs=1e-6)
    assert result[0].metadata["parser"] == "generic_segmentation_masks"


def test_resolve_onnxruntime_execution_providers_defaults_to_cpu_first(monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.delenv("TOPOSYNC_VISION_ONNXRUNTIME_PROVIDERS", raising=False)
    monkeypatch.setattr(ort_backend_mod, "_installed_onnxruntime_runtime_variant", lambda: "cpu")
    monkeypatch.setattr(
        ort_backend_mod,
        "available_onnxruntime_execution_providers",
        lambda: ["CUDAExecutionProvider", "CPUExecutionProvider", "OpenVINOExecutionProvider"],
    )

    assert resolve_onnxruntime_execution_providers() == [
        "CPUExecutionProvider",
        "OpenVINOExecutionProvider",
        "CUDAExecutionProvider",
    ]


def test_resolve_onnxruntime_execution_providers_prefers_directml_for_directml_bundle(monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.delenv("TOPOSYNC_VISION_ONNXRUNTIME_PROVIDERS", raising=False)
    monkeypatch.setattr(ort_backend_mod, "_installed_onnxruntime_runtime_variant", lambda: "directml")
    monkeypatch.setattr(
        ort_backend_mod,
        "available_onnxruntime_execution_providers",
        lambda: ["DmlExecutionProvider", "CPUExecutionProvider"],
    )

    assert resolve_onnxruntime_execution_providers() == [
        "DmlExecutionProvider",
        "CPUExecutionProvider",
    ]


def test_resolve_onnxruntime_execution_providers_prefers_cuda_for_gpu_bundle(monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.delenv("TOPOSYNC_VISION_ONNXRUNTIME_PROVIDERS", raising=False)
    monkeypatch.setattr(ort_backend_mod, "_installed_onnxruntime_runtime_variant", lambda: "cuda")
    monkeypatch.setattr(
        ort_backend_mod,
        "available_onnxruntime_execution_providers",
        lambda: ["CUDAExecutionProvider", "CPUExecutionProvider", "TensorrtExecutionProvider"],
    )

    assert resolve_onnxruntime_execution_providers() == [
        "CUDAExecutionProvider",
        "CPUExecutionProvider",
    ]


def test_resolve_onnxruntime_execution_providers_honors_env_override(monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setenv("TOPOSYNC_VISION_ONNXRUNTIME_PROVIDERS", "CUDAExecutionProvider,CPUExecutionProvider")
    monkeypatch.setattr(ort_backend_mod, "_installed_onnxruntime_runtime_variant", lambda: "cpu")
    monkeypatch.setattr(
        ort_backend_mod,
        "available_onnxruntime_execution_providers",
        lambda: ["CUDAExecutionProvider", "CPUExecutionProvider", "OpenVINOExecutionProvider"],
    )

    assert resolve_onnxruntime_execution_providers() == [
        "CUDAExecutionProvider",
        "CPUExecutionProvider",
    ]


def test_loaded_model_observation_expires_with_session(tmp_path: Path, monkeypatch) -> None:
    import gc
    import weakref

    model_path = _write_constant_detection_model(tmp_path / "observed.onnx")
    _write_manifest(tmp_path / "observed.json", model_path)
    monkeypatch.setenv("TOPOSYNC_VISION_MANIFESTS_DIR", str(tmp_path))
    manifest = build_default_model_registry().resolve_detector_manifest("constant.detector")
    backend = OnnxRuntimeDetectorBackend(manifest)
    observation = next(item for item in ort_backend_mod.loaded_model_observations()
                       if item["artifact_path"] == str(model_path))
    assert observation["scope"] == "loaded_session"
    assert observation["session_providers"] == backend.providers
    reference = weakref.ref(backend)
    del backend
    gc.collect()
    assert reference() is None
    assert not any(item["artifact_path"] == str(model_path)
                   for item in ort_backend_mod.loaded_model_observations())


def test_detector_reports_each_completed_onnx_call_by_stage(tmp_path, monkeypatch):
    import asyncio
    import time

    from toposync.runtime.pipelines import OperatorRegistry
    from toposync.runtime.pipelines.execution import PipelineRuntimeDependencies
    from toposync.runtime.pipelines.runtime import Artifact, Packet
    from toposync_ext_vision.pipelines import VisionDetectRuntime, register_vision_pipeline_operators

    model = _write_constant_detection_model(tmp_path / "constant.onnx")
    _write_manifest(tmp_path / "constant.json", model)
    monkeypatch.setenv("TOPOSYNC_VISION_MANIFESTS_DIR", str(tmp_path))
    registry = build_default_model_registry()
    backend = OnnxRuntimeDetectorBackend(registry.resolve_detector_manifest("constant.detector"))
    dependencies = PipelineRuntimeDependencies(
        detector_backend_factory=lambda manifest: backend, vision_model_registry=registry,
    )
    clock_ms = 0
    measured = []
    prepare = ort_backend_mod.prepare_onnx_input
    run = backend._session.run

    def prepare_frame(*args):
        nonlocal clock_ms
        clock_ms += 3
        return prepare(*args)

    def infer(*args):
        nonlocal clock_ms
        clock_ms += 11
        return run(*args)

    class Context:
        async def run_blocking(self, func, *args, concurrency_key=None, **kwargs):
            nonlocal clock_ms
            if concurrency_key is None:
                return func(*args, **kwargs)
            assert concurrency_key == "vision.detect:onnxruntime:constant.detector"
            clock_ms += 7
            result = func(*args, **kwargs)
            clock_ms += 23  # Returning to the event loop is outside the measured stages.
            return result

        def observe_telemetry_numeric(self, metric, value, *, now_s):
            measured.append((metric, value, now_s))

    monkeypatch.setattr(time, "perf_counter_ns", lambda: clock_ms * 1_000_000)
    monkeypatch.setattr(ort_backend_mod, "prepare_onnx_input", prepare_frame)
    monkeypatch.setattr(backend._session, "run", infer)
    runtime = VisionDetectRuntime(
        {"model_id": "constant.detector", "confidence_threshold": 1.0,
         "emit_mode": "filter", "inference_interval_seconds": 30},
        dependencies,
    )
    packet = Packet.create(stream_id="test", artifacts={
        "main": Artifact(name="main", data=np.zeros((8, 8, 3), dtype=np.uint8), mime_type="image/raw"),
    })

    async def scenario():
        assert await runtime.process_packet(packet, Context()) == []  # No accepted boxes.
        assert await runtime.process_packet(packet, Context()) == []  # Interval skipped.

    asyncio.run(scenario())
    expected = {"vision.detect.wait_ms": 7, "vision.detect.preparation_ms": 3, "vision.detect.inference_ms": 11}
    assert len(measured) == len(expected)
    assert {metric: value for metric, value, _ in measured} == expected
    assert len({timestamp for _, _, timestamp in measured}) == 1
    operators = OperatorRegistry()
    register_vision_pipeline_operators(operators)
    metrics = operators.get("vision.detect").definition.telemetry_metrics
    assert {m.id for m in metrics if m.unit == "ms" and m.maximum > 1} == expected.keys()


@pytest.fixture
def detector_manifest(tmp_path, monkeypatch):
    monkeypatch.setenv("TOPOSYNC_VISION_ONNXRUNTIME_PROVIDERS", "CPUExecutionProvider")
    path = _write_constant_detection_model(tmp_path / "detector.onnx")
    return ModelManifest.model_validate_json(_write_manifest(tmp_path / "detector.json", path).read_text())


def _sessions(manifest):
    return [
        item for item in ort_backend_mod.loaded_model_observations()
        if item["artifact_path"] == str(manifest.resolve_artifact_path())
        and item["model_id"] == manifest.model_id
    ]


def test_concurrent_detection_operators_share_one_session_until_last_release(detector_manifest, monkeypatch):
    import gc
    import weakref
    from concurrent.futures import ThreadPoolExecutor

    import onnx

    ort = ort_backend_mod._import_onnxruntime()
    create = ort.InferenceSession
    created = []
    monkeypatch.setattr(onnx, "load", lambda *a, **kw: pytest.fail("reparsed inline weights"))

    def load(*args, **kwargs):
        session = create(*args, **kwargs)
        created.append(weakref.ref(session))
        return session

    monkeypatch.setattr(ort, "InferenceSession", load)
    with ThreadPoolExecutor(max_workers=8) as pool:
        detectors = list(pool.map(ort_backend_mod.build_detector_backend, [detector_manifest] * 32))
    assert len(created) == 1
    assert len(set(detectors)) == 32
    assert all(item._session is created[0]() for item in detectors)
    for count in (32, 16, 14, 8, 4, 1):
        del detectors[count:]
        observation, = _sessions(detector_manifest)
        assert observation["consumer_count"] == count
    detectors.clear()
    gc.collect()
    assert not _sessions(detector_manifest)
    assert created[0]() is None


def test_detector_session_shares_weights_but_not_label_maps_or_filters(detector_manifest):
    alias = detector_manifest.model_copy(deep=True)
    alias.model_id = "custom.alias"
    alias.classes.labels = ["vehicle"]
    first = OnnxRuntimeDetectorBackend(detector_manifest)
    second = OnnxRuntimeDetectorBackend(alias)
    assert first._session is second._session
    frame = np.zeros((4, 4, 3), dtype=np.uint8)
    assert first.detect(frame, categories={"person"})[0].label == "person"
    assert second.detect(frame, categories={"person"}) == []
    assert second.detect(frame)[0].label == "vehicle"
    assert first.detect(frame, categories={"vehicle"}) == []
    a, = _sessions(detector_manifest)
    b, = _sessions(alias)
    assert a["session_id"] == b["session_id"]
    assert a["consumer_count"] == b["consumer_count"] == 1


def test_replaced_weights_and_changed_provider_order_do_not_reuse_session(detector_manifest, monkeypatch):
    import os

    ort = ort_backend_mod._import_onnxruntime()
    create = ort.InferenceSession
    providers = ["first", "second"]
    monkeypatch.setattr(ort_backend_mod, "resolve_onnxruntime_execution_providers", lambda: providers.copy())
    monkeypatch.setattr(ort, "InferenceSession", lambda path, sess_options, providers: create(
        path, sess_options=sess_options, providers=["CPUExecutionProvider"],
    ))
    first = OnnxRuntimeDetectorBackend(detector_manifest)
    providers.reverse()
    second = OnnxRuntimeDetectorBackend(detector_manifest)
    assert second._session is not first._session
    path = detector_manifest.resolve_artifact_path()
    replacement = _write_constant_detection_model(path.with_suffix(".new.onnx"))
    os.utime(replacement, ns=(path.stat().st_atime_ns, path.stat().st_mtime_ns))
    replacement.replace(path)
    third = OnnxRuntimeDetectorBackend(detector_manifest)
    assert third._session is not second._session
    assert OnnxRuntimeDetectorBackend(detector_manifest)._session is third._session
    assert len(_sessions(detector_manifest)) == 3


def test_failed_initialization_cannot_pin_a_later_session(detector_manifest, monkeypatch):
    import gc
    import weakref

    def fail(*args, **kwargs):
        raise RuntimeError("failed to load")

    with monkeypatch.context() as patch:
        patch.setattr(ort_backend_mod._import_onnxruntime(), "InferenceSession", fail)
        with pytest.raises(RuntimeError, match="failed to load") as failed:
            OnnxRuntimeDetectorBackend(detector_manifest)
    assert not _sessions(detector_manifest)
    recovered = OnnxRuntimeDetectorBackend(detector_manifest)
    session = weakref.ref(recovered._session)
    del recovered
    gc.collect()
    assert failed.value.__traceback__ is not None
    assert session() is None


def test_only_inference_on_the_same_session_waits_and_reports_contention(detector_manifest, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace

    first = OnnxRuntimeDetectorBackend(detector_manifest)
    second = OnnxRuntimeDetectorBackend(detector_manifest)
    path = _write_constant_detection_model(detector_manifest.resolve_artifact_path().with_name("other.onnx"))
    independent = OnnxRuntimeDetectorBackend(detector_manifest.model_copy(update={"artifact_path": str(path)}))
    frame = np.zeros((4, 4, 3), dtype=np.uint8)
    entered, waiting, release = threading.Event(), threading.Event(), threading.Event()
    native_run = first._session.run
    timings = {"wait_ms": 3.0}
    clock = 0
    calls = 0

    def now():
        nonlocal calls
        calls += 1
        if calls == 2:  # The second detector has finished preparing its own tensor.
            waiting.set()
        return clock

    def run(*args):
        nonlocal clock
        if not entered.is_set():
            entered.set()
            assert release.wait(5)
            clock += 10_000_000
        else:
            assert release.is_set()
            clock += 4_000_000
        return native_run(*args)

    monkeypatch.setattr(ort_backend_mod, "time", SimpleNamespace(perf_counter_ns=now))
    monkeypatch.setattr(first._session, "run", run)
    with ThreadPoolExecutor(max_workers=3) as pool:
        pending = pool.submit(first.detect, frame)
        try:
            assert entered.wait(5)
            other = pool.submit(second.detect, frame, timings=timings)
            assert waiting.wait(5)
            assert pool.submit(independent.detect, frame).result(timeout=5)
            assert not other.done()
        finally:
            release.set()
        assert pending.result() == other.result()
    assert timings == {"wait_ms": 13.0, "preparation_ms": 0.0, "inference_ms": 4.0}


@pytest.mark.parametrize("as_attribute", [False, True])
def test_replacing_external_weights_invalidates_detector_session(detector_manifest, as_attribute):
    import onnx
    from onnx import helper, numpy_helper

    model_path = detector_manifest.resolve_artifact_path()
    model = onnx.load(model_path)
    boxes = np.array([[[0.1, 0.2, 0.4, 0.8, 0.95, 0.0]]], dtype=np.float32)
    weights = numpy_helper.from_array(boxes, name="weights")
    if as_attribute:
        model.graph.node[0].CopyFrom(helper.make_node("Constant", [], ["boxes"], value=weights))
    else:
        model.graph.initializer.append(weights)
        model.graph.node[0].CopyFrom(helper.make_node("Identity", ["weights"], ["boxes"]))
    external = model_path.with_suffix(".data")
    onnx.save(model, model_path, save_as_external_data=True, all_tensors_to_one_file=True,
              location=external.name, size_threshold=0, convert_attribute=as_attribute)
    if as_attribute:
        # Split the required location field across two inspection blocks.
        saved = onnx.load(model_path, load_external_data=False)
        saved.producer_name = "x" * (1024 * 1024)
        excess = saved.SerializeToString().index(b"location") - (1024 * 1024 - 3)
        saved.producer_name = saved.producer_name[:-excess]
        model_path.write_bytes(saved.SerializeToString())
        assert model_path.read_bytes().index(b"location") == 1024 * 1024 - 3
    original = OnnxRuntimeDetectorBackend(detector_manifest)
    assert OnnxRuntimeDetectorBackend(detector_manifest)._session is original._session
    frame = np.zeros((4, 4, 3), dtype=np.uint8)
    assert original.detect(frame)[0].score == pytest.approx(0.95)
    boxes[0, 0, 4] = 0.65
    replacement = external.with_suffix(".new")
    replacement.write_bytes(boxes.tobytes())
    replacement.replace(external)
    updated = OnnxRuntimeDetectorBackend(detector_manifest)
    assert updated._session is not original._session
    assert updated.detect(frame)[0].score == pytest.approx(0.65)
