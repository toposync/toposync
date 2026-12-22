"""Category contracts across detection manifests, automatic plans and camera recipes."""

import asyncio

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from toposync.runtime.services import ServiceRegistry
from toposync_ext_cameras import plugin
from toposync_ext_cameras.area_events import AreaOccurrenceConfig
from toposync_ext_cameras.automatic import ObservationCondition, register_automatic_planner
from toposync_ext_cameras.observation_categories import DEFAULT_OBSERVATION_MODEL_ID
from toposync_ext_cameras.pipelines.frame_occurrence import FrameOccurrenceConfig
from toposync_ext_cameras.pipelines.region_occurrence import RegionOccurrenceConfig
from toposync_ext_vision import automatic
from toposync_ext_vision.registry.manifests import ModelClassesSpec, ModelRegistry, build_default_model_registry
from toposync_ext_vision.registry.recommendations import build_task_model_catalog


@pytest.mark.parametrize("config", [AreaOccurrenceConfig, FrameOccurrenceConfig, RegionOccurrenceConfig, ObservationCondition])
def test_all_observation_adapters_preserve_detector_labels(config):
    assert config(categories=[" Bicycle ", "backpack", "bicycle"]).categories == ["bicycle", "backpack"]
    for invalid in ["", "   ", "a\nb", "\u202ecar", "x" * 65, 2, b"car"]:
        with pytest.raises(ValidationError):
            config(categories=[invalid])
    if config is not ObservationCondition:
        assert config(categories=[]).categories == []


def test_detector_manifest_drives_visit_choices_and_server_catalog(monkeypatch):
    detector = build_default_model_registry().resolve_detector_manifest(DEFAULT_OBSERVATION_MODEL_ID)
    custom = detector.model_copy(update={
        "model_id": "custom", "classes": ModelClassesSpec(labels=["Box", "red parcel"]),
    })
    no_labels = detector.model_copy(update={"model_id": "unknown_classes", "classes": ModelClassesSpec()})
    registry = ModelRegistry([detector, custom, no_labels])
    monkeypatch.setattr(automatic, "build_default_model_registry", lambda: registry)
    services = ServiceRegistry()
    automatic.register_automatic_capabilities(services)
    catalog = asyncio.run(services.call("automatic.catalog.vision"))
    choices = {entry["id"]: {option["value"]: option["title"] for option in entry["fields"][0]["choices"]}
               for entry in catalog}
    for capability in ("vision.presence", "vision.entry", "vision.dwell"):
        assert list(choices[capability]) == detector.classes.resolved_labels()
        assert choices[capability]["bicycle"]["pt-BR"] == "Bicicletas"
        assert choices[capability]["backpack"]["pt-BR"] == "backpack"
    assert "backpack" not in choices["vision.stationary"]
    assert set(choices["vision.recognition"]) == {"person", "dog", "cat"}
    assert list(choices["vision.pose"]) == ["person"]
    server_catalog = build_task_model_catalog(task="detection", model_registry=registry)
    for item in server_catalog["items"]:
        assert item["classes"]["labels"] == asyncio.run(services.call(
            "vision.detector.categories", model_id=item["model_id"]))
    assert asyncio.run(services.call("vision.detector.categories", model_id="missing")) is None
    assert asyncio.run(services.call("vision.detector.categories", model_id="unknown_classes")) == []
    assert asyncio.run(services.call("vision.detector.categories", model_id="custom")) == ["box", "red parcel"]


@pytest.mark.parametrize("capability", ["vision.presence", "vision.entry", "vision.dwell"])
def test_planner_rejects_category_unsupported_by_the_selected_model(capability):
    from test_automatic_observations import configuration, intent

    services = ServiceRegistry()
    register_automatic_planner(services)
    services.register("vision.detector.categories", lambda *, model_id: {"custom": ["box"], "empty": []}[model_id])

    def plan(model, label):
        observation = intent(capability, kind="physical_area", model_id=model, categories=[label])
        return asyncio.run(services.call("automatic.plan.camera_observation", intent=observation, configuration=configuration()))

    valid = plan("custom", "box")
    assert "graph" in valid
    assert plan("custom", "person")["reason"] == "category_not_supported"
    assert plan("empty", "person")["reason"] == "category_not_supported"


def test_area_recipe_validates_the_effective_server_and_requires_its_catalog(monkeypatch):
    classes = {"labels": ["box"]}
    checked = []

    async def server_status(store, *, processing_server_id):
        checked.append(processing_server_id)
        return {"vision": {"task_catalogs": {"detection": {"items": [
            {"model_id": "other", "availability": "available", "classes": {"labels": ["person"]}},
            {"model_id": "chosen", "availability": "available", "classes": classes},
        ]}}}}

    monkeypatch.setattr(plugin, "_collect_camera_preset_processing_status", server_status)

    def prepare(labels):
        asyncio.run(plugin._ensure_camera_preset_detection_model_ready(
            None, processing_server_id="remote", model_id="chosen", area_categories=labels))

    prepare(["box"])
    with pytest.raises(HTTPException) as rejected:
        prepare(["person"])
    assert rejected.value.status_code == 422
    classes.clear()
    with pytest.raises(HTTPException) as unavailable:
        prepare(["box"])
    assert unavailable.value.status_code == 409
    prepare(None)  # Recipes without an area selection still use their own detector constraints.
    assert checked == ["remote"] * 4
