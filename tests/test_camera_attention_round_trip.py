"""Exercise the real event arbiter and route executor with a simulated two-lens head."""

import asyncio
import time
from unittest.mock import AsyncMock

import pytest

import test_camera_attention_routes as attention
from test_camera_attention_route_execution import _approve, _services, _target
from toposync.runtime.services import ServiceRegistry
from toposync_ext_ptz_attention.controller import PtzAttentionController
from toposync_ext_ptz_attention.models import AttentionIntent, AttentionProfile
from toposync_ext_ptz_attention.store import AttentionStore

rig, zoom = attention.rig, attention.zoom


@pytest.mark.anyio
async def test_event_uses_approved_pair_and_releases_control_without_free_navigation(rig, zoom, monkeypatch):
    await _approve(rig, zoom, monkeypatch)
    services = ServiceRegistry()
    for name, handler in _services(rig).items():
        if name.endswith("attention_route"):
            services.register(name, handler)
    acquire = AsyncMock(return_value={"ptz_device_id": "camera", "lease_id": "borrowed", "fence": 4})
    release = AsyncMock(return_value={"ok": True})
    services.register("cameras.control.snapshot", lambda **_: {"ptz_device_id": "camera", "automation_ready": True})
    services.register("cameras.control.acquire", acquire)
    services.register("cameras.control.release", release)
    services.register("cameras.control.automation_suspension", lambda **_: {"mode": "active"})
    services.register("occurrences.capture_confirmed", lambda **_: True)
    forbidden = AsyncMock(side_effect=AssertionError("unexpected free navigation or direct command"))
    for name in ("cameras.control.submit", "cameras.control.emergency_stop", "cameras.control.renew",
                 "cameras.panorama.navigate_attention", "cameras.panorama.resolve_target"):
        services.register(name, forbidden)
    binding = {key: rig.context[key] for key in ("job_id", "route_id", "route_revision")}
    profile = AttentionProfile(
        id="parking", camera_id="camera", ptz_device_id="camera", source_id="wide", name="Parking",
        composition_id="yard", panorama_element_id="element", mode="live_panorama", equal_priority_policy="keep_current",
        candidate_confirm_seconds=0, same_head_observer_acknowledged=True, home_target={"x":1,"z":1},
        attention_region=[{"x":x,"z":z} for x,z in [(0,0),(5,0),(5,5),(0,5)]],
        event_policies=[{"event_type":"person_near_car.main", "priority":8, "route":binding}])
    store = AttentionStore(None)
    store.create_profile(profile)
    controller = PtzAttentionController(store=store, services=services)
    target = _target()
    frame = dict(target["framing"], bbox01=[.45,.31,.52,.68], source_width=101, source_height=81)
    intent = AttentionIntent(
        key="camera:street:attention:episode", event_id="episode", event_type="person_near_car.main",
        profile_id=profile.id, ptz_device_id=profile.ptz_device_id, pipeline_name="street", node_id="attention",
        lifecycle="open", event_at=frame["published_at"], received_at=time.time(), subject_category="person",
        target={"world_anchor": target["world_anchor"]}, framing_observation=frame,
        capture_evidence={k:frame[k] for k in ("capture_instance","generation","sequence","published_at")},
        original_capture=dict(reference=dict(occurrence_id="episode", evidence_id="photo", observed_at=frame["published_at"],
                                              participant_id="person", privacy_revision=1),
                              camera_id="camera", source_id="wide", category="person", member_id="person",
                              capture_generation=frame["generation"], capture_instance=frame["capture_instance"],
                              frame_sequence=frame["sequence"], episode_id="episode"))
    try:
        await controller.submit_intent(intent)
        async with asyncio.timeout(6):
            while controller.status()[0].state == "ACQUIRING":
                await asyncio.sleep(.01)
                await controller.tick_once()
        decisions = store.list_decisions()[0]
        assert any(d.action == "route_completed" and d.details["commands"] == 2 and d.details["return_verified"]
                   for d in decisions), [(d.action, d.reason) for d in decisions]
        assert rig.commands == ["private-door", "private-guard"]
        assert controller.status()[0].state == "IDLE"
        assert not store.is_recovery_required("camera")
        acquire.assert_awaited_once()
        release.assert_awaited_once_with(lease_id="borrowed", fence=4)
        forbidden.assert_not_called()
    finally:
        await controller.shutdown()
        store.close()
