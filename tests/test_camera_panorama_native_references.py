"""Explicit bounded preparation; simulated tests do not approve hardware."""
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import numpy as np
from fastapi import HTTPException

from toposync_ext_cameras.panorama import PanoramaService


@asynccontextmanager
async def hold(*args, **kwargs):
    yield


def environment(tmp_path):
    service = object.__new__(PanoramaService)
    service.root = tmp_path / "panorama"
    binding = {"id": "a" * 32, "revision": 1, "geometry": {"model_digest": "model-1"},
               "source_identity": {"source": "main"}}
    body = SimpleNamespace(preparation_id="b" * 32, source_id="main", artifact_id=binding["id"], revision=1)
    sources = SimpleNamespace(_authorize=lambda *args, **kwargs: None,
                              _context=AsyncMock(return_value=({}, {}, {})))
    service.app = SimpleNamespace(state=SimpleNamespace(camera_source_panorama=sources))
    service._source_artifact = lambda *args, **kwargs: (binding, {})
    service.reference_coordinator = SimpleNamespace(hold=hold)
    service.reference_localizer = AsyncMock(return_value=None)
    service.services = None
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
@pytest.mark.parametrize("mode", ["direct", "approach", "current", "recall", "changed", "binding_failed", "preset_changed", "arrival_failed", "lost_view", "ambiguous"])
async def test_shared_approach_revalidates_before_dispatch_and_preserves_raw_recall(tmp_path, monkeypatch, mode):
    from copy import deepcopy
    from toposync_ext_cameras.panorama_capture import PanoramaCaptureError
    import toposync_ext_cameras.panorama_navigation as navigation
    service, binding, body, _ = environment(tmp_path)
    reference = {"id": body.preparation_id, "revision": 2, "ray": [0, 1, 0],
                 "destination": {"kind": "preset", "preserve_zoom": True}}
    service.native_references = Mock(side_effect=[deepcopy([reference]), [] if mode == "changed" else deepcopy([reference])])
    service.invalidate_native_reference = Mock()
    direct = Mock(return_value=reference if mode not in {"approach", "current", "lost_view"} else None)
    intermediate = Mock(return_value=reference if mode in {"approach", "lost_view"} else None)
    monkeypatch.setattr(navigation, "select_direct_native_reference", direct)
    monkeypatch.setattr(navigation, "select_native_reference", intermediate)
    camera = SimpleNamespace(bind_reference_destination=AsyncMock())
    navigator = SimpleNamespace(scanner=SimpleNamespace(checkpoint={}),
                                localizer=SimpleNamespace(model_digest="model"), locate=AsyncMock(return_value={}),
                                approach_reference=AsyncMock(return_value={"state": "observed"}))
    if mode == "binding_failed":
        camera.bind_reference_destination.side_effect = PanoramaCaptureError("return_binding_changed")
    if mode == "preset_changed":
        camera.bind_reference_destination.side_effect = PanoramaCaptureError("return_preset_changed")
    if mode == "arrival_failed":
        navigator.approach_reference.side_effect = PanoramaCaptureError("visual_native_reference_unconfirmed")
    if mode in {"lost_view", "ambiguous"}:
        navigator.locate.side_effect = PanoramaCaptureError("panorama_frame_not_recent" if mode == "lost_view"
                                                           else "panorama_visual_localization_ambiguous")
    operation = service.approach_prepared_reference(None, "camera", "main", binding, camera, navigator, [0, 0, 1],
        **({"point_id": body.preparation_id, "point_revision": 2} if mode == "recall" else {}))
    if mode in {"changed", "binding_failed", "preset_changed", "arrival_failed", "ambiguous"}:
        with pytest.raises(HTTPException if mode == "changed" else PanoramaCaptureError):
            await operation
    else:
        result = await operation
        assert result == (None if mode == "current" else {"state": "observed"})
    if mode in {"current", "changed", "binding_failed", "preset_changed", "ambiguous"}:
        navigator.approach_reference.assert_not_awaited()
    else:
        purpose = "approach" if mode == "lost_view" else mode if mode in {"approach", "recall"} else "destination"
        navigator.approach_reference.assert_awaited_once_with(reference["destination"],
            reference["ray"] if purpose != "destination" else [0, 0, 1], purpose=purpose)
    decision = navigator.scanner.checkpoint["navigation_native_selections"][-1]
    if mode == "lost_view":
        assert intermediate.call_args.args[1] is None
    assert decision["candidates"] == 1
    if mode == "current":
        assert decision["reason"] == "no_advantageous_reference"
    if mode == "recall":
        assert decision["reason"] == "explicit_preset_recall"
        navigator.locate.assert_not_awaited()
        direct.assert_not_called()
    if mode in {"arrival_failed", "preset_changed"}:
        service.invalidate_native_reference.assert_called_once_with(reference,
            "visual_native_reference_unconfirmed" if mode == "arrival_failed" else "return_preset_changed")
    else:
        service.invalidate_native_reference.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["nearby", "none", "unknown", "explicit"])
async def test_prepared_approach_filters_zoom_before_ranking(tmp_path, monkeypatch, case):
    from toposync_ext_cameras import panorama_navigation
    from toposync_ext_cameras.panorama_capture import PanoramaCamera, PanoramaCaptureError

    service, binding, body, _ = environment(tmp_path)
    state = dict(source="Reolink.GetZoomFocus", minimum=1000., maximum=6000., channel=0, position=3936.)
    incompatible = dict(id=body.preparation_id, revision=2, ray=[0, 0, 1],
                        destination=dict(kind="preset", preserve_zoom=True, optical_state=dict(state, position=6000.)))
    near = dict(incompatible, id="c"*32, destination=dict(incompatible["destination"],
                                                        optical_state=dict(state, position=3904.)))
    references = [incompatible] if case == "none" else [incompatible, near]
    service.prepared_references = AsyncMock(return_value=references)
    service.visit_reference = AsyncMock()
    camera = object.__new__(PanoramaCamera)
    camera._guard = AsyncMock()
    camera._return_optical_state = AsyncMock(return_value=state)
    if case == "unknown":
        camera._return_optical_state.side_effect = PanoramaCaptureError("return_optical_state_unavailable")
    navigator = SimpleNamespace(scanner=SimpleNamespace(checkpoint={}), localizer=object(), locate=AsyncMock(return_value={}))
    planner = Mock(return_value=(near, near["ray"], "approach"))
    monkeypatch.setattr(panorama_navigation, "plan_native_approach", planner)
    operation = service.approach_prepared_reference(
        None, "camera", "main", binding, camera, navigator, [0, 0, 1],
        **({"point_id": body.preparation_id, "point_revision": 2} if case == "explicit" else {}))
    if case == "unknown":
        with pytest.raises(PanoramaCaptureError, match="return_optical_state_unavailable"):
            await operation
    else:
        await operation
    if case == "explicit":
        camera._return_optical_state.assert_not_awaited()
        planner.assert_not_called()
        assert service.visit_reference.await_args.args[2] == incompatible
        return
    camera._return_optical_state.assert_awaited_once()
    if case == "nearby":
        assert planner.call_args.args[3] == [near]
        assert service.visit_reference.await_args.args[2] == near
    else:
        planner.assert_not_called()
        service.visit_reference.assert_not_awaited()
    if case != "unknown":
        assert navigator.scanner.checkpoint["navigation_native_selections"][-1]["incompatible_optics"] == 1
