from __future__ import annotations

from pathlib import Path

from toposync_ext_vision.registry import (
    ModelManifest,
    ModelRegistry,
    build_default_model_registry,
    get_default_model_install_manager,
)
from toposync_ext_vision.registry.recommendations import (
    build_task_model_catalog,
    list_official_detection_shortlist,
    recommend_detection_models,
)


def _bind_detection_artifacts_to_missing_paths(registry, *, root: Path) -> None:
    for manifest in registry.list_manifests(task="detection"):
        manifest.artifact_path = str((root / f"{manifest.model_id}.onnx").resolve())


def test_builtin_detection_shortlist_recommends_rfdetr_medium() -> None:
    registry = build_default_model_registry()
    shortlist = list_official_detection_shortlist(model_registry=registry)
    assert [item["model_id"] for item in shortlist] == [
        "rfdetr_det_medium",
        "rfdetr_det_small",
        "rfdetr_det_nano",
        "rtmdet_det_tiny",
        "rtmdet_det_small",
        "rtmdet_det_medium",
    ]
    assert shortlist[0]["badge_ids"] == ["recommended", "best_quality"]


def test_builtin_rtmdet_families_remain_guided_upload_until_future_auto_download_family() -> None:
    registry = build_default_model_registry()
    for model_id in (
        "rtmdet_det_tiny",
        "rtmdet_det_small",
        "rtmdet_det_medium",
        "rtmdet_ins_tiny",
        "rtmdet_ins_small",
        "rtmdet_ins_medium",
    ):
        manifest = registry.get_manifest(model_id)
        assert manifest is not None
        assert manifest.acquisition.mode == "guided_upload"
        assert manifest.acquisition.artifact_source == "checkpoint_export_required"
        if model_id.startswith("rtmdet_det_"):
            assert manifest.acquisition.checkpoint_url.startswith("https://download.openmmlab.com/")
            assert manifest.acquisition.config_url.endswith(".py")
            assert manifest.acquisition.metafile_url.endswith("/configs/rtmdet/metafile.yml")
            assert manifest.acquisition.paper_url == "https://arxiv.org/abs/2212.07784"
            assert manifest.acquisition.builder_backend == "container_local"
            assert manifest.acquisition.supported_platforms == ["linux"]
            assert manifest.acquisition.explicit_consent_required is True


def test_builtin_rfdetr_detection_family_uses_assisted_local_build_metadata() -> None:
    registry = build_default_model_registry()
    for model_id in (
        "rfdetr_det_nano",
        "rfdetr_det_small",
        "rfdetr_det_medium",
    ):
        manifest = registry.get_manifest(model_id)
        assert manifest is not None
        assert manifest.acquisition.mode == "local_build_assisted"
        assert manifest.acquisition.artifact_source == "checkpoint_export_required"
        assert manifest.acquisition.guide_url == "https://github.com/roboflow/rf-detr"
        assert manifest.acquisition.export_guide_url == "https://rfdetr.roboflow.com/learn/export/"
        assert manifest.acquisition.source_url == "https://github.com/roboflow/rf-detr"
        assert manifest.acquisition.checkpoint_url.startswith(
            "https://storage.googleapis.com/rfdetr/"
        )
        assert manifest.acquisition.paper_url == "https://arxiv.org/abs/2511.09554"
        assert manifest.acquisition.builder_backend == "host_python"
        assert manifest.acquisition.supported_platforms == ["linux", "darwin", "windows"]
        assert manifest.acquisition.explicit_consent_required is True


def test_detection_recommendation_prefers_rfdetr_medium_for_small_cpu_hosts(tmp_path: Path) -> None:
    registry = build_default_model_registry()
    _bind_detection_artifacts_to_missing_paths(registry, root=tmp_path)
    recommendation = recommend_detection_models(
        system_info={"cpu": {"count": 4}, "memory": {"total_bytes": 4 * 1024**3}},
        execution_providers=["CPUExecutionProvider"],
        model_registry=registry,
    )
    assert recommendation["profile"] == "cpu_low"
    assert recommendation["items"][0]["model_id"] == "rfdetr_det_medium"
    assert "recommended" in recommendation["items"][0]["badge_ids"]


def test_detection_recommendation_prefers_medium_for_strong_cuda_hosts(tmp_path: Path) -> None:
    registry = build_default_model_registry()
    _bind_detection_artifacts_to_missing_paths(registry, root=tmp_path)
    recommendation = recommend_detection_models(
        system_info={"cpu": {"count": 12}, "memory": {"total_bytes": 32 * 1024**3}},
        execution_providers=["CUDAExecutionProvider", "CPUExecutionProvider"],
        model_registry=registry,
    )
    assert recommendation["profile"] == "cuda_quality"
    assert recommendation["items"][0]["model_id"] == "rfdetr_det_medium"
    assert "recommended" in recommendation["items"][0]["badge_ids"]


def test_future_runtime_manifest_is_listed_without_claiming_runtime_support(tmp_path: Path) -> None:
    artifact_path = tmp_path / "future_detector_edgetpu.tflite"
    artifact_path.write_bytes(b"future-tflite-placeholder")
    registry = ModelRegistry(
        [
            ModelManifest(
                model_id="future.edge.detector",
                display_name="Future Edge Detector",
                task="detection",
                runtime="tflite_edgetpu",
                artifact_format="tflite",
                artifact_path=str(artifact_path),
                input={"dtype": "uint8", "width": 320, "height": 320, "layout": "nhwc"},
                hardware_profiles={"accelerators": ["edge_tpu"]},
                acquisition={
                    "artifact_source": "tflite_compiled",
                    "builder_backend": "edge_tpu_compiler",
                },
            )
        ]
    )

    catalog = build_task_model_catalog(
        task="detection",
        execution_providers=["CPUExecutionProvider"],
        model_registry=registry,
    )

    item = catalog["items"][0]
    assert item["model_id"] == "future.edge.detector"
    assert item["runtime"] == "tflite_edgetpu"
    assert item["artifact_format"] == "tflite"
    assert item["availability"] == "incompatible"
    assert item["availability_reason"] == "backend_unavailable"
    assert item["accelerator_ids"] == ["edge_tpu"]
    assert item["input"]["dtype"] == "uint8"
    assert item["acquisition"]["artifact_source"] == "tflite_compiled"
    assert item["acquisition"]["builder_backend"] == "edge_tpu_compiler"


def test_builtin_rtmdet_catalog_blocks_remote_install_when_redistribution_is_not_allowed(
    monkeypatch,
) -> None:  # noqa: ANN001
    monkeypatch.setenv(
        "TOPOSYNC_VISION_OFFICIAL_MODEL_BASE_URL", "https://models.example.com/toposync/rtmdet"
    )
    registry = build_default_model_registry()
    catalog = build_task_model_catalog(
        task="detection",
        system_info={"cpu": {"count": 8}, "memory": {"total_bytes": 16 * 1024**3}},
        execution_providers=["CPUExecutionProvider"],
        model_registry=registry,
        install_manager=get_default_model_install_manager(),
    )
    item = next(entry for entry in catalog["items"] if entry["model_id"] == "rtmdet_det_small")
    assert item["acquisition_mode"] == "guided_upload"
    assert item["acquisition_supported"] is True
    assert item["acquisition_artifact_source"] == "checkpoint_export_required"
    assert item["acquisition"]["artifact_source"] == "checkpoint_export_required"
    assert item["acquisition"]["guide_url"].endswith("/configs/rtmdet/README.md")
    assert item["acquisition"]["export_guide_url"].startswith("https://mmdeploy.readthedocs.io/")
    assert item["acquisition"]["checkpoint_url"].startswith("https://download.openmmlab.com/")
    assert item["acquisition"]["config_url"].endswith("rtmdet_s_8xb32-300e_coco.py")
    assert item["acquisition"]["metafile_url"].endswith("/configs/rtmdet/metafile.yml")
    assert item["acquisition"]["paper_url"] == "https://arxiv.org/abs/2212.07784"
    assert item["acquisition"]["builder_backend"] == "container_local"
    assert item["acquisition"]["supported_platforms"] == ["linux"]
    assert item["acquisition"]["explicit_consent_required"] is True
    assert "local_build_supported" in item
    assert "local_build_reason" in item
    assert item["install_supported"] is False
    assert item["install_reason"] == "guided_upload_required"


def test_detection_catalog_prefers_actionable_cross_platform_local_builds_when_nothing_is_installed(
    tmp_path: Path,
    monkeypatch,
) -> None:  # noqa: ANN001
    registry = build_default_model_registry()
    _bind_detection_artifacts_to_missing_paths(registry, root=tmp_path)

    def _fake_probe(manifest, **kwargs):  # noqa: ANN001, ARG001
        if str(manifest.model_id).startswith("rfdetr_det_"):
            return {
                "supported": True,
                "reason": "ok",
                "backend": "host_python",
                "container_runtime": "Python 3.11.9",
                "supported_platforms": ["linux", "darwin", "windows"],
            }
        return {
            "supported": False,
            "reason": "platform_unsupported",
            "backend": "container_local",
            "container_runtime": "docker",
            "supported_platforms": ["linux"],
        }

    monkeypatch.setattr("toposync_ext_vision.registry.installer.probe_local_builder", _fake_probe)

    catalog = build_task_model_catalog(
        task="detection",
        system_info={"cpu": {"count": 8}, "memory": {"total_bytes": 16 * 1024**3}},
        execution_providers=["CPUExecutionProvider"],
        model_registry=registry,
        install_manager=get_default_model_install_manager(data_dir=tmp_path),
    )

    assert catalog["profile"] == "cpu_balanced"
    assert catalog["items"][0]["model_id"] == "rfdetr_det_medium"
    assert catalog["items"][0]["local_build_supported"] is True
    assert catalog["items"][0]["acquisition_mode"] == "local_build_assisted"


def test_identity_models_use_existing_catalog_acquisition_and_runtime_inventory(tmp_path):
    from toposync_ext_vision.processing.runtime_backends.catalog import (
        collect_vision_runtime_backends,
    )
    from toposync_ext_vision.registry.installer import VisionModelInstallManager

    registry = build_default_model_registry()
    identifiers = {
        "opencv_yunet_2023mar",
        "opencv_sface_2021dec",
        "open_noodle_pet_small",
    }
    for identifier in identifiers:
        registry.get_manifest(identifier).artifact_path = str(tmp_path / (identifier + ".onnx"))
    backends = collect_vision_runtime_backends()
    assert "embedding" in next(item for item in backends if item["id"] == "onnxruntime")["tasks"]
    assert (
        "face_detection" in next(item for item in backends if item["id"] == "opencv_dnn")["tasks"]
    )
    installer = VisionModelInstallManager(data_dir=tmp_path)
    items = []
    for task in ("embedding", "face_detection"):
        items.extend(
            build_task_model_catalog(
                task=task,
                model_registry=registry,
                runtime_backends=backends,
                execution_providers=["CPUExecutionProvider"],
                install_manager=installer,
            )["items"]
        )
    identity_items = [
        item for item in items
        if any(capability.startswith("identity.") for capability in item["capabilities"])
    ]
    assert {item["model_id"] for item in identity_items} == identifiers
    assert all(item["acquisition_supported"] for item in identity_items)
    assert all(item["acquisition"]["explicit_consent_required"] for item in identity_items)
    assert all(item["license"]["dataset_notes"] for item in identity_items)
    assert not any(Path(item["artifact_path"]).exists() for item in identity_items)
