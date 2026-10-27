"""Explain accepted pairs without borrowing another member's qualification."""
import asyncio

import pytest

from test_vision_group_events import _event_packet
from test_vision_spatial_relation_event import _group_packet, _near_members
from toposync.runtime.pipelines import Lifecycle
from toposync_ext_vision.processing.tasks.group_events import VisionGroupEventsRuntime
from toposync_ext_vision.processing.tasks.spatial_relation_event import VisionSpatialRelationEventRuntime


def test_group_keeps_each_members_qualification_snapshot():
    async def scenario():
        runtime = VisionGroupEventsRuntime({"mode": "session", "update_interval_seconds": 0})
        packet = _event_packet(1., "person")
        packet.payload["stationary_event"] = {"candidate_since": 1., "decision_history": [{"reason": "moving"}]}
        opened, = await runtime.process_packet(packet, None)
        packet.payload["stationary_event"]["decision_history"].clear()
        assert opened.payload["subject"]["members"][0]["stationary_event"]["decision_history"]
        updated, = await runtime.process_packet(_event_packet(2., "car", category="car"), None)
        members = {item["category"]: item for item in updated.payload["subject"]["members"]}
        assert members["person"]["stationary_event"]["candidate_since"] == 1.
        assert members["car"]["stationary_event"] is None
    asyncio.run(scenario())


@pytest.mark.parametrize("distance,change_pair,expected", [(2., False, True), (8., False, False), (2., True, False)])
def test_half_second_pair_confirmation_preserves_distance_and_identity(monkeypatch, distance, change_pair, expected):
    import toposync_ext_vision.processing.tasks.spatial_relation_event as module
    clock = [100.]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    async def scenario():
        runtime = VisionSpatialRelationEventRuntime({"dwell_seconds": .5})
        members = _near_members(distance=distance)
        for index, member in enumerate(members):
            member["stationary_event"] = {"stationary_seconds": 2 if index == 0 else 5}
        assert await runtime.process_packet(_group_packet(members=members), None) == []
        clock[0] += .25
        assert await runtime.process_packet(_group_packet(members=members), None) == []
        clock[0] += .25
        if change_pair:
            members[0]["event_id"] = "replacement"
        result = await runtime.process_packet(_group_packet(members=members), None)
        assert bool(result) is expected
        if expected:
            assert result[0].lifecycle == Lifecycle.OPEN
            relation = result[0].payload["spatial_relation_event"]
            decisions = relation["member_decisions"]
            assert set(decisions) == set(relation["matched_member_event_ids"])
            assert sorted(item["stationary_seconds"] for item in decisions.values()) == [2, 5]
            members[0]["stationary_event"]["stationary_seconds"] = 100
            assert sorted(item["stationary_seconds"] for item in decisions.values()) == [2, 5]
    asyncio.run(scenario())
