import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from toposync.runtime.notifications.events import EventBroadcaster
from toposync.runtime.pipelines.runtime import Lifecycle
from toposync_ext_ptz_attention.focus_events import FocusEventsRuntime


def decision(sequence, action="candidate_opened", **details):
    return dict(profile_id="street", pipeline_name="parking", action=action, reason="target_resolved",
                seq=sequence, details=dict(event_focus=True, occurrence_id="one", observation_id="first",
                area_id="north", subject_category="person", **details))


def source():
    return FocusEventsRuntime(dict(profile_id="street", pipeline_name="parking"),
                              SimpleNamespace(events=EventBroadcaster(max_queue_size=20)))


def test_only_one_detection_and_acknowledged_outbound_motion_share_the_number():
    runtime = source()
    record = decision(42, "intent_rejected")
    assert runtime.project({**record, "profile_id": "other"}) is None
    assert runtime.project({**record, "pipeline_name": "other"}) is None
    assert runtime.project({**record, "reason": "event_focus_replay"}) is None
    stage, detected = runtime.project(record)
    assert stage == "detected" and detected.payload["detection_number"] == 42
    assert "occurrence_id" not in detected.payload and "observation_id" not in detected.payload
    assert runtime.project(decision(43)) is None
    assert runtime.project(decision(44, "route_preparing")) is None
    evidence = dict(movement_observed=True, outbound_commands=1, acknowledged_commands=1, decision="move")
    for change in (dict(movement_observed=False), dict(acknowledged_commands=0),
                   dict(outbound_commands=0), dict(decision="guard")):
        assert runtime.project(decision(45, "focus_acquired", **(evidence | change))) is None
    arrival = decision(46, "focus_acquired", **evidence)
    assert source().project(arrival) is None
    stage, moved = runtime.project(arrival)
    assert stage == "moved" and moved.payload["detection_number"] == 42
    assert moved.stream_id != detected.stream_id and moved.payload["decision_sequence"] == 46
    assert runtime.project(arrival) is None
    assert runtime.project(decision(47, "route_completed", **evidence)) is None


def test_failed_return_does_not_hide_acknowledged_outbound_motion():
    runtime = source()
    runtime.project(decision(1808))
    evidence = dict(decision="move", movement_observed=True, outbound_commands=7, return_commands=1,
                    acknowledged_commands=8, arrival_verified=False, return_verified=False)
    fault = decision(1810, "fault", **evidence)
    assert runtime.project(decision(1809, "fault", **(evidence | {"acknowledged_commands": 1}))) is None
    stage, packet = runtime.project(fault)
    assert stage == "moved" and packet.payload["detection_number"] == 1808
    assert runtime.project(fault) is None
    assert runtime.project(decision(1811, "returned_home", **evidence)) is None


@pytest.mark.anyio
async def test_source_observes_live_decisions_and_releases_subscription_on_cancellation():
    runtime = source()
    context = SimpleNamespace(emit=AsyncMock(), metrics=Mock(), is_cancelled=lambda: False)
    events = runtime.controller.events
    events.unsubscribe = Mock(wraps=events.unsubscribe)
    task = asyncio.create_task(runtime.run(context))
    try:
        await asyncio.sleep(0)
        events.publish(dict(type="decision", decision=decision(80)))
        for _ in range(10):
            await asyncio.sleep(0)
            if context.emit.await_count == 2:
                break
        calls = context.emit.await_args_list
        assert [call.args[0].lifecycle for call in calls] == [Lifecycle.OPEN, Lifecycle.CLOSE]
        assert all(call.kwargs["port"] == "detected" for call in calls)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    events.unsubscribe.assert_called_once()
