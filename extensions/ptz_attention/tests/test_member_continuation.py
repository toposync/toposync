"""Observation updates may sustain an admitted interest, never create one."""
import asyncio
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace

import pytest

from toposync.runtime.pipelines.execution import PipelineRuntimeDependencies
from toposync.runtime.pipelines.operators_merge import _qualified_packet
from toposync.runtime.pipelines.runtime import Lifecycle
from toposync_ext_ptz_attention.pipelines import PtzAttentionRequestRuntime
from test_panorama_attention import environment, panorama_profile, complete_retarget
from test_pipeline_api_plugin import MutableConfigStore, attention_pipeline
from test_relation_framing import relation_packet


async def setup(monkeypatch, *, mode="shadow", following=True):
    relation, originals = await relation_packet(monkeypatch)
    clock, camera, services, state, calls, _, store, controller = environment(mode=mode, qualified=True, blocked=True)
    monkeypatch.setattr("toposync_ext_ptz_attention.pipelines.time.time", clock)
    state["revision"] = 3
    profile = panorama_profile(mode=mode, follow_view_updates=following, candidate_confirm_seconds=.1,
        close_grace_seconds=2, max_focus_seconds=5, same_head_observer_acknowledged=True)
    store.replace_profile(profile)
    runtime = PtzAttentionRequestRuntime({"profile_id": profile.id, "event_type": "low",
        "target_member_role": "observer"}, PipelineRuntimeDependencies(services=services,
            config_store=MutableConfigStore([attention_pipeline("front")])), controller)
    context = SimpleNamespace(pipeline_name="events", node_id="attention")
    return clock, camera, calls, store, controller, profile, runtime, context, relation, originals[0]


def observation(packet, clock, sequence, *, x=.5, lifecycle=Lifecycle.UPDATE):
    value = deepcopy(packet)
    value.payload["world_anchor"]["x"] = x
    value.payload["subject"]["bbox01"] = [.1+x/10, .1, .3+x/10, .5]
    for capture in (value.payload["capture_evidence"],
                    value.payload["mapping"]["visual_localization"]["capture_evidence"],
                    value.artifacts["main"].metadata["image_geometry"]["capture_evidence"]):
        capture.update(sequence=sequence, published_at=clock())
    return _qualified_packet(replace(value, lifecycle=lifecycle, created_at=clock()), "observations")


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["shadow", "live_panorama"])
async def test_walking_updates_shared_destination_after_relation_closes_without_extending_deadline(monkeypatch, mode):
    clock, camera, calls, store, controller, profile, runtime, context, relation, person = await setup(monkeypatch, mode=mode)
    try:
        await runtime.process_packet(_qualified_packet(relation, "eligibility"), context)
        clock.advance(.2)
        await controller.tick_once()
        await asyncio.sleep(0)
        tracked = next(iter(controller._runtime_for(profile).events.values()))
        assert tracked.intent.target_member_event_id == "person"
        await runtime.process_packet(replace(relation, lifecycle=Lifecycle.CLOSE), context)
        closed_at = clock()
        for seq in [5, 6, 7]:
            clock.advance(.3)
            await runtime.process_packet(observation(person, clock, seq, x=.5+seq/10), context)
            tracked = controller._runtime_for(profile).events[tracked.intent.key]
            assert tracked.open
            assert tracked.intent.event_id == relation.payload["event_id"]
            assert tracked.intent.framing_observation.sequence == seq
            assert tracked.qualification_closed_monotonic == closed_at
        if mode == "live_panorama":
            assert len(calls) == 1
            assert calls[0]["target_provider"]()["framing"]["sequence"] == 7
            assert calls[0]["target_image_provider"]() is not None
        clock.advance(1.2)
        if mode == "live_panorama":
            with pytest.raises(RuntimeError, match="following_observation_expired"):
                calls[0]["target_provider"]()
        await runtime.process_packet(observation(person, clock, 8), context)
        await controller.tick_once()
        assert not tracked.open
        assert not tracked.observation_expired, "Expired eligibility cannot be revived by the same person"
        assert tracked.intent.framing_observation.sequence == 7
    finally:
        await controller.shutdown()
        store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["before_eligibility", "other_person", "other_category", "other_source", "other_epoch", "other_node", "following_disabled"])
async def test_observation_stream_never_creates_or_steals_attention(monkeypatch, case):
    clock, camera, calls, store, controller, profile, runtime, context, relation, person = await setup(monkeypatch, following=case != "following_disabled")
    try:
        if case != "before_eligibility":
            await runtime.process_packet(relation, context)
        before = {key: value.intent.model_dump() for key, value in controller._runtime_for(profile).events.items()}
        raw = observation(person, clock, 5)
        if case == "other_person":
            raw.payload["event_id"] = raw.payload["subject"]["id"] = "someone_else"
        elif case == "other_category": raw.payload["subject"]["category"] = "vehicle"
        elif case == "other_source": raw.payload["source"]["source_id"] = "zoom"
        elif case == "other_epoch": raw.payload["capture_evidence"]["generation"] += 1
        elif case == "other_node": context = SimpleNamespace(pipeline_name="events", node_id="another")
        clock.advance(.1)
        await runtime.process_packet(raw, context)
        after = {key: value.intent.model_dump() for key, value in controller._runtime_for(profile).events.items()}
        assert after == before
        assert camera.acquires == 0 and not calls
    finally:
        await controller.shutdown()
        store.close()


@pytest.mark.asyncio
async def test_lost_observation_reacquires_with_same_deadline_and_duplicate_close_never_renews_it(monkeypatch):
    clock, _, _, store, controller, profile, runtime, context, relation, person = await setup(monkeypatch)
    profile = profile.model_copy(update={"stale_timeout_seconds": .5})
    store.replace_profile(profile)
    try:
        await runtime.process_packet(relation, context)
        clock.advance(.1)
        await runtime.process_packet(replace(relation, lifecycle=Lifecycle.CLOSE), context)
        closed_at = clock()
        clock.advance(.6)
        await controller.tick_once()
        tracked = next(iter(controller._runtime_for(profile).events.values()))
        assert tracked.observation_expired
        await runtime.process_packet(observation(person, clock, 5), context)
        tracked = controller._runtime_for(profile).events[tracked.intent.key]
        assert tracked.open and not tracked.observation_expired
        assert tracked.qualification_closed_monotonic == closed_at
        await runtime.process_packet(replace(relation, lifecycle=Lifecycle.CLOSE), context)
        assert tracked.qualification_closed_monotonic == closed_at
        clock.advance(1.5)
        await runtime.process_packet(observation(person, clock, 6), context)
        await controller.tick_once()
        assert not tracked.open and not tracked.observation_expired
    finally:
        await controller.shutdown()
        store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["mapping", "geometry", "changed_member"])
async def test_unqualified_updates_cannot_sustain_continuation(monkeypatch, failure):
    clock, _, _, store, controller, profile, runtime, context, relation, person = await setup(monkeypatch)
    try:
        await runtime.process_packet(relation, context)
        tracked = next(iter(controller._runtime_for(profile).events.values()))
        original = tracked.last_seen_monotonic
        clock.advance(.1)
        raw = observation(person, clock, 5)
        if failure == "mapping": raw.payload.pop("mapping")
        elif failure == "geometry": raw.artifacts["main"].metadata.clear()
        else:
            raw = deepcopy(relation)
            member = raw.payload["subject"]["members"][0]
            member["event_id"] = "replacement"
            raw.payload["subject"]["matched_member_event_ids"] = ["replacement", "vehicle"]
            raw.payload["spatial_relation_event"]["matched_member_event_ids"] = ["replacement", "vehicle"]
            raw.payload["spatial_relation_event"]["active_member_event_ids"] = ["replacement", "vehicle"]
            raw = replace(raw, lifecycle=Lifecycle.UPDATE)
        await runtime.process_packet(raw, context)
        assert tracked.last_seen_monotonic == original
        assert tracked.following_invalid_reason
        assert tracked.intent.target_member_event_id == "person"
    finally:
        await controller.shutdown()
        store.close()


@pytest.mark.asyncio
async def test_late_older_member_delivery_neither_rewinds_nor_invalidates_current_observation(monkeypatch):
    clock, _, _, store, controller, profile, runtime, context, relation, person = await setup(monkeypatch)
    try:
        await runtime.process_packet(relation, context)
        tracked = next(iter(controller._runtime_for(profile).events.values()))
        clock.advance(.1)
        await runtime.process_packet(observation(person, clock, 5), context)
        before = tracked.intent.model_dump()
        seen = tracked.last_seen_monotonic
        clock.advance(.1)
        await runtime.process_packet(observation(person, clock, 3), context)
        assert tracked.intent.model_dump() == before
        assert tracked.last_seen_monotonic == seen and not tracked.following_invalid_reason
    finally:
        await controller.shutdown()
        store.close()


@pytest.mark.asyncio
async def test_delayed_relation_cannot_invalidate_newer_participant_observation(monkeypatch):
    clock, _, _, store, controller, profile, runtime, context, relation, person = await setup(monkeypatch)
    try:
        await runtime.process_packet(relation, context)
        clock.advance(.1)
        await runtime.process_packet(observation(person, clock, 5), context)
        tracked = next(iter(controller._runtime_for(profile).events.values()))
        before = tracked.intent.model_dump()
        seen = tracked.last_seen_monotonic
        clock.advance(.1)
        await runtime.process_packet(replace(relation, lifecycle=Lifecycle.UPDATE), context)
        assert tracked.intent.model_dump() == before
        assert tracked.last_seen_monotonic == seen and not tracked.following_invalid_reason
    finally:
        await controller.shutdown()
        store.close()


@pytest.mark.asyncio
async def test_participant_observations_cannot_keep_acquisition_alive_past_attention_limit(monkeypatch):
    clock, _, calls, store, controller, profile, runtime, context, relation, person = await setup(monkeypatch, mode="live_panorama")
    profile = profile.model_copy(update={"settle_timeout_seconds": 10})
    store.replace_profile(profile)
    try:
        await runtime.process_packet(relation, context)
        clock.advance(.2)
        await controller.tick_once()
        await asyncio.sleep(0)
        for sequence in range(5, 11):
            clock.advance(.9)
            await runtime.process_packet(observation(person, clock, sequence), context)
            await controller.tick_once()
        tracked = next(iter(controller._runtime_for(profile).events.values()))
        assert not tracked.open and not tracked.observation_expired
        with pytest.raises(RuntimeError, match="following_observation_expired"):
            calls[0]["target_provider"]()
        clock.advance(.1)
        await runtime.process_packet(observation(person, clock, 11), context)
        assert not tracked.open and not tracked.observation_expired
    finally:
        await controller.shutdown()
        store.close()


@pytest.mark.asyncio
async def test_higher_priority_still_preempts_continuation_during_acquisition(monkeypatch):
    from test_panorama_attention import event
    clock, camera, calls, store, controller, profile, runtime, context, relation, person = await setup(monkeypatch, mode="live_panorama")
    try:
        await runtime.process_packet(relation, context)
        clock.advance(.2)
        await controller.tick_once()
        await asyncio.sleep(0)
        old_task = controller._runtime_for(profile).navigation_task
        await runtime.process_packet(replace(relation, lifecycle=Lifecycle.CLOSE), context)
        clock.advance(.2)
        await runtime.process_packet(observation(person, clock, 5), context)
        incoming = event(clock, name="urgent", kind="high", x=-.5).model_copy(update={
            "capture_evidence": dict(person.payload["capture_evidence"], sequence=6, published_at=clock())})
        await controller.submit_intent(incoming)
        clock.advance(.2)
        await controller.tick_once()
        await asyncio.sleep(0)
        assert old_task.done()
        await complete_retarget(controller)
        assert controller.status()[0].active_event_key.endswith(":urgent")
        assert len(calls) == 2 and camera.acquires == 1
    finally:
        await controller.shutdown()
        store.close()


@pytest.mark.asyncio
async def test_person_close_ends_continuation_and_late_updates_do_not_reopen_it(monkeypatch):
    clock, _, _, store, controller, profile, runtime, context, relation, person = await setup(monkeypatch)
    try:
        await runtime.process_packet(relation, context)
        tracked = next(iter(controller._runtime_for(profile).events.values()))
        clock.advance(.1)
        await runtime.process_packet(replace(relation, lifecycle=Lifecycle.CLOSE), context)
        raw = observation(person, clock, 5)
        await runtime.process_packet(raw, context)
        await runtime.process_packet(replace(raw, lifecycle=Lifecycle.CLOSE), context)
        assert not tracked.open and not tracked.observation_expired
        clock.advance(.1)
        await runtime.process_packet(observation(person, clock, 6), context)
        assert not tracked.open and tracked.intent.framing_observation.sequence == 5
    finally:
        await controller.shutdown()
        store.close()
