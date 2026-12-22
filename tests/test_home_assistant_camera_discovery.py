"""Exercise the installed camera platform with synthetic HTTP, including an empty first snapshot."""

from __future__ import annotations

import asyncio

import pytest

pytest.importorskip("homeassistant", reason="Isolated Home Assistant installation required")
from aiohttp import web
from homeassistant.helpers import entity_registry

from test_home_assistant_visual_state_installation import boot_home_assistant, wait_for, pytestmark  # noqa: F401
from test_home_assistant_visual_state_receiver import snapshot


@pytest.mark.parametrize("initial", [503, 200])
def test_entry_discovers_first_camera_without_reload_and_reconciles_by_id(tmp_path, initial):
    async def run():
        status = initial
        rows = []
        calls = []
        blocked, release = asyncio.Event(), asyncio.Event()
        serial = 0
        camera = {"id": "front", "name": "Front", "transmission_id": "one",
                  "still_url": "/api/synthetic/still", "rtsp_url": None, "blocking_errors": []}

        async def endpoint(request):
            nonlocal serial
            assert request.headers.get("Authorization") == "Bearer synthetic-test-token"
            if request.path.endswith("/auth/status"):
                return web.json_response({"authenticated": True})
            if request.path.endswith("/visual-state/states"):
                serial += 1
                data = snapshot(serial, serial, validity=1500)
                data["states"][0]["home_assistant"] = {"enabled": True, "kind": "enum", "name": "Door",
                    "on_class_ids": ["open"], "off_class_ids": ["closed"]}
                return web.json_response(data)
            calls.append(status)
            if status == -1:
                blocked.set()
                await release.wait()
            if status >= 400:
                return web.Response(status=status)
            return web.json_response({"cameras": rows})

        app = web.Application()
        for path in ("auth/status", "streams/home-assistant/cameras", "vision/visual-state/states"):
            app.router.add_get(f"/ingress/api/{path}", endpoint)
        runner = web.AppRunner(app, shutdown_timeout=.1)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        hass = None
        try:
            hass = await boot_home_assistant(tmp_path / "home-assistant")
            result = await hass.config_entries.flow.async_init("toposync", context={"source": "user"}, data={
                "url": f"http://127.0.0.1:{port}/ingress", "token": "synthetic-test-token",
            })
            entry = result["result"]
            await hass.async_block_till_done()
            assert entry.state.value == "loaded" and calls == [initial]
            registry = entity_registry.async_get(hass)
            assert hass.states.get("sensor.door").state == "closed"
            assert hass.states.async_entity_ids("camera") == []
            status, rows = 200, [camera]
            await wait_for(lambda: bool(hass.states.async_entity_ids("camera")), timeout=13)
            [entity_id] = hass.states.async_entity_ids("camera")
            assert registry.async_get(entity_id).unique_id == "toposync_front"
            assert hass.states.get(entity_id).state != "unavailable"
            assert calls == [initial, 200]
            cache = hass.data["toposync"][entry.entry_id]["manifest_cache"]

            async def refresh():
                await cache.refresh(force=True)
                await hass.async_block_till_done()
                assert hass.states.async_entity_ids("camera") == [entity_id]

            await refresh()
            rows = [{**camera, "name": "Front driveway"}]
            await refresh()
            assert hass.states.get(entity_id).attributes["friendly_name"] == "Front driveway"
            rows = []
            await refresh()
            assert hass.states.get(entity_id).state == "unavailable"
            rows = [camera]
            await refresh()
            assert hass.states.get(entity_id).state != "unavailable"
            for status, reason in [(503, "temporary_failure"), (404, "not_supported"),
                                   (403, "permission_denied"), (401, "authentication_failed")]:
                await refresh()
                assert cache.error == reason and not cache.cameras
                assert hass.states.get(entity_id).state == "unavailable"
                assert hass.states.get("sensor.door").state == "closed"
                assert entry.state.value == "loaded"
            status = 200
            await refresh()
            assert hass.states.get(entity_id).state != "unavailable"
            status = -1
            pending = asyncio.create_task(cache.refresh(force=True))
            await asyncio.wait_for(blocked.wait(), 2)
            assert await asyncio.wait_for(hass.config_entries.async_unload(entry.entry_id), 3)
            await asyncio.gather(pending, return_exceptions=True)
            assert entry.state.value == "not_loaded"
            count = len(calls)
            assert await cache.get_camera("front", force=True) is None
            assert len(calls) == count
        finally:
            release.set()
            if hass is not None:
                await hass.async_stop(force=True)
            await runner.cleanup()

    asyncio.run(run())
