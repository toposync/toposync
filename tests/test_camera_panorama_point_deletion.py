"""Explicit deletion uses the real catalog and simulated, fenced ONVIF services."""

from copy import deepcopy
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient
import pytest

from test_camera_panorama_points_api import ARTIFACT, BASE, POINT, QUERY, draft, environment
from test_camera_ptz_controller import _controller
from toposync_ext_cameras.navigation_points import NavigationPointError, NavigationPointStore
from toposync_ext_cameras.ptz_controller import PtzControlError


def deletion_environment(tmp_path):
    app, service, source, *_ = environment(tmp_path)
    inventory = app.state.camera_onvif_capabilities.inspect.return_value
    calls = []
    failures = set()

    async def call(name, **arguments):
        calls.append((name, arguments))
        presets = inventory["ptz_nodes"][0]["presets"]
        if name == "cameras.control.acquire":
            assert arguments["allow_preemption"] is False
            return {"lease_id": "lease", "fence": 1}
        if name in {"cameras.control.release", "cameras.control.renew"}:
            return {"ok": True}
        if name == "cameras.ptz.list_presets":
            return deepcopy(presets)
        if name == "cameras.ptz.remove_preset":
            token = arguments["preset_token"]
            if token in failures:
                raise RuntimeError("http://secret:password@camera/private")
            present = next((preset for preset in presets if preset["token"] == token), None)
            if present:
                assert present["name"] == arguments["expected_preset_name"]
                presets.remove(present)
            return {"ok": True}
        raise AssertionError(name)

    service.panorama.services = SimpleNamespace(call=AsyncMock(side_effect=call))
    return app, service, calls, failures


def body(catalog, identifiers=None):
    return {**QUERY, "expected_revision": catalog["revision"], "delete_camera_presets": True,
            "point_ids": identifiers if identifiers is not None else [point["id"] for point in catalog["points"]]}


def test_delete_all_external_presets_preserves_panorama_and_other_camera(tmp_path):
    app, service, calls, _ = deletion_environment(tmp_path)
    other = service.store.snapshot("other")
    with TestClient(app) as client:
        catalog = client.get(BASE, params={**QUERY, "refresh": True}).json()
        result = client.post(BASE + "/delete", json=body(catalog))
        assert result.status_code == 200, result.json()
        assert result.json()["catalog"]["points"] == []
        assert len(result.json()["removed_ids"]) == 2
        assert result.json()["failures"] == []
        assert result.json()["catalog"]["inventory"]["nodes"][0]["available_count"] == 2
        assert client.get(BASE, params={**QUERY, "refresh": True}).json()["points"] == []
        assert service.store.snapshot("other") == other
        assert (service.panorama.root.parent / "source-panorama" / "artifacts" / ARTIFACT / "panorama.png").exists()
        assert calls[-1][0] == "cameras.control.release"
        assert {name for name, _ in calls} <= {"cameras.control.acquire", "cameras.control.renew", "cameras.control.release",
                                               "cameras.ptz.remove_preset", "cameras.ptz.list_presets"}


def test_partial_delete_keeps_failed_point_and_retry_only_remaining(tmp_path):
    app, service, calls, failures = deletion_environment(tmp_path)
    failures.add("2")
    with TestClient(app) as client:
        catalog = client.get(BASE, params={**QUERY, "refresh": True}).json()
        result = client.post(BASE + "/delete", json=body(catalog))
        assert result.status_code == 200
        assert "password" not in result.text
        response = result.json()
        assert len(response["removed_ids"]) == len(response["failures"]) == 1
        assert response["catalog"]["points"][0]["reason"] == "point_deletion_unconfirmed"
        failures.clear()
        retry = client.post(BASE + "/delete", json=body(response["catalog"]))
        assert retry.json()["catalog"]["points"] == []
        assert [values["preset_token"] for name, values in calls if name.endswith("remove_preset")] == ["1", "2", "2"]


def test_local_point_deletion_never_calls_camera_and_cleans_shared_drafts(tmp_path):
    app, service, calls, _ = deletion_environment(tmp_path)
    with TestClient(app) as client:
        catalog = client.put(BASE, json=draft()).json()
        state = service.store.snapshot("camera")
        with service.store._lock:
            state["drafts"]["secondary"] = deepcopy(state["drafts"]["main"])
            service.store._write(state)
        catalog = client.get(BASE, params=QUERY).json()
        response = client.post(BASE + "/delete", json=body(catalog))
        assert response.status_code == 200, response.json()
        assert response.json()["catalog"]["points"] == []
        assert all(not value["points"] for value in service.store.snapshot("camera")["drafts"].values())
        assert calls == []


@pytest.mark.parametrize("change,status", [({"delete_camera_presets": False}, 422),
    ({"point_ids": []}, 422), ({"point_ids": [POINT, POINT]}, 422),
    ({"point_ids": ["c" * 32]}, 409), ({"expected_revision": 0}, 409)])
def test_invalid_or_stale_delete_never_dispatches(tmp_path, change, status):
    app, service, calls, _ = deletion_environment(tmp_path)
    with TestClient(app) as client:
        catalog = client.get(BASE, params={**QUERY, "refresh": True}).json()
        response = client.post(BASE + "/delete", json={**body(catalog), **change})
        assert response.status_code == status, response.json()
        assert calls == []
        assert len(service.store.snapshot("camera")["points"]) == 2


def test_permissions_and_busy_control_do_not_start_deletion(tmp_path):
    app, service, calls, _ = deletion_environment(tmp_path)
    with TestClient(app) as client:
        catalog = client.get(BASE, params={**QUERY, "refresh": True}).json()
        denied = client.post(BASE + "/delete", json=body(catalog), headers={"x-deny": "core:settings:write"})
        assert denied.status_code == 403 and calls == []
        service.panorama.services.call.side_effect = RuntimeError("busy")
        busy = client.post(BASE + "/delete", json=body(catalog))
        assert busy.status_code == 409
        assert service.store.snapshot("camera")["revision"] == catalog["revision"]


def test_interrupted_intent_survives_restart_and_cannot_be_prepared(tmp_path):
    app, service, calls, _ = deletion_environment(tmp_path)
    with TestClient(app) as client:
        catalog = client.get(BASE, params={**QUERY, "refresh": True}).json()
        ids = [point["id"] for point in catalog["points"]]
        service.store.begin_deletion("camera", ids, expected_revision=catalog["revision"])
        state = service.store.snapshot("camera")
        with pytest.raises(NavigationPointError):
            service.store.create_job("camera", "main", expected_revision=state["revision"],
                idempotency_key="blocked", kind="recognize", point_ids=ids,
                binding={"artifact_id": ARTIFACT, "artifact_revision": 1, "geometry": {"key": "value"},
                         "source_identity": {"source_id": "main", "profile_token": "profile"}})
        current = client.get(BASE, params=QUERY).json()
        assert all(point["reason"] == "point_deletion_pending" for point in current["points"])
        assert client.post(BASE + "/delete", json=body(current)).json()["catalog"]["points"] == []


def test_lost_readback_keeps_point_until_retry_after_restart_without_deleting_twice(tmp_path):
    app, service, calls, _ = deletion_environment(tmp_path)
    original = service.panorama.services.call.side_effect
    first = True

    async def lose_readback(name, **arguments):
        nonlocal first
        if name == "cameras.ptz.list_presets" and first:
            first = False
            raise ConnectionError("lost readback")
        return await original(name, **arguments)

    service.panorama.services.call.side_effect = lose_readback
    with TestClient(app) as client:
        catalog = client.get(BASE, params={**QUERY, "refresh": True}).json()
        identifier = catalog["points"][0]["id"]
        partial = client.post(BASE + "/delete", json=body(catalog, [identifier])).json()
        assert partial["removed_ids"] == [] and len(partial["failures"]) == 1
        service.store = NavigationPointStore(service.store.root)
        current = client.get(BASE, params=QUERY).json()
        retry = client.post(BASE + "/delete", json=body(current, [identifier])).json()
        assert retry["removed_ids"] == [identifier]
        assert sum(name.endswith("remove_preset") for name, _ in calls) == 1


def test_positive_acknowledgement_without_absence_is_not_success(tmp_path):
    app, service, calls, _ = deletion_environment(tmp_path)
    original = service.panorama.services.call.side_effect

    async def false_acknowledgement(name, **arguments):
        return {"ok": True} if name == "cameras.ptz.remove_preset" else await original(name, **arguments)

    service.panorama.services.call.side_effect = false_acknowledgement
    with TestClient(app) as client:
        catalog = client.get(BASE, params={**QUERY, "refresh": True}).json()
        response = client.post(BASE + "/delete", json=body(catalog)).json()
        assert response["removed_ids"] == [] and len(response["failures"]) == 2
        assert len(response["catalog"]["points"]) == 2


def test_active_preparation_blocks_deletion_and_old_job_cannot_resurrect_deleted_point(tmp_path):
    app, service, calls, _ = deletion_environment(tmp_path)
    with TestClient(app) as client:
        catalog = client.put(BASE, json=draft()).json()
        state = service.store.snapshot("camera")
        job = service.store.create_job("camera", "main", expected_revision=state["revision"], idempotency_key="job",
            kind="prepare", binding=state["drafts"]["main"]["binding"], point_ids=[POINT])
        catalog = client.get(BASE, params=QUERY).json()
        assert client.post(BASE + "/delete", json=body(catalog)).status_code == 409
        assert calls == []
        service.store.update_item("camera", job["id"], POINT, expected_revision=job["revision"], status="failed", phase="failed")
        job = service.get_job("camera", job["id"])
        service.store.update_job("camera", job["id"], expected_revision=job["revision"], status="partial", phase="complete", physical_state="stopped")
        catalog = client.get(BASE, params=QUERY).json()
        response = client.post(BASE + "/delete", json=body(catalog)).json()
        assert response["catalog"]["points"] == []
        assert response["catalog"]["jobs"][0]["can_resume"] is False
        assert response["catalog"]["jobs"][0]["items"][0]["status"] == "removed"


def test_deletion_reservation_cannot_preempt_manual_or_automatic_owner(tmp_path):
    asyncio.run(deletion_reservation_cannot_preempt(tmp_path))


async def deletion_reservation_cannot_preempt(tmp_path):
    controller, transport, _ = _controller(tmp_path)
    try:
        for owner_kind in ("manual", "automation"):
            lease = await controller.acquire(camera_id="camera", owner_kind=owner_kind, owner_id="existing",
                                             automation_tracking_disabled_confirmed=True)
            with pytest.raises(PtzControlError, match="busy"):
                await controller.acquire(camera_id="camera", owner_kind="manual", owner_id="deletion", allow_preemption=False)
            await controller.release(lease_id=lease["lease_id"], fence=lease["fence"])
        assert transport.calls == []
    finally:
        await controller.shutdown()
