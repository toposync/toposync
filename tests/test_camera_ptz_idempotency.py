from __future__ import annotations

import asyncio
from importlib.metadata import EntryPoint
from pathlib import Path

from fastapi import HTTPException
from fastapi.testclient import TestClient
import pytest

from toposync.app import create_app
from toposync.runtime.config_store import AppConfig, AppSettings
import toposync.extensions.manager as ext_manager_mod


def _create_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("TOPOSYNC_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("TOPOSYNC_NO_FRONTEND", "1")
    monkeypatch.setenv("TOPOSYNC_AUTH_MODE", "bypass")

    def _entry_points(_group: str):
        return [
            EntryPoint(
                name="cameras",
                value="toposync_ext_cameras.plugin:CamerasExtension",
                group="toposync.extensions",
            ),
        ]

    monkeypatch.setattr(ext_manager_mod, "_iter_entry_points", _entry_points)
    return TestClient(create_app())


def _configure_camera(client: TestClient) -> None:
    client.portal.call(
        client.app.state.config_store.save_config,
        AppConfig(
            settings=AppSettings(
                extensions={
                    "com.toposync.cameras": {
                        "devices": [
                            {
                                "id": "cam1",
                                "name": "Camera 1",
                                "kind": "camera",
                                "control": {"type": "onvif"},
                                "onvif": {
                                    "xaddr": "192.168.0.10",
                                    "username": "camera-user",
                                    "password": "camera-pass",
                                    "media_xaddr": "http://192.168.0.10/onvif/media_service",
                                    "ptz_xaddr": "http://192.168.0.10/onvif/ptz_service",
                                },
                                "sources": [
                                    {
                                        "id": "zoom",
                                        "kind": "video",
                                        "is_default": True,
                                        "origin": {
                                            "type": "onvif_profile",
                                            "profile_token": "ptz-token",
                                            "rtsp_url": "rtsp://ingest.local/front",
                                            "has_ptz": True,
                                        },
                                    }
                                ],
                            }
                        ]
                    }
                }
            )
        ),
    )


def test_retry_after_cancelled_status_waits_outside_stop_lock(tmp_path, monkeypatch):
    import threading
    from toposync_ext_cameras.onvif import client as onvif

    release = threading.Event()
    calls = []

    with _create_client(tmp_path, monkeypatch) as client:
        _configure_camera(client)

        async def scenario():
            entered = asyncio.Event()
            loop = asyncio.get_running_loop()

            def send(*, soap_action, **kwargs):
                assert soap_action.endswith("/GetStatus")
                calls.append("status")
                first = len(calls) == 1
                if first:
                    loop.call_soon_threadsafe(entered.set)
                    assert release.wait(5)
                motion = "MOVING" if first else "IDLE"
                return (f'<s:Envelope xmlns:s="{onvif.SOAP12_NS}" xmlns:p="{onvif.PTZ_NS}" xmlns:tt="{onvif.TT_NS}">'
                        '<s:Body><p:GetStatusResponse><p:PTZStatus>'
                        f'<tt:MoveStatus><tt:PanTilt>{motion}</tt:PanTilt></tt:MoveStatus>'
                        '</p:PTZStatus></p:GetStatusResponse></s:Body></s:Envelope>').encode()

            async def stop(*args, **kwargs):
                calls.append("stop")

            monkeypatch.setattr(onvif, "_http_post_soap_sync", send)
            monkeypatch.setattr(onvif.OnvifClient, "stop", stop)
            services = client.app.state.services
            controller = client.app.state.camera_ptz_controller
            source = dict(camera_id="cam1", camera_source_id="zoom")
            first = asyncio.create_task(services.call("cameras.ptz.get_status", **source))
            try:
                await asyncio.wait_for(entered.wait(), timeout=2)
                first.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await first
                # A second caller expiring cannot cancel the socket's completion signal.
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(services.call("cameras.ptz.get_status", **source), timeout=.05)
                retry = asyncio.create_task(services.call("cameras.ptz.get_status", **source))
                done, _ = await asyncio.wait([retry], timeout=.05)
                if done:
                    await retry
                assert not done
                await asyncio.wait_for(controller._execute_command(**source, command={"kind": "stop"}), timeout=1)
                assert calls == ["status", "stop"]
            finally:
                release.set()
            fresh = await asyncio.wait_for(retry, timeout=2)
            assert fresh["move_status"] == "IDLE"
            assert calls == ["status", "stop", "status"]

        client.portal.call(scenario)


def test_preparation_inventory_preserves_onvif_coordinate_spaces(tmp_path, monkeypatch):
    from dataclasses import asdict
    from toposync_ext_cameras.onvif import OnvifPtzPreset

    preset = OnvifPtzPreset(token="4", name="Saved point", pan=.2, tilt=-.3, zoom=.4,
        pan_tilt_space="http://www.onvif.org/ver10/tptz/PanTiltSpaces/PositionGenericSpace",
        zoom_space="http://www.onvif.org/ver10/tptz/ZoomSpaces/PositionGenericSpace")

    class FakeOnvifClient:
        def __init__(self, **kwargs):
            pass

        async def get_ptz_presets(self, *args, **kwargs):
            return [preset]

    monkeypatch.setattr("toposync_ext_cameras.plugin.OnvifClient", FakeOnvifClient)
    with _create_client(tmp_path, monkeypatch) as client:
        _configure_camera(client)

        async def scenario():
            inventory = await client.app.state.services.call("cameras.ptz.list_presets",
                camera_id="cam1", camera_source_id="zoom")
            assert inventory == [asdict(preset)]

        client.portal.call(scenario)


@pytest.mark.parametrize("reported", [True, False])
def test_status_preserves_reported_coordinate_spaces_through_service_and_http(tmp_path, monkeypatch, reported):
    from toposync_ext_cameras.onvif import OnvifPtzStatus

    pan_space = "urn:camera:pan-position" if reported else ""
    zoom_space = "urn:camera:zoom-position" if reported else ""

    class FakeOnvifClient:
        def __init__(self, **kwargs):
            pass

        async def get_ptz_status(self, *args, **kwargs):
            return OnvifPtzStatus(pan=.25, tilt=-.5, zoom=.1,
                pan_tilt_space=pan_space, zoom_space=zoom_space)

    monkeypatch.setattr("toposync_ext_cameras.plugin.OnvifClient", FakeOnvifClient)
    with _create_client(tmp_path, monkeypatch) as client:
        _configure_camera(client)

        async def read():
            return await client.app.state.services.call("cameras.ptz.get_status",
                camera_id="cam1", camera_source_id="zoom")

        service_status = client.portal.call(read)
        response = client.get("/api/cameras/cameras/cam1/ptz/status", params={"source_id": "zoom"})
        assert response.status_code == 200
        for status in [service_status, response.json()["status"]]:
            assert status["pan_tilt_space"] == pan_space
            assert status["zoom_space"] == zoom_space
            assert (status["pan"], status["tilt"], status["zoom"]) == (.25, -.5, .1)


@pytest.mark.parametrize("phase", ["pending", "active"])
@pytest.mark.parametrize("catalog_change", ["unchanged", "renamed", "removed", "unavailable"])
def test_preset_catalog_invalidates_reused_return_reference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str, catalog_change: str,
) -> None:
    from toposync_ext_cameras.onvif import OnvifError, OnvifPtzPreset, OnvifPtzStatus

    presets = {}
    set_calls = 0
    catalog_unavailable = False

    class FakeOnvifClient:
        def __init__(self, **kwargs):
            pass

        async def get_ptz_presets(self, *args, **kwargs):
            if catalog_unavailable:
                raise OnvifError("catalog unavailable")
            return [OnvifPtzPreset(token=token, name=name) for token, name in presets.items()]

        async def set_preset(self, *args, preset_name, **kwargs):
            nonlocal set_calls
            set_calls += 1
            presets["007"] = preset_name
            return "007"

        async def get_ptz_status(self, *args, **kwargs):
            return OnvifPtzStatus(move_status="IDLE")

    monkeypatch.setattr("toposync_ext_cameras.plugin.OnvifClient", FakeOnvifClient)
    with _create_client(tmp_path, monkeypatch) as client:
        _configure_camera(client)
        services = client.app.state.services

        async def scenario():
            nonlocal catalog_unavailable
            values = {"camera_id": "cam1", "camera_source_id": "zoom"}
            create = {**values, "preset_name": "Return reference", "idempotency_key": "return-identity"}
            await services.call("cameras.ptz.set_preset", **create)
            if phase == "active":
                initial = await services.call("cameras.ptz.get_status", **values)
                assert initial["preset_name"] == "Return reference"
            if catalog_change == "renamed":
                presets["007"] = "User view"
            elif catalog_change == "removed":
                presets.clear()
            if catalog_change == "unavailable":
                catalog_unavailable = True
                with pytest.raises(HTTPException) as failed_read:
                    await services.call("cameras.ptz.list_presets", **values)
                assert failed_read.value.status_code == 502
            else:
                await services.call("cameras.ptz.list_presets", **values)
            status = await services.call("cameras.ptz.get_status", **values)
            preserved = catalog_change in {"unchanged", "unavailable"}
            assert status["preset_token"] == ("007" if preserved else "")
            assert status["preset_name"] == ("Return reference" if preserved else "")
            catalog_unavailable = False
            if preserved:
                assert (await services.call("cameras.ptz.set_preset", **create))["token"] == "007"
            else:
                with pytest.raises(HTTPException) as rejected:
                    await services.call("cameras.ptz.set_preset", **create)
                assert rejected.value.status_code == 409
            assert set_calls == 1

        client.portal.call(scenario)


def test_ptz_preset_http_retries_only_reconcile_ambiguous_mutations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from toposync_ext_cameras.onvif import (
        OnvifAmbiguousMutationError,
        OnvifPtzPreset,
    )

    presets = {
        "cancelled-remove": "Cancelled remove",
        "stuck": "Stuck",
    }
    set_calls = {
        "Automatic restore": 0,
        "Cancelled create": 0,
        "Late observed": 0,
        "Temporary restore": 0,
        "Never appeared": 0,
    }
    remove_calls = {"stuck": 0}
    delayed_catalog_reads = 0
    delayed_preset_pending = False

    class FakeOnvifClient:
        def __init__(
            self,
            *,
            xaddr: str,
            username: str,
            password: str,
            timeout_s: float,
            auth_mode: str,
        ) -> None:
            _ = xaddr, username, password, timeout_s, auth_mode

        async def get_ptz_presets(
            self,
            ptz_xaddr: str,
            *,
            profile_token: str,
        ) -> list[OnvifPtzPreset]:
            nonlocal delayed_catalog_reads, delayed_preset_pending
            _ = ptz_xaddr, profile_token
            if delayed_preset_pending:
                delayed_catalog_reads += 1
                if delayed_catalog_reads == 2:
                    presets["device-late-observed"] = "Late observed"
                    delayed_preset_pending = False
            return [OnvifPtzPreset(token=token, name=name) for token, name in presets.items()]

        async def set_preset(
            self,
            ptz_xaddr: str,
            *,
            profile_token: str,
            preset_name: str = "",
            preset_token: str = "",
        ) -> str:
            nonlocal delayed_preset_pending
            _ = ptz_xaddr, profile_token
            assert preset_token == ""
            set_calls[preset_name] += 1
            if preset_name == "Cancelled create":
                raise asyncio.CancelledError
            if preset_name == "Late observed":
                delayed_preset_pending = True
                raise OnvifAmbiguousMutationError("SetPreset response timed out after send")
            if preset_name in {"Automatic restore", "Temporary restore"}:
                device_token = f"device-{preset_name.lower().replace(' ', '-')}"
                presets[device_token] = preset_name
            raise OnvifAmbiguousMutationError("SetPreset response timed out after send")

        async def remove_preset(
            self,
            ptz_xaddr: str,
            *,
            profile_token: str,
            preset_token: str,
        ) -> None:
            _ = ptz_xaddr, profile_token
            remove_calls[preset_token] = remove_calls.get(preset_token, 0) + 1
            if preset_token == "cancelled-remove":
                raise asyncio.CancelledError
            if preset_token != "stuck":
                presets.pop(preset_token, None)
            raise OnvifAmbiguousMutationError("RemovePreset response timed out after send")

    monkeypatch.setattr("toposync_ext_cameras.plugin.OnvifClient", FakeOnvifClient)

    with _create_client(tmp_path, monkeypatch) as client:
        _configure_camera(client)
        endpoint = "/api/cameras/cameras/cam1/ptz/presets"

        automatic_create = client.post(
            endpoint,
            json={"source_id": "zoom", "name": "Automatic restore"},
        )
        retried_automatic_create = client.post(
            endpoint,
            json={"source_id": "zoom", "name": "Automatic restore"},
        )
        assert automatic_create.status_code == 200, automatic_create.text
        assert retried_automatic_create.status_code == 200, retried_automatic_create.text
        assert retried_automatic_create.json() == automatic_create.json()
        assert set_calls["Automatic restore"] == 1

        automatic_token = str(automatic_create.json()["token"])
        removed_automatic = client.delete(
            f"{endpoint}/{automatic_token}",
            params={"source_id": "zoom"},
        )
        recreated_automatic = client.post(
            endpoint,
            json={"source_id": "zoom", "name": "Automatic restore"},
        )
        assert removed_automatic.status_code == 200, removed_automatic.text
        assert recreated_automatic.status_code == 200, recreated_automatic.text
        assert recreated_automatic.json()["token"] == automatic_token
        assert set_calls["Automatic restore"] == 2

        late_observed = client.post(
            endpoint,
            json={"source_id": "zoom", "name": "Late observed"},
            headers={"Idempotency-Key": "late-observed"},
        )
        assert late_observed.status_code == 200, late_observed.text
        assert late_observed.json()["token"] == "device-late-observed"
        assert set_calls["Late observed"] == 1
        assert delayed_catalog_reads == 2

        headers = {"Idempotency-Key": "restore-before-validation"}
        created = client.post(
            endpoint,
            json={"source_id": "zoom", "name": "Temporary restore"},
            headers=headers,
        )
        retried_create = client.post(
            endpoint,
            json={"source_id": "zoom", "name": "Temporary restore"},
            headers=headers,
        )
        assert created.status_code == 200, created.text
        assert retried_create.status_code == 200, retried_create.text
        assert retried_create.json() == created.json()
        assert set_calls["Temporary restore"] == 1

        created_token = str(created.json()["token"])
        removed = client.delete(f"{endpoint}/{created_token}", params={"source_id": "zoom"})
        retried_remove = client.delete(
            f"{endpoint}/{created_token}",
            params={"source_id": "zoom"},
        )
        assert removed.status_code == 200, removed.text
        assert retried_remove.status_code == 200, retried_remove.text
        assert remove_calls[created_token] == 1
        replayed_removed_create = client.post(
            endpoint,
            json={"source_id": "zoom", "name": "Temporary restore"},
            headers=headers,
        )
        assert replayed_removed_create.status_code == 409, replayed_removed_create.text
        assert set_calls["Temporary restore"] == 1

        unresolved_headers = {"Idempotency-Key": "set-never-observed"}
        unresolved_create = client.post(
            endpoint,
            json={"source_id": "zoom", "name": "Never appeared"},
            headers=unresolved_headers,
        )
        retried_unresolved_create = client.post(
            endpoint,
            json={"source_id": "zoom", "name": "Never appeared"},
            headers=unresolved_headers,
        )
        assert unresolved_create.status_code == 503, unresolved_create.text
        assert retried_unresolved_create.status_code == 503, retried_unresolved_create.text
        assert set_calls["Never appeared"] == 1

        unresolved_remove = client.delete(f"{endpoint}/stuck", params={"source_id": "zoom"})
        retried_unresolved_remove = client.delete(
            f"{endpoint}/stuck",
            params={"source_id": "zoom"},
        )
        assert unresolved_remove.status_code == 503, unresolved_remove.text
        assert retried_unresolved_remove.status_code == 503, retried_unresolved_remove.text
        assert remove_calls["stuck"] == 1

        async def exercise_cancellation_windows() -> None:
            services = client.app.state.services
            common = {"camera_id": "cam1", "camera_source_id": "zoom"}

            with pytest.raises(HTTPException) as identity_changed:
                await services.call(
                    "cameras.ptz.remove_preset",
                    preset_token="cancelled-remove",
                    expected_preset_name="Another preset",
                    **common,
                )
            assert identity_changed.value.status_code == 409
            assert remove_calls.get("cancelled-remove", 0) == 0

            with pytest.raises(HTTPException) as formerly_unnamed:
                await services.call("cameras.ptz.remove_preset", preset_token="cancelled-remove",
                                    expected_preset_name="", **common)
            assert formerly_unnamed.value.status_code == 409
            assert remove_calls.get("cancelled-remove", 0) == 0

            try:
                await services.call(
                    "cameras.ptz.set_preset",
                    preset_name="Cancelled create",
                    idempotency_key="cancelled-create",
                    **common,
                )
            except asyncio.CancelledError:
                pass
            else:  # pragma: no cover - protects the fake's cancellation contract
                raise AssertionError("SetPreset cancellation was not propagated")

            with pytest.raises(HTTPException) as set_retry:
                await services.call(
                    "cameras.ptz.set_preset",
                    preset_name="Cancelled create",
                    idempotency_key="cancelled-create",
                    **common,
                )
            assert set_retry.value.status_code == 503

            try:
                await services.call(
                    "cameras.ptz.remove_preset",
                    preset_token="cancelled-remove",
                    **common,
                )
            except asyncio.CancelledError:
                pass
            else:  # pragma: no cover - protects the fake's cancellation contract
                raise AssertionError("RemovePreset cancellation was not propagated")

            with pytest.raises(HTTPException) as remove_retry:
                await services.call(
                    "cameras.ptz.remove_preset",
                    preset_token="cancelled-remove",
                    **common,
                )
            assert remove_retry.value.status_code == 503

        client.portal.call(exercise_cancellation_windows)
        assert set_calls["Cancelled create"] == 1
        assert remove_calls["cancelled-remove"] == 1


def test_ptz_preset_http_removal_checks_expected_identity_before_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from toposync_ext_cameras.onvif import OnvifPtzPreset

    presets = {"007": "User view"}
    remove_calls = []

    class FakeOnvifClient:
        def __init__(self, **kwargs):
            pass

        async def get_ptz_presets(self, *args, **kwargs):
            return [OnvifPtzPreset(token=token, name=name) for token, name in presets.items()]

        async def remove_preset(self, *args, profile_token, preset_token, **kwargs):
            remove_calls.append((profile_token, preset_token))
            presets.pop(preset_token)

    monkeypatch.setattr("toposync_ext_cameras.plugin.OnvifClient", FakeOnvifClient)
    with _create_client(tmp_path, monkeypatch) as client:
        _configure_camera(client)
        endpoint = "/api/cameras/cameras/cam1/ptz/presets/007"
        rejected = client.delete(
            endpoint,
            params={"source_id": "zoom", "expected_preset_name": "Temporary return"},
        )
        assert rejected.status_code == 409, rejected.text
        assert rejected.json()["detail"] == "Preset identity changed"
        assert remove_calls == []
        assert presets == {"007": "User view"}

        params = {"source_id": "zoom", "expected_preset_name": "User view"}
        removed = client.delete(endpoint, params=params)
        repeated = client.delete(endpoint, params=params)
        assert removed.status_code == 200, removed.text
        assert repeated.status_code == 200, repeated.text
        assert removed.json() == repeated.json() == {"ok": True}
        assert remove_calls == [("ptz-token", "007")]
        assert presets == {}
