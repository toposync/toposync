"""A measured position near an area edge is neither an exit nor a missing projection."""

import asyncio
from dataclasses import replace
import time

import pytest

from test_camera_area_occurrences import AREA
from test_camera_line_crossing import Store
from test_mapped_visit_association import mapped_packet
from toposync.runtime.config_store import Composition
from toposync.runtime.pipelines.execution import PipelineRuntimeDependencies
from toposync.runtime.pipelines.runtime import Lifecycle
from toposync_ext_cameras.area_events import AreaOccurrenceRuntime


def runtime(**options):
    area = {**AREA, "id": "pool"}
    composition = Composition.model_validate({
        "id": "ground", "name": "Ground", "elements": [{
            "id": area["id"], "name": area["name"], "type": "com.toposync.structural.area",
            "props": {"vertices": area["points"]},
        }],
    })
    return AreaOccurrenceRuntime(
        {"composition_id": "ground", "area": area, "visit_continuity_seconds": 30, **options},
        PipelineRuntimeDependencies(config_store=Store(composition)),
    )


def observation(timestamp, x):
    packet = mapped_packet("a", timestamp, radius=0.10)
    payload = packet.payload
    payload["capture_evidence"]["published_at"] = time.time()
    payload["frame_ts"] = timestamp
    payload["world"] = {"x": x, "z": 1.0}
    payload["subject"]["world_anchor"] = payload["vision"]["tracks"][0]["world_anchor"] = payload["world"]
    return packet


def run(operator, *packets):
    async def scenario():
        return [event for packet in packets for event in await operator.process_packet(packet, None)]

    return asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["presence", "entry"])
def test_edge_jitter_preserves_one_visit_and_clear_crossings_still_work(mode):
    positions = [2.5, 2.01, 1.5, 1.5, 2.01, 1.5, 1.99, 2.5, 2.01, 1.5, 1.5]
    events = run(runtime(mode=mode), *(observation(t, x) for t, x in enumerate(positions)))
    first, exit_event, second = [event for event in events if event.lifecycle != Lifecycle.UPDATE]
    assert first.lifecycle == second.lifecycle == Lifecycle.OPEN
    assert exit_event.lifecycle == Lifecycle.CLOSE
    assert first.stream_id == exit_event.stream_id != second.stream_id
    assert first.payload["area_occurrence"]["started_at"] == 2
    assert exit_event.payload["area_occurrence"]["status"] == "left_area"
    assert exit_event.payload["area_occurrence"]["last_evidence_at"] == 5
    assert second.payload["area_occurrence"]["visits"]["count"] == 2


@pytest.mark.parametrize("x", [1.90, 2.01, 2.10])
def test_support_touching_either_side_cannot_establish_entry(x):
    assert not run(runtime(), observation(0, x), observation(1, x))
    assert not run(runtime(mode="entry"), observation(0, x), observation(1, 1.5), observation(2, 1.5))
    packet = observation(0, x)
    packet.payload["association"] = {"position": [x, 1.0], "position_error_metres": 0.1}
    [classified] = run(runtime(visit_continuity_seconds=None, classify_only=True), packet)
    area = classified.payload["area_observation"]
    assert area["inside"] is None and area["at_boundary"] is True


@pytest.mark.parametrize("mode", ["entry", "presence"])
def test_margin_during_confirmation_preserves_crossing_but_restarts_duration(mode):
    samples = []
    for index, x in enumerate([2.5, 1.5, 1.99, 1.5, 1.5, 1.5]):
        packet = observation(index / 2, x)
        packet.payload["capture_evidence"]["sequence"] = index + 1
        samples.append(packet)
    [event] = run(runtime(mode=mode), *samples)
    assert event.lifecycle == Lifecycle.OPEN
    assert event.payload["area_occurrence"]["started_at"] == 1.5
    assert event.payload["area_occurrence"]["duration_seconds"] == 1
    assert not event.payload["subject"]["initial_inventory"]


def test_edge_does_not_extend_crossing_evidence_or_change_legacy_graphs():
    samples = [observation(0, 2.5), observation(4, 2.01), observation(6, 1.5), observation(7, 1.5)]
    assert not run(runtime(mode="entry"), *samples)
    [entry] = run(runtime(mode="entry", visit_continuity_seconds=None), *samples)
    assert entry.lifecycle == Lifecycle.OPEN


@pytest.mark.parametrize("fault", ["extrapolated", "predicted", "missing", "moving", "stale", "inconsistent", "conflict"])
def test_invalid_projection_cannot_supply_or_bridge_an_entry(fault):
    outside = observation(0, 2.5)
    packet = observation(1, 2.5)
    payload = packet.payload
    metadata = payload["vision"]["tracks"][0]["metadata"]
    if fault == "extrapolated":
        metadata["world_projection"]["extrapolated"] = True
    elif fault == "predicted":
        metadata["observation_state"] = "predicted"
    elif fault == "missing":
        metadata.pop("world_projection")
    elif fault == "moving":
        packet = replace(packet, metadata={"ptz_geometry_safe": False})
    elif fault == "stale":
        payload["subject"]["source_anchor"] = {"capture_evidence": {"sequence": 99}}
    elif fault == "inconsistent":
        payload["world"] = {"x": 2.4, "z": 1.0}
    elif fault == "conflict":
        payload["subject"]["world_anchor"] = {"x": 1.5, "z": 1.0}
    assert not run(runtime(mode="entry"), outside, packet, observation(2, 1.5), observation(3, 1.5))
