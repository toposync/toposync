"""A relation qualifies attention; the selected participant supplies its own pose."""
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace

import pytest

from toposync.runtime.pipelines.execution import PipelineRuntimeDependencies
from toposync.runtime.pipelines.runtime import Lifecycle
from toposync_ext_ptz_attention.framing import target_image_seed
from toposync_ext_ptz_attention.pipelines import PtzAttentionRequestRuntime
from toposync_ext_vision.processing.tasks.spatial_relation_event import VisionSpatialRelationEventRuntime
from test_framing import observed_group, observation
from test_panorama_attention import environment, panorama_profile


async def relation_packet(monkeypatch, variant=None):
    monkeypatch.setattr("toposync_ext_vision.processing.tasks.spatial_relation_event.time.time", lambda: 1000.)
    packet, originals = await observed_group(variant)
    for member, original in zip(packet.payload["subject"]["members"], originals):
        for mapping in (member["mapping"], original.payload["mapping"]):
            mapping.update(quality={"status": "ready"}, projection_model="panorama_ray_ground_v1")
    relation = VisionSpatialRelationEventRuntime({
        "required_categories": {"observer": ["person"], "context": ["vehicle"]},
        "dwell_seconds": 0, "update_interval_seconds": 0,
    })
    outputs = await relation.process_packet(packet, None)
    assert len(outputs) == 1
    return outputs[0], originals


@pytest.mark.asyncio
async def test_relation_preserves_selected_members_pose_separately_from_compact_annotations(monkeypatch):
    packet, originals = await relation_packet(monkeypatch, "older_frame")
    subject = packet.payload["subject"]
    assert subject["type"] == "spatial_relation_event"
    assert subject["matched_member_event_ids"] == ["person", "vehicle"]
    assert [item["role"] for item in subject["members"]] == ["observer", "context"]
    for member, original in zip(subject["members"], originals):
        assert member["mapping"] == original.payload["mapping"]
        assert member["capture_evidence"] == original.payload["capture_evidence"]
    for member in packet.payload["image_evidence"]["annotations"]:
        assert "visual_localization" not in member["mapping"]
    originals[0].payload["mapping"].clear()
    assert subject["members"][0]["mapping"], "Published evidence must own its snapshot"


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", [None, "older_frame", "resized"])
async def test_relation_focuses_participant_with_own_pose_and_keeps_scenario_identity(monkeypatch, variant):
    packet, originals = await relation_packet(monkeypatch, variant)
    before = deepcopy(packet.payload)
    clock, _, services, _, _, _, store, controller = environment()
    submitted = []

    async def submit(intent, *, observation_packet):
        submitted.append((intent, observation_packet))

    monkeypatch.setattr(controller, "submit_intent", submit)
    runtime = PtzAttentionRequestRuntime({"profile_id": "front_attention", "event_type": "low",
        "target_member_role": "observer"}, PipelineRuntimeDependencies(services=services), controller)
    try:
        await runtime.process_packet(packet, SimpleNamespace(pipeline_name="events", node_id="attention"))
        intent, seed_packet = submitted[0]
        assert intent.event_id == packet.payload["event_id"]
        assert intent.target.world_envelope is None
        assert intent.target.world_anchor.model_dump(exclude_none=True) == originals[0].payload["world_anchor"]
        assert intent.framing_observation == observation(originals[0])
        assert intent.group_member_event_ids is None
        assert intent.event_evidence["matched_member_event_ids"] == ["person", "vehicle"]
        seed = target_image_seed(seed_packet, intent.framing_observation, now=clock())
        assert (seed is not None) == (variant != "older_frame")
        assert packet.payload == before, "The storage branch must retain the original scenario"
    finally:
        await controller.shutdown()
        store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["unknown_geometry", "private", "missing_role", "wrong_member",
    "inactive", "active_list", "duplicate_role", "malformed_id", "epoch", "source", "future", "pose_capture", "no_world", "image_relation"])
async def test_unqualified_participant_never_falls_back_to_pair_center(monkeypatch, failure):
    packet, _ = await relation_packet(monkeypatch, failure if failure in {"private", "unknown_geometry"} else None)
    members = packet.payload["subject"]["members"]
    person = members[0]
    if failure == "missing_role": person.pop("role")
    elif failure == "wrong_member": person["event_id"] = "unrelated"
    elif failure == "inactive": person["active"] = False
    elif failure == "active_list": packet.payload["spatial_relation_event"]["active_member_event_ids"] = ["vehicle"]
    elif failure == "duplicate_role": members[1]["role"] = "observer"
    elif failure == "malformed_id": person["event_id"] = []
    elif failure == "epoch": person["image_observation"]["frame_reference"]["generation"] += 1
    elif failure == "source": person["image_observation"]["frame_reference"]["source_id"] = "zoom"
    elif failure == "future": person["image_observation"]["frame_reference"]["sequence"] += 1
    elif failure == "pose_capture": person["mapping"]["visual_localization"]["capture_evidence"]["sequence"] += 1
    elif failure == "no_world": person.pop("world_anchor")
    elif failure == "image_relation": packet.payload["spatial_relation_event"]["coordinate_space"] = "image"
    _, camera, services, _, calls, _, store, controller = environment()
    runtime = PtzAttentionRequestRuntime({"profile_id": "front_attention", "event_type": "low",
        "target_member_role": "observer"}, PipelineRuntimeDependencies(services=services), controller)
    try:
        await runtime.process_packet(packet, SimpleNamespace(pipeline_name="events", node_id="attention"))
        assert not calls and camera.acquires == 0
        assert not controller._runtime_for(store.list_profiles()[0]).events
        assert any(item.reason == "target_missing_or_invalid" for item in store.list_decisions()[0])
    finally:
        await controller.shutdown()
        store.close()


@pytest.mark.asyncio
async def test_vehicle_updates_do_not_invalidate_or_refresh_selected_person_and_close_is_delivered(monkeypatch):
    packet, _ = await relation_packet(monkeypatch, "older_frame")
    clock, _, services, state, _, _, store, controller = environment()
    monkeypatch.setattr("toposync_ext_ptz_attention.pipelines.time.time", clock)
    state["revision"] = 3
    profile = panorama_profile(mode="shadow", follow_view_updates=True, candidate_confirm_seconds=.1)
    store.replace_profile(profile)
    runtime = PtzAttentionRequestRuntime({"profile_id": profile.id, "event_type": "low",
        "target_member_role": "observer"}, PipelineRuntimeDependencies(services=services), controller)
    context = SimpleNamespace(pipeline_name="events", node_id="attention")
    try:
        await runtime.process_packet(packet, context)
        tracked = next(iter(controller._runtime_for(profile).events.values()))
        assert tracked.resolved.panorama.framing == tracked.intent.framing_observation
        seen = tracked.last_seen_monotonic
        clock.advance(.2)
        await runtime.process_packet(replace(packet, lifecycle=Lifecycle.UPDATE), context)
        assert not tracked.following_invalid_reason
        assert tracked.last_seen_monotonic == seen
        assert tracked.intent.capture_evidence["sequence"] == 3
        await runtime.process_packet(replace(packet, lifecycle=Lifecycle.CLOSE), context)
        assert not tracked.open
    finally:
        await controller.shutdown()
        store.close()


@pytest.mark.asyncio
async def test_static_request_does_not_refresh_old_person_with_newer_relation_publication(monkeypatch):
    packet, _ = await relation_packet(monkeypatch, "older_frame")
    clock, _, services, _, calls, _, store, controller = environment()
    monkeypatch.setattr("toposync_ext_ptz_attention.pipelines.time.time", clock)
    profile = panorama_profile(mode="shadow", stale_timeout_seconds=1)
    store.replace_profile(profile)
    runtime = PtzAttentionRequestRuntime({"profile_id": profile.id, "event_type": "low",
        "target_member_role": "observer"}, PipelineRuntimeDependencies(services=services), controller)
    clock.advance(2)
    try:
        await runtime.process_packet(replace(packet, created_at=clock()), SimpleNamespace(pipeline_name="events", node_id="attention"))
        assert not calls
        assert not controller._runtime_for(profile).events
        assert any(item.reason == "observation_expired" for item in store.list_decisions()[0])
    finally:
        await controller.shutdown()
        store.close()
