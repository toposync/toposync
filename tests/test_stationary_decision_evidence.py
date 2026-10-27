"""Decision evidence stays per subject, bounded, and separate from event admission."""
import asyncio
from types import SimpleNamespace

from toposync.runtime.pipelines.operators_core import StationaryEventRuntime
from toposync.runtime.pipelines.runtime import Lifecycle, Packet
from toposync.runtime.pipelines.inspection import InspectionVisual


def test_brief_vehicle_motion_can_merge_without_masking_sustained_departure():
    async def scenario(merge_gap):
        runtime = StationaryEventRuntime({"require_arrival": False, "min_stationary_seconds": 5,
            "min_valid_samples": 3, "close_after_moving_seconds": .75,
            "merge_moving_gap_seconds": merge_gap, "max_stationary_distance_m": .35})
        async def observe(at, stopped):
            return await runtime.process_packet(Packet.create(stream_id="front", lifecycle=Lifecycle.UPDATE,
                payload={"frame_ts": at, "subject": {"id": "vehicle"}, "world": {"x": 0., "z": 0.},
                    "velocity": {"valid": True, "stopped": stopped, "speed_mps": .01 if stopped else 1.}}), None)
        assert await observe(1, True) == []
        assert await observe(3, True) == []
        opened = await observe(6, True)
        assert opened[0].lifecycle == Lifecycle.OPEN
        assert await observe(7, False) == []
        brief = await observe(8, False)
        recovered = await observe(8.2, True)
        if merge_gap == 0:
            assert brief[0].lifecycle == Lifecycle.CLOSE
            assert recovered == []
        else:
            assert brief == []
            assert recovered[0].lifecycle == Lifecycle.UPDATE
            assert recovered[0].payload["subject"]["id"] == opened[0].payload["subject"]["id"]
            assert recovered[0].payload["stationary_event"]["reason"] == "merged_moving_gap"
            assert recovered[0].payload["stationary_event"]["stationary_seconds"] == 5
            assert await observe(9, False) == []
            departure = await observe(11, False)
            assert departure[0].lifecycle == Lifecycle.CLOSE
    asyncio.run(scenario(0))
    asyncio.run(scenario(1.25))


def test_stationary_restarts_are_visible_without_emitting_unconfirmed_events():
    async def scenario():
        observations = []
        context = SimpleNamespace(inspection_active=lambda: True,
            inspect=lambda status, packet, **values: observations.append((status, packet, values)))
        runtime = StationaryEventRuntime({"require_arrival": False, "min_stationary_seconds": 2,
            "min_valid_samples": 3, "stopped_field": ""})
        def packet(at, speed, subject="person"):
            return Packet.create(stream_id="front", lifecycle=Lifecycle.UPDATE, payload={
                "frame_ts": at, "subject": {"id": subject}, "world": {"x": 0., "z": 0.},
                "velocity": {"valid": True, "speed_mps": speed}})
        for at, speed in [(1, 0.), (2, 0.), (3, 2.), (4, 0.), (5, 0.)]:
            assert await runtime.process_packet(packet(at, speed), context) == []
        opened = await runtime.process_packet(packet(6, 0.), context)
        assert len(opened) == 1 and opened[0].lifecycle == Lifecycle.OPEN
        detail = opened[0].payload["stationary_event"]
        assert detail["candidate_since"] == 4 and detail["stationary_seconds"] == 2
        assert any(x["reason"] == "moving" and x["at"] == 3 for x in detail["decision_history"])
        for _, _, value in observations:
            visual = InspectionVisual.model_validate(value["visuals"][0])
            assert visual.subject_id == "person" and not visual.points
        last = observations[-1][2]
        assert last["reason"] == "confirmed" and last["visuals"][0]["properties"]["sample_count"] == 3
        for index in range(7, 50):
            await runtime.process_packet(packet(index, 2. if index % 2 else 0., "other"), context)
        assert len(runtime._state_by_key[("front", "", "other")].decision_history) <= 8
        assert runtime._state_by_key[("front", "", "person")].candidate_since == 4
        assert detail["decision_history"][-1]["reason"] != "confirmed", "Saved history must not mutate with runtime"
    asyncio.run(scenario())
