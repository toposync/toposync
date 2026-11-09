"""Explicit bounded preparation; simulated tests do not approve hardware."""
from contextlib import asynccontextmanager
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import numpy as np
from fastapi import HTTPException

from toposync_ext_cameras.panorama import PanoramaService, PrepareNativeReference


@asynccontextmanager
async def hold(*args, **kwargs):
    yield


def environment(tmp_path):
    service = object.__new__(PanoramaService)
    service.root = tmp_path / "panorama"
    binding = {"id": "a" * 32, "revision": 1, "geometry": {"model_digest": "model-1"},
               "source_identity": {"source": "main"}}
    body = PrepareNativeReference(preparation_id="b" * 32, source_id="main", artifact_id=binding["id"], revision=1)
    sources = SimpleNamespace(_authorize=lambda *args, **kwargs: None,
                              _context=AsyncMock(return_value=({}, {}, {})))
    service.app = SimpleNamespace(state=SimpleNamespace(camera_source_panorama=sources))
    service._source_artifact = lambda *args, **kwargs: (binding, {})
    service.reference_coordinator = SimpleNamespace(hold=hold)
    service.reference_localizer = AsyncMock(return_value=None)
    service.services = None
    service._native_preparations = {}
    service.cancelled = set()
    path = tmp_path / "source-panorama" / "artifacts" / binding["id"] / "native-references" / body.preparation_id / "reference.json"
    service._atomic(path.parents[2] / "artifact.json", {"id": binding["id"], "revision": 1,
                     "camera_id": "camera", "source_id": "main"})
    return service, binding, body, path


@pytest.mark.parametrize("fault", [None, "profile", "source", "disabled", "geometry", "legacy_only"])
def test_navigation_consumes_current_source_catalog_only(tmp_path, fault):
    from copy import deepcopy
    from toposync_ext_cameras.navigation_points import NavigationPointStore
    from toposync_ext_cameras.panorama_points import PanoramaPointsService
    service, binding, body, path = environment(tmp_path)
    source = {"id": "main", "enabled": True, "origin": {"profile_token": "profile"}}
    points = object.__new__(PanoramaPointsService)
    points.store = NavigationPointStore(tmp_path / "points")
    service.app.state.camera_panorama_points = points
    bound = points.point_binding(source, binding)
    state = points.store.snapshot("camera")
    state["points"][body.preparation_id] = {
        "id": body.preparation_id, "revision": 1, "status": "ready", "profile_tokens": ["profile"],
        "resource": {"present": True},
        "destination": {"kind": "preset", "preset_token": "private", "preserve_zoom": True},
        "bindings": {"main": {bound["artifact_id"]: {**bound, "status": "ready",
            "destination": {"kind": "preset", "preset_token": "private", "preserve_zoom": True}, "evidence": {
            "state": "observed", "physical_state": "stopped", "departure_observed": True,
            "return_observed": True, "measurement": {"center_error_pixels": 2},
            "native_rotation_matrix": np.eye(3).tolist()}}}}}
    if fault == "legacy_only":
        service._atomic(path, {"status": "ready", **deepcopy(state["points"][body.preparation_id])})
        state["points"].clear()
    points.store._write(state)
    if fault == "profile":
        source["origin"]["profile_token"] = "changed"
    elif fault == "source":
        source["id"] = "other"
    elif fault == "disabled":
        source["enabled"] = False
    elif fault == "geometry":
        binding["geometry"] = {"model_digest": "changed"}
    references = service.native_references("camera", "main", binding, source=source)
    assert bool(references) == (fault is None)
    if references:
        service.invalidate_native_reference(references[0], "visual_native_reference_unconfirmed")
        assert not service.native_references("camera", "main", binding, source=source)
        assert points.store.snapshot("camera")["points"][body.preparation_id]["revision"] == 2


@pytest.mark.anyio
@pytest.mark.parametrize("generated", [False, True])
async def test_retired_preparation_never_creates_or_modifies_resources(tmp_path, generated):
    service, _, body, path = environment(tmp_path)
    service.camera_factory = lambda **kwargs: pytest.fail("Retired preparation contacted hardware")
    record = {"status": "unverified", "recovery_pending": True}
    service._atomic(path, record)
    with pytest.raises(HTTPException) as denied:
        await service.prepare_native_reference(None, "camera", body,
            **({"generated_job": {"id": "c" * 32}} if generated else {}))
    assert denied.value.status_code == 410
    assert service._read(path) == record
    assert not service._native_preparations


@pytest.mark.parametrize("pending", ["job", "recovery", "applying", "uncertain", "applied"])
def test_navigation_blocks_pending_preparation_or_configuration(tmp_path, pending):
    from toposync_ext_cameras.navigation_points import NavigationPointStore
    from toposync_ext_cameras.panorama_points import PanoramaPointsService
    service, binding, _, _ = environment(tmp_path)
    points = object.__new__(PanoramaPointsService)
    points.store = NavigationPointStore(tmp_path / "points")
    service.app.state.camera_panorama_points = points
    state = points.store.snapshot("camera")
    if pending in {"job", "recovery"}:
        state["jobs"]["job"] = {"status": "running" if pending == "job" else "completed", "items": [],
            "recovery": None if pending == "job" else {"state": "returned", "cleanup_confirmed": False}}
    else:
        state["applications"]["application"] = {"source_id": "other", "status": pending}
    points.store._write(state)
    source = {"id": "main", "enabled": True}
    if pending == "applied":
        assert service.native_references("camera", "main", binding, source=source) == []
    else:
        with pytest.raises(HTTPException) as denied:
            service.native_references("camera", "main", binding, source=source)
        assert denied.value.detail["code"] == "point_preparation_busy"


@pytest.mark.anyio
@pytest.mark.parametrize("state", ["queued", "preparing", "stopping", "abandoned", "foreign"])
async def test_preparation_catalog_tracks_live_ownership_and_hides_device_details(tmp_path, state):
    service, binding, body, path = environment(tmp_path)
    if state not in {"queued", "foreign"}:
        service._atomic(path, {"id": body.preparation_id, "camera_id": "camera", "source_id": "main",
                               "artifact_id": binding["id"], "status": "preparing",
                               "destination": {"preset_token": "private-device-token"}})
    if state != "abandoned":
        service._native_preparations[body.preparation_id] = (
            "other" if state == "foreign" else "camera", body, asyncio.current_task())
    if state == "stopping":
        service.cancelled.add(f"native-{body.preparation_id}")
    result = await service.list_native_references(None, "camera", "main", binding["id"], 1)
    if state == "foreign":
        assert result == {"references": [], "retired": True}
        with pytest.raises(HTTPException):
            await service.stop_native_reference(None, "camera", body)
        assert not service.cancelled
    else:
        row, = result["references"]
        assert row["status"] == ("unverified" if state == "abandoned" else state)
        assert "destination" not in row and "private-device-token" not in str(result)


@pytest.mark.anyio
async def test_dismissing_confirmed_cleanup_never_contacts_camera(tmp_path):
    service, binding, body, path = environment(tmp_path)
    record = {"id": body.preparation_id, "camera_id": "camera", "source_id": "main",
              "artifact_id": binding["id"], "artifact_revision": 1, "status": "unverified", "revision": 1, "cleanup_confirmed": True}
    service._atomic(path, record)
    opened = []
    service.camera_factory = lambda **kwargs: opened.append(kwargs)
    assert (await service.remove_native_reference(None, "camera", body))["status"] == "retired"
    assert not opened and service._read(path) == {**record, "status": "retired", "revision": 2}


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["direct", "approach", "current", "recall", "changed", "binding_failed", "preset_changed", "arrival_failed"])
async def test_shared_approach_revalidates_before_dispatch_and_preserves_raw_recall(tmp_path, monkeypatch, mode):
    from copy import deepcopy
    from toposync_ext_cameras.panorama_capture import PanoramaCaptureError
    import toposync_ext_cameras.panorama_navigation as navigation
    service, binding, body, _ = environment(tmp_path)
    reference = {"id": body.preparation_id, "revision": 2, "ray": [0, 1, 0],
                 "destination": {"kind": "preset", "preserve_zoom": True}}
    service.native_references = Mock(side_effect=[deepcopy([reference]), [] if mode == "changed" else deepcopy([reference])])
    service.invalidate_native_reference = Mock()
    direct = Mock(return_value=reference if mode not in {"approach", "current"} else None)
    intermediate = Mock(return_value=reference if mode == "approach" else None)
    monkeypatch.setattr(navigation, "select_direct_native_reference", direct)
    monkeypatch.setattr(navigation, "select_native_reference", intermediate)
    camera = SimpleNamespace(bind_reference_destination=AsyncMock())
    navigator = SimpleNamespace(localizer=SimpleNamespace(model_digest="model"), locate=AsyncMock(return_value={}),
                                approach_reference=AsyncMock(return_value={"state": "observed"}))
    if mode == "binding_failed":
        camera.bind_reference_destination.side_effect = PanoramaCaptureError("return_binding_changed")
    if mode == "preset_changed":
        camera.bind_reference_destination.side_effect = PanoramaCaptureError("return_preset_changed")
    if mode == "arrival_failed":
        navigator.approach_reference.side_effect = PanoramaCaptureError("visual_native_reference_unconfirmed")
    operation = service.approach_prepared_reference(None, "camera", "main", binding, camera, navigator, [0, 0, 1],
        **({"point_id": body.preparation_id, "point_revision": 2} if mode == "recall" else {}))
    if mode in {"changed", "binding_failed", "preset_changed", "arrival_failed"}:
        with pytest.raises(HTTPException if mode == "changed" else PanoramaCaptureError):
            await operation
    else:
        result = await operation
        assert result == (None if mode == "current" else {"state": "observed"})
    if mode in {"current", "changed", "binding_failed", "preset_changed"}:
        navigator.approach_reference.assert_not_awaited()
    else:
        purpose = mode if mode in {"approach", "recall"} else "destination"
        navigator.approach_reference.assert_awaited_once_with(reference["destination"],
            reference["ray"] if purpose != "destination" else [0, 0, 1], purpose=purpose)
    if mode == "recall":
        navigator.locate.assert_not_awaited()
        direct.assert_not_called()
    if mode in {"arrival_failed", "preset_changed"}:
        service.invalidate_native_reference.assert_called_once_with(reference,
            "visual_native_reference_unconfirmed" if mode == "arrival_failed" else "return_preset_changed")
    else:
        service.invalidate_native_reference.assert_not_called()
