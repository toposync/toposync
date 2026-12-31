from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from pydantic import ValidationError

from toposync.runtime.camera_providers import call_camera_provider
from toposync.runtime.config_store import ConfigStore, UserDataPaths
from toposync.runtime.event_bus import EventBus
from toposync.runtime.services import ServiceRegistry
from toposync_ext_home_assistant.camera_signals import CameraEventBinding
from toposync_ext_home_assistant.plugin import EXTENSION_ID, HomeAssistantExtension


BINDING = {
    "id": "events",
    "camera_id": "entrance",
    "source_id": "wide",
    "server_id": "sensors",
    "sensors": [
        {"kind": "person", "entity_id": "binary_sensor.subject"},
        {"kind": "pet", "entity_id": "binary_sensor.animal"},
    ],
}


@asynccontextmanager
async def _fixture(monkeypatch):
    monkeypatch.setenv("TOPOSYNC_HOME_ASSISTANT_CONNECTION_MODE", "manual")
    extension, app, services = HomeAssistantExtension(), FastAPI(), ServiceRegistry()
    server = {"id": "sensors", "host": "http://sensors.invalid", "apiKey": "synthetic"}
    binding = deepcopy(BINDING)
    config = {"servers": [server], "camera_event_bindings": [binding]}
    source = {"id": "wide", "enabled": True}
    catalog = {"cameras": [{"id": "entrance", "enabled": True, "sources": [source]}]}
    fixture = SimpleNamespace(
        requests=[], services=services, binding=binding, config=config, source=source, server=server,
        started=asyncio.Event(), resume=asyncio.Event(), status=200, age=1.0,
    )
    fixture.resume.set()

    async def settings():
        return SimpleNamespace(extensions={EXTENSION_ID: config})

    async def handle(request):
        assert request.url.host == "sensors.invalid"
        assert request.headers["Authorization"] == f"Bearer {server['apiKey']}"
        entity_id = request.url.path.split("/")[-1]
        fixture.requests.append(entity_id)
        fixture.started.set()
        await fixture.resume.wait()
        stamp = datetime.fromtimestamp(time.time() - fixture.age, tz=timezone.utc).isoformat()
        return httpx.Response(fixture.status, json={
            "entity_id": entity_id, "state": "on" if entity_id == "binary_sensor.subject" else "off",
            "last_changed": stamp, "attributes": {"sensitive": "hidden"},
        })

    async def call(operation="read_signal", **kwargs):
        options = {"camera_id": "entrance", "source_id": "wide", "binding_id": "events", **kwargs}
        return await call_camera_provider(services, EXTENSION_ID, operation, **options)

    fixture.call = call
    app.state.config_store = SimpleNamespace(get_settings=settings)
    await extension.setup(app, bus=EventBus(), services=services)
    services.register("cameras.catalog.list", lambda: catalog)
    await extension._http.aclose()
    extension._http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    try:
        yield fixture
    finally:
        await extension.shutdown()


def test_binary_sensor_allowlist_rejects_extra_fields_and_duplicate_signals():
    for sensor in (
        {"kind": "person", "entity_id": "binary_sensor.other"},
        {"kind": "motion", "entity_id": "binary_sensor.subject"},
        {"kind": "motion", "entity_id": "light.other"},
        {"kind": "motion", "entity_id": "binary_sensor.other/../secret"},
        {"kind": "motion", "entity_id": "binary_sensor.other", "host": "http://other.invalid"},
    ):
        with pytest.raises(ValidationError):
            CameraEventBinding.model_validate({**BINDING, "sensors": [*BINDING["sensors"], sensor]})


def test_binding_requires_camera_configuration_permission_for_both_ends():
    extension = HomeAssistantExtension()
    settings = {"camera_event_bindings": [BINDING], "servers": [{"id": "sensors", "apiKey": "old"}]}

    def required(updated):
        return extension.settings_authorization_requirements(current_settings=settings, proposed_settings=updated)

    assert not required(settings)
    moved = deepcopy(settings)
    moved["camera_event_bindings"][0]["camera_id"] = "second"
    assert required(moved) == [
        {"action": "core:camera:configure", "resource_type": "core:camera", "resource_selector": name}
        for name in ("entrance", "second")
    ]
    rotated = deepcopy(settings)
    rotated["servers"][0]["apiKey"] = "new"
    assert required(rotated) == required({}) == required(moved)[:1]


def test_bound_sensors_share_reads_without_exposing_private_data(monkeypatch):
    async def scenario():
        async with _fixture(monkeypatch) as fixture:
            assert await fixture.call("validate_binding", capability="read_signal")
            assert not await fixture.call("validate_binding", capability="subscribe_objects")
            assert not fixture.requests
            fixture.resume.clear()
            first = asyncio.create_task(fixture.call())
            await fixture.started.wait()
            second = asyncio.create_task(fixture.call())
            fixture.resume.set()
            reading = await first
            assert reading == await second == await fixture.call()
            assert sorted(fixture.requests) == ["binary_sensor.animal", "binary_sensor.subject"]
            assert [(item["kind"], item["value"]) for item in reading["signals"]] == [
                ("person", True), ("pet", False),
            ]
            assert all(item["changed_at"] > 0 for item in reading["signals"])
            for private in ("binary_sensor", "synthetic", "hidden", "sensors.invalid"):
                assert private not in repr(reading)
            fixture.server["apiKey"] = "replacement"
            updated = await fixture.call()
            assert updated["generation"] != reading["generation"]
            assert len(fixture.requests) == 4
            fixture.binding["sensors"][0]["entity_id"] = "binary_sensor.replacement"
            rebound = await fixture.call()
            assert rebound["generation"] != updated["generation"]
            assert rebound["signals"][0]["value"] is False
    asyncio.run(scenario())


def test_invalid_camera_server_or_binding_never_reads_a_sensor(monkeypatch):
    async def scenario():
        async with _fixture(monkeypatch) as fixture:
            for options in ({"camera_id": "other"}, {"source_id": "zoom"}, {"binding_id": ""}):
                assert not await fixture.call("validate_binding", capability="read_signal", **options)
                with pytest.raises(ValueError):
                    await fixture.call(**options)
            fixture.source["enabled"] = False
            with pytest.raises(ValueError):
                await fixture.call()
            fixture.source["enabled"] = True
            fixture.binding["server_id"] = "other"
            with pytest.raises(ValueError):
                await fixture.call()
            fixture.binding["server_id"] = "sensors"
            fixture.config["camera_event_bindings"].append(deepcopy(BINDING))
            with pytest.raises(ValueError):
                await fixture.call()
            assert not fixture.requests
    asyncio.run(scenario())


def test_reassignment_during_read_invalidates_observation(monkeypatch):
    async def scenario():
        async with _fixture(monkeypatch) as fixture:
            fixture.resume.clear()
            pending = asyncio.create_task(fixture.call())
            await fixture.started.wait()
            fixture.binding["camera_id"] = "second"
            fixture.resume.set()
            with pytest.raises(ValueError):
                await pending
    asyncio.run(scenario())


@pytest.mark.parametrize(("age", "status", "reason"), [
    (301, 200, "expired"), (-10, 200, "invalid_timestamp"), (1, 503, "request_failed"),
])
def test_expired_or_unavailable_states_are_unknown(monkeypatch, age, status, reason):
    async def scenario():
        async with _fixture(monkeypatch) as fixture:
            fixture.age, fixture.status = age, status
            person, pet = (await fixture.call())["signals"]
            assert person["value"] is None and person["reason"] == reason
            assert pet["value"] is (False if reason == "expired" else None)
    asyncio.run(scenario())


@pytest.mark.parametrize("status", [401, 403, 404])
def test_access_denied_or_missing_sensor_invalidates_binding(monkeypatch, status):
    async def scenario():
        async with _fixture(monkeypatch) as fixture:
            fixture.status = status
            with pytest.raises(ValueError):
                await fixture.call()
    asyncio.run(scenario())


def test_settings_reject_invalid_sensors_and_removal_of_a_bound_server(tmp_path, monkeypatch):
    async def scenario():
        monkeypatch.setenv("TOPOSYNC_HOME_ASSISTANT_CONNECTION_MODE", "manual")
        app = FastAPI()
        store = app.state.config_store = ConfigStore(paths=UserDataPaths(
            data_dir=tmp_path, config_path=tmp_path / "config.json", files_dir=tmp_path / "files",
        ))
        extension = HomeAssistantExtension()
        await extension.setup(app, bus=EventBus(), services=ServiceRegistry())
        try:
            settings = {
                "servers": [{"id": "sensors", "host": "http://sensors.invalid", "apiKey": "synthetic"}],
                "camera_event_bindings": [BINDING],
            }
            await store.patch_extension_settings(EXTENSION_ID, settings)
            for invalid in ({"servers": []}, {"camera_event_bindings": [BINDING, BINDING]},
                            {"camera_event_bindings": [{**BINDING, "sensors": []}]}):
                with pytest.raises(HTTPException) as error:
                    await store.patch_extension_settings(EXTENSION_ID, invalid)
                assert error.value.status_code == 422
                assert await store.get_extension_settings(EXTENSION_ID) == settings
            await store.patch_extension_settings(EXTENSION_ID, {"servers": [], "camera_event_bindings": []})
        finally:
            await extension.shutdown()
    asyncio.run(scenario())
