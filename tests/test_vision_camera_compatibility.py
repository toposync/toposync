"""A partial extension upgrade must not fabricate observation support."""

import asyncio
from importlib.metadata import EntryPoint
from types import SimpleNamespace

import pytest

from test_auth_local import _create_client
from toposync.runtime.services import ServiceRegistry
from toposync_ext_vision import camera_support
from toposync_ext_vision.association import AssociationConflict
from toposync_ext_vision.association_runtime import AssociationRuntime
from toposync_ext_vision.registry.recommendations import detector_categories


@pytest.mark.parametrize("missing", ["observation_categories", "visit_lifecycle", "processing.mapped_detection"])
def test_older_cameras_preserve_generic_vision_but_not_automatic_observations(tmp_path, monkeypatch, missing):
    find = camera_support.find_spec
    monkeypatch.setattr(camera_support, "find_spec",
        lambda name: None if name == f"toposync_ext_cameras.{missing}" else find(name))
    vision = EntryPoint(name="vision", value="toposync_ext_vision.plugin:VisionExtension", group="toposync.extensions")
    with _create_client(tmp_path, monkeypatch, entry_points=[vision]) as client:
        state = client.app.state
        assert state.extensions.is_ready("com.toposync.vision")
        assert state.pipeline_operator_registry.get("vision.detect")
        assert state.pipeline_operator_registry.get("vision.entity_activity") is None
        assert not state.services.has("vision.detector.categories")
        assert not state.services.has("vision.detector.analyze_images")
        assert detector_categories(SimpleNamespace(task="detection")) == []
    source = dict(camera_id="front", source_id="wide", identity_policy="anonymous_continuity",
        coordinate_reference="map", clock_domain="clock", position_error_metres=.1, clock_uncertainty_seconds=.1)
    operator = AssociationRuntime(dict(scope="test", sources=[source], visit_continuity=True),
                                  SimpleNamespace(services=ServiceRegistry()))
    with pytest.raises(AssociationConflict, match="camera_visit_continuity_unavailable"):
        asyncio.run(operator.prepare(None))


def test_broken_camera_dependency_is_not_hidden(monkeypatch):
    def broken(name):
        raise ModuleNotFoundError("unrelated_dependency")

    monkeypatch.setattr(camera_support, "find_spec", broken)
    with pytest.raises(ModuleNotFoundError, match="unrelated_dependency"):
        camera_support.camera_observations_available()
