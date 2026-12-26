"""Event markers share the occurrence's visibility across HTTP and live updates."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from toposync.runtime.auth import AuthContext, AuthPrincipal, AuthRuntime
from toposync.runtime.services import ServiceRegistry
from toposync_ext_ptz_attention import optical_point
from toposync_ext_ptz_attention.api import create_router
from toposync_ext_ptz_attention.controller import PtzAttentionController
from toposync_ext_ptz_attention.models import DeviceStatus
from toposync_ext_ptz_attention.store import AttentionStore

from test_optical_point import configured


@pytest.fixture
def focus_api(tmp_path):
    denied = set()

    class ScopedAuth(AuthRuntime):
        def resolve_request(self, request, *, refresh=True):
            return request.state.auth_context

        def authorize(self, *, context, action, resource_type=None, resource_selector="*"):
            if (action, resource_selector) in denied:
                raise HTTPException(status_code=403)
            return context.principal

    profile = configured(mode="shadow", event_focus={})
    store = AttentionStore(None)
    store.create_profile(profile)
    controller = PtzAttentionController(store=store, services=ServiceRegistry())
    point = {"x": 0.3, "y": 0.7}
    status = DeviceStatus(
        profile_id=profile.id, ptz_device_id="front", state="FOCUSED", state_since=20,
        active_event_key="selected", candidate_event_key="different", observed_framing={"subject_id": "subject"},
        event_focus=dict(event_key="selected", event_id="episode", subject_id="subject", area_id="street",
                         camera_id="front", source_id="wide", source_artifact_id="map", source_artifact_revision=1,
                         geometry_digest="geometry", panorama_point=point, observed_seconds=2,
                         redirect_remaining_seconds=1, last_confirmed_at=20, stale=False,
                         reason="observe:private-text", occurrence_id="private-original"),
    )
    controller.status = lambda **kwargs: [status]
    decision = store.record_decision(
        profile_id=profile.id, ptz_device_id="front", state="FOCUSED", action="shadow_focus", reason="observe",
        event_key="selected", details={"event_focus": True, "occurrence_id": "private-original", "panorama_point": point},
    ).public_payload()
    document = dict(id="private-original", status="OPEN", access_scope={
        "complete": True, "camera_ids": ["front", "other"], "area_ids": ["street"],
        "requires_composition_read": True,
    })
    reads = []

    def get(identifier, *, read_filter):
        reads.append(identifier)
        if identifier == document["id"] and read_filter(document):
            return document
        return None

    app = FastAPI()
    app.state.auth = ScopedAuth(data_dir=tmp_path)
    app.state.notifications = SimpleNamespace(occurrences=SimpleNamespace(get=get))
    context = AuthContext(principal=AuthPrincipal(user_id="reader", username="reader", display_name="Reader",
                                                  role="member"), mode=app.state.auth.mode, requires_setup=False)

    @app.middleware("http")
    async def authenticated(request, call_next):
        request.state.auth_context = context
        return await call_next(request)

    router = create_router(controller, store)
    app.include_router(router)
    with TestClient(app, base_url="http://testserver/api/ptz-attention/") as client:
        yield SimpleNamespace(client=client, controller=controller, denied=denied, document=document, reads=reads,
                              status=status, decision=decision, app=app, context=context, router=router)
    store.close()


def test_shadow_marker_requires_its_saved_occurrence_and_hides_internal_reference(focus_api):
    api = focus_api
    assert "event_focus" not in api.status.public_payload()
    device = api.client.get("status").json()["devices"][0]
    assert device["event_focus"]["panorama_point"] == {"x": 0.3, "y": 0.7}
    assert device["event_focus"]["reason"] == "observe"
    assert device["active_event_key"] == "selected"
    assert device["candidate_event_key"] == ""
    decisions = api.client.get("decisions").json()["decisions"]
    assert decisions[0]["details"]["panorama_point"] == device["event_focus"]["panorama_point"]
    assert "private-" not in json.dumps([device, decisions])
    api.document["id"] = "another-occurrence"
    assert "event_focus" not in api.client.get("status").json()["devices"][0]
    api.document.update(id="private-original", status="expired")
    assert "event_focus" not in api.client.get("status").json()["devices"][0]
    assert not api.client.get("decisions").json()["decisions"]


@pytest.mark.parametrize("deny", [
    ("core:notifications:read", "*"),
    ("core:camera:read", "other"),
    ("core:area:read", "street"),
    ("core:compositions:read", "*"),
])
def test_focus_reuses_occurrence_scope_and_redacts_related_fields(focus_api, deny):
    api = focus_api
    api.denied.add(deny)
    device = api.client.get("status").json()["devices"][0]
    assert device["state"] == "FOCUSED"
    assert "event_focus" not in device
    assert not device["active_event_key"] and not device["candidate_event_key"]
    assert device["observed_framing"] is None
    assert not api.client.get("decisions").json()["decisions"]


def test_denied_camera_never_reads_its_occurrence(focus_api):
    api = focus_api
    api.denied.add(("core:camera:read", "front"))
    assert not api.client.get("status").json()["devices"]
    assert not api.client.get("decisions").json()["decisions"]
    assert not api.reads


@pytest.mark.parametrize("invalid", [
    {"event_key": "previous"},
    {"camera_id": "other"},
    {"source_id": "another-source"},
    {"occurrence_id": None},
])
def test_status_never_attaches_a_marker_to_a_different_event_or_source(focus_api, invalid):
    api = focus_api
    api.status.event_focus = api.status.event_focus.model_copy(update=invalid)
    device = api.client.get("status").json()["devices"][0]
    assert "event_focus" not in device
    assert not api.reads


def test_focus_service_discovery_is_passive_and_only_reports_registered_capabilities(focus_api):
    api = focus_api
    operation = AsyncMock()
    api.controller.services.register(optical_point.RETURN_FOCUS, operation)
    for route in ("catalog", "status"):
        available = api.client.get(route).json()["services"]
        assert available[optical_point.RETURN_FOCUS] is True
        assert available[optical_point.ABANDON_FOCUS] is False
    operation.assert_not_called()


@pytest.mark.asyncio
async def test_decision_stream_rechecks_scope_without_mutating_shared_event(focus_api):
    api = focus_api
    route = next(route for route in api.router.routes if route.path.endswith("/stream"))
    request = Request({"type": "http", "app": api.app, "state": {"auth_context": api.context}},
                      receive=AsyncMock(return_value={"type": "http.request"}))
    stream = (await route.endpoint(request)).body_iterator
    await anext(stream)  # retry
    await anext(stream)  # ready
    message = {"type": "decision", "decision": api.decision}
    try:
        api.controller.events.publish(message)
        visible = await asyncio.wait_for(anext(stream), timeout=1)
        assert "panorama_point" in visible and "private-original" not in visible
        api.denied.add(("core:area:read", "street"))
        api.controller.events.publish(message)
        api.controller.events.publish({"type": "profiles_changed", "camera_id": "front"})
        assert "profiles_changed" in await asyncio.wait_for(anext(stream), timeout=1)
        assert message["decision"]["details"]["occurrence_id"] == "private-original"
    finally:
        await stream.aclose()
