"""State delivery through the actual Toposync endpoints with isolated HA transports."""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from toposync.runtime.event_bus import EventBus
from toposync.runtime.services import ServiceRegistry
from toposync_ext_home_assistant import plugin

ENTITY = "light.fixture"
BASE = "/api/home_assistant/local"


@asynccontextmanager
async def lab(monkeypatch):
    monkeypatch.setenv("TOPOSYNC_HOME_ASSISTANT_CONNECTION_MODE", "manual")
    app, bus = FastAPI(), EventBus()
    server = {"id": "local", "host": "http://fixture.invalid", "apiKey": "synthetic"}
    fixture = SimpleNamespace(status=200, value="on", calls=[], server=server, gate=None, started=asyncio.Event())

    async def settings():
        return SimpleNamespace(extensions={plugin.EXTENSION_ID: {"servers": [server]}})

    async def handle(request):
        assert request.url.host == "fixture.invalid"
        fixture.calls.append(request.method)
        value, status = fixture.value, fixture.status
        if request.method == "POST":
            status = fixture.post_status
            fixture.service = request.url.path
            fixture.value = getattr(fixture, "post_state", value)
        if fixture.gate:
            gate, fixture.gate = fixture.gate, None
            fixture.started.set()
            await gate.wait()
        return httpx.Response(status, json={"entity_id": request.url.path.split("/")[-1], "state": value, "attributes": {"private": 1}})

    app.state.config_store = SimpleNamespace(get_settings=settings)
    extension = plugin.HomeAssistantExtension()
    await extension.setup(app, bus=bus, services=ServiceRegistry())
    await extension._http.aclose()
    extension._http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            async def read():
                response = await client.post(BASE + "/states", json={"entity_ids": [ENTITY, ENTITY]})
                assert response.status_code == 200
                return response.json()[ENTITY]
            fixture.read, fixture.bus, fixture.app = read, bus, app
            yield fixture
    finally:
        await extension.shutdown()


def test_rest_expiry_failure_removal_recovery_and_permission(monkeypatch):
    async def run():
        async with lab(monkeypatch) as ha:
            assert (await ha.read())["state"] == "on"
            await asyncio.sleep(1.55)
            ha.status = 503
            failed = await ha.read()
            assert failed["state"] == "unavailable"
            assert failed["toposync"]["last_known_state"] == "on"
            assert failed["toposync"]["age_ms"] >= 1500
            assert "attributes" not in failed
            for status, reason in [(404, "removed"), (403, "forbidden"), (401, "unauthorized")]:
                ha.status = status
                missing = await ha.read()
                assert missing["state"] == "unavailable" and missing["toposync"]["reason"] == reason
                assert "last_known_state" not in missing["toposync"] and "attributes" not in missing
                ha.status, ha.value = 200, "off"
                latest = await ha.read()
                assert latest["state"] == "off" and latest["toposync"]["valid_for_ms"] > 0
                count = len(ha.calls)
                cached = await ha.read()
                assert cached["toposync"]["valid_for_ms"] <= latest["toposync"]["valid_for_ms"]
                assert len(ha.calls) == count
                ha.server["apiKey"] += "x"
    asyncio.run(run())


def test_older_response_cannot_restore_value_after_removal(monkeypatch):
    async def run():
        async with lab(monkeypatch) as ha:
            ha.gate = gate = asyncio.Event()
            pending = asyncio.create_task(ha.read())
            await asyncio.wait_for(ha.started.wait(), 1)
            ha.status = 404
            removed = await ha.read()
            gate.set()
            assert (await pending)["state"] == "unavailable"
            assert removed["toposync"]["status"] == "removed"
    asyncio.run(run())


def test_feed_lifetime_and_revocation_use_monotonic_time(monkeypatch):
    from toposync_ext_home_assistant import state_feed
    now = 0.0
    monkeypatch.setattr(state_feed, "monotonic", lambda: now)
    feed = state_feed.StateFeed(None, None)
    feed.subscribers.add(state_feed.Subscription({ENTITY}))
    feed.publish(ENTITY, feed.reserve(), {"state": "on", "attributes": {"private": True}})
    now = 1.25
    assert feed.project(ENTITY)["toposync"]["valid_for_ms"] == 250
    now = 1.5
    assert feed.project(ENTITY)["toposync"]["status"] == "expired"
    assert "attributes" not in feed.project(ENTITY)
    now = 2
    feed.publish(ENTITY, feed.reserve(), reason="request_failed")
    assert feed.project(ENTITY)["toposync"]["last_known_state"] == "on"
    now = 86400
    feed.publish(ENTITY, feed.reserve(), reason="removed")
    assert "last_known_state" not in feed.project(ENTITY)["toposync"]
    old = feed.reserve()
    feed.invalidate("unauthorized")
    feed.publish(ENTITY, feed.reserve(), reason="request_failed")
    feed.publish(ENTITY, old, {"state": "on"})
    feed.event({"entity_id": ENTITY, "new_state": {"state": "on"}})
    assert feed.project(ENTITY)["state"] == "unavailable"
    feed.publish(ENTITY, feed.reserve(), {"state": "off"})
    assert feed.project(ENTITY)["state"] == "off"
    for key, expected in [("tts.new", "unknown"), ("media_player.new", "unavailable")]:
        feed.publish(key, feed.reserve(), {"state": "unknown"})
        assert feed.project(key)["state"] == expected


def test_stream_reconnect_snapshot_removal_and_credential_rotation(monkeypatch):
    async def run():
        connections = asyncio.Queue()

        class Socket:
            def __init__(self, *args, **kwargs):
                self.messages = asyncio.Queue()
                self.handshake = iter([{"type": "auth_required"}, {"type": "auth_ok"},
                                       {"type": "result", "id": 1, "success": True}])

            async def recv(self):
                return json.dumps(next(self.handshake))

            async def send(self, data):
                assert json.loads(data)["type"] in {"auth", "subscribe_events"}

            async def __aenter__(self):
                connections.put_nowait(self)
                return self

            async def __aexit__(self, *args):
                pass

            async def __aiter__(self):
                while True:
                    value = await self.messages.get()
                    if value == "disconnect":
                        return
                    data = {"entity_id": ENTITY, "new_state": value}
                    yield json.dumps({"type": "event", "event": {"event_type": "state_changed", "data": data}})

        monkeypatch.setattr(plugin.websockets, "connect", Socket)
        async with lab(monkeypatch) as ha:
            route = next(r for r in ha.app.routes if r.path.endswith("/{server_id}/stream"))
            request = SimpleNamespace(is_disconnected=lambda: asyncio.sleep(0, result=False))
            response = await route.endpoint(request, "local", ENTITY)
            stream = response.body_iterator

            async def receive(snapshot=False):
                raw = await asyncio.wait_for(anext(stream), 3)
                event, payload = raw.strip().split("\n")
                assert event == ("event: snapshot" if snapshot else "event: state_changed")
                return json.loads(payload.removeprefix("data: "))[ENTITY if snapshot else "state"]

            try:
                initial = await receive(True)
                assert initial["state"] == "on"
                socket = await connections.get()
                await socket.messages.put(None)
                removed = await receive()
                assert removed["toposync"]["status"] == "removed"
                assert "last_known_state" not in removed["toposync"]
                ha.status = 503
                assert (await ha.read())["state"] == "unavailable"
                assert (await receive())["toposync"]["reason"] == "request_failed"
                await socket.messages.put({"state": "off"})
                assert (await receive())["state"] == "off"
                assert (await ha.read())["state"] == "off"
                ha.status = 200
                await socket.messages.put("disconnect")
                disconnected = await receive()
                assert disconnected["toposync"]["reason"] == "disconnected"
                assert disconnected["state"] == "unavailable"
                recovered = await receive()
                assert recovered["state"] == "on"
                assert recovered["toposync"]["generation"] > initial["toposync"]["generation"]
                ha.server["apiKey"] = "rotated"
                ha.status = 403
                denied = await ha.read()
                assert denied["toposync"]["reason"] == "forbidden"
                assert "last_known_state" not in denied["toposync"]
                changed = await receive()
                assert changed["toposync"]["reason"] == "configuration_changed"
                assert "last_known_state" not in changed["toposync"]
                with pytest.raises(StopAsyncIteration):
                    await anext(stream)
            finally:
                await stream.aclose()
    asyncio.run(run())


@pytest.mark.parametrize("domain,start,moving,end,service", [
    ("cover", "open", "closing", "closed", "close_cover"),
    ("cover", "closed", "opening", "open", "open_cover"),
    ("lock", "locked", "unlocking", "unlocked", "unlock"),
    ("lock", "unlocked", "locking", "locked", "lock"),
])
def test_primary_action_rechecks_stable_state_before_moving(monkeypatch, domain, start, moving, end, service):
    async def run():
        async with lab(monkeypatch) as ha:
            payload = {"server_id": "local", "entity_id": f"{domain}.fixture"}
            event = "home_assistant.primary_action_requested"
            ha.post_status, ha.post_state = 200, moving
            # Older clients also cannot reverse a movement in progress.
            ha.value = moving
            outcome = await ha.bus.emit(event, payload)
            assert outcome.outcome.exception.status_code == 409
            payload["expected_state"] = start
            ha.value = end
            outcome = await ha.bus.emit(event, payload)
            assert outcome.outcome.exception.status_code == 409
            assert "POST" not in ha.calls
            ha.value = start
            outcome = await ha.bus.emit(event, payload)
            assert not outcome.outcome.exception
            assert ha.service.endswith(f"/services/{domain}/{service}")
            assert ha.calls.count("POST") == 1
    asyncio.run(run())


def test_primary_action_refuses_unavailable_and_never_repeats_failed_toggle(monkeypatch):
    async def run():
        async with lab(monkeypatch) as ha:
            async def toggle():
                outcome = await ha.bus.emit("home_assistant.primary_action_requested", {"server_id": "local", "entity_id": ENTITY})
                assert outcome.prevented_default and outcome.stopped
                if outcome.outcome.exception:
                    raise outcome.outcome.exception
            ha.status = 503
            with pytest.raises(HTTPException) as failure:
                await toggle()
            assert failure.value.status_code == 503 and ha.calls == ["GET"]
            ha.status, ha.post_status = 200, 503
            with pytest.raises(HTTPException) as failure:
                await toggle()
            assert failure.value.status_code == 502 and ha.calls.count("POST") == 1
    asyncio.run(run())
