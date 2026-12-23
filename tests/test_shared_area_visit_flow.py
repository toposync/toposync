"""Follow synthetic mapped tracks through the planned operators into a real history."""

import asyncio
import time
from types import SimpleNamespace

import pytest

from test_activity_pipeline import dependencies, settings
from test_automatic_observations import association, configuration, intent, registry
from test_config_store_external_edits import _create_store
from test_mapped_visit_association import mapped_packet
from toposync.runtime.config_store import Pipeline
from toposync.runtime.notifications import NotificationsRuntime
from toposync.runtime.notifications.occurrences import OccurrenceStore
from toposync.runtime.pipelines import PipelineGraphCompiler
from toposync.runtime.pipelines.occurrence_sink import RecordOccurrenceRuntime
from toposync.runtime.pipelines.runtime import Lifecycle
from toposync_ext_cameras.automatic import plan_observation
from toposync_ext_vision.association import AssociationStore
from toposync_ext_vision.association_runtime import observation_from_packet


def _observation(camera, timestamp, *, x=0.5, segment="first"):
    packet = mapped_packet(camera, timestamp, f"{camera}-{segment}")
    payload = packet.payload
    payload["capture_evidence"]["published_at"] = time.time()
    payload["source"]["clock_domain"] = "fixture"
    payload["source_stream_id"] = f"camera:{camera}"
    payload["frame_ts"] = timestamp
    payload["subject"]["world_anchor"] = payload["vision"]["tracks"][0]["world_anchor"] = {
        "x": x, "z": 0.5,
    }
    return packet.with_lifecycle(Lifecycle.UPDATE)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("notice", ["simulated", "in_app"])
def test_shared_area_keeps_one_visit_through_overlap_and_loss_of_all_views(tmp_path, reverse, notice, monkeypatch):
    async def scenario():
        now = 100.0
        monkeypatch.setattr("toposync_ext_vision.entity_activity.time", SimpleNamespace(monotonic=lambda: now))
        config = configuration()
        # Keep the observed exit inside the calibrated square, outside the smaller monitored area.
        config.compositions[0].elements[0].props["vertices"] = [
            {"x": x, "z": z} for x, z in ((0.2, 0.2), (0.8, 0.2), (0.8, 0.8), (0.2, 0.8))
        ]
        rule = intent("vision.presence", kind="physical_area", multiple=True,
                      association=association(), categories=["person"], minimum_duration_seconds=5)
        graph = plan_observation(intent=rule, configuration=config)["graph"]
        operators = registry()
        pipeline = PipelineGraphCompiler(operators).compile_pipeline(Pipeline(name="visits", graph=graph))
        history = NotificationsRuntime(data_dir=tmp_path / "history")
        services = dependencies(history)
        services.config_store = _create_store(tmp_path)
        await services.config_store.save_config(config)

        # Drive the compiled tail in graph order starting just after the two streams merge.
        nodes = {node.node_id: node for node in pipeline.nodes}
        tail = pipeline.topological_order[pipeline.topological_order.index("categories"):]
        categories, associator, classifier, activity, evidence = [
            operators.get(node.operator_id).runtime_factory(node.normalized_config, services)
            for node in (nodes[key] for key in tail)
        ]
        associator.store = AssociationStore(associator.config)
        delivered = []
        history.on_live_notification = delivered.append
        recorder = RecordOccurrenceRuntime(settings(notice=notice, scope={
            "camera_ids": ["a", "b"], "area_ids": ["garage"], "association_scope": "garage",
        }), services)
        await recorder.prepare(None)
        events = []

        async def record(visits):
            for visit in visits:
                for result in await evidence.process_packet(visit, None):
                    await recorder.process_packet(result, None)
                    events.append(result.payload["activity_observation"])

        async def emit(associated):
            for classified in await classifier.process_packet(associated, None):
                await record(await activity.process_packet(classified, None))

        async def observe(*packets):
            # Drive the production batch boundary explicitly, without waiting on wall-clock timers.
            batch = []
            for packet in reversed(packets) if reverse else packets:
                for filtered in await categories.process_packet(packet, None):
                    batch.append((filtered, observation_from_packet(filtered, associator.config)))
            await associator._flush(batch, SimpleNamespace(emit=emit, inspect=lambda *args, **kwargs: None))

        def read(identifier):
            return history.occurrences.get(identifier, read_filter=lambda _: True)

        try:
            # A covers [0,3] and B covers [2,5]. Neither would satisfy a five-second rule alone.
            for stamp in range(5):
                await observe(*[_observation(camera, stamp) for camera in ("a", "b")
                                if (camera == "a" and stamp <= 3) or (camera == "b" and stamp >= 2)])
            assert events == []
            await observe(_observation("b", 5))
            [opening] = events
            assert opening["lifecycle"] == "OPEN" and opening["observed_at"] == 5
            identifier = OccurrenceStore.identifier("garage", opening["episode_id"])
            first = read(identifier)
            assert first["started_at"] == 0 and first["duration_seconds"] == 5
            assert not first["coverage"]["gaps"]
            assert sorted(first["origins"]) == [["a", "a"], ["b", "b"]]

            # Only B provided the sample at confirmation. A still contributed to the visit.
            [by_camera], _ = history.occurrences.list(camera_id="a", read_filter=lambda _: True)
            assert by_camera["id"] == identifier
            # The origin alone cannot prove A captured the object at the time of B's sample.
            assert history.occurrences.list(
                camera_id="a", clock_domain="fixture", observed_after=5, read_filter=lambda _: True,
            )[0] == []

            # A's support margin touches the boundary. B is still observing, so this is no exit.
            boundary = _observation("a", 6, x=0.81)
            await observe(boundary)
            await observe(boundary.with_lifecycle(Lifecycle.CLOSE))
            visible = read(identifier)
            assert visible["active_origins"] == [["b", "b"]]
            assert not visible["coverage"]["gaps"] and visible["duration_seconds"] == 5

            # Neither camera confirms the subject for seven seconds.
            await observe(_observation("b", 12))
            interrupted, resumed = events[-2:]
            assert interrupted["observation_state"] == "interrupted"
            assert interrupted["observed_at"] == 5 and interrupted["evidence_id"] == opening["evidence_id"]
            assert resumed["observation_state"] == "observing" and resumed["observed_at"] == 12
            after = read(identifier)
            assert after["duration_status"] == "interrupted" and after["duration_seconds"] is None
            assert after["coverage"]["gaps"] and len(after["evidence"]) == 2

            # Simultaneous conflicting views in separate batches must not split the history.
            await observe(_observation("a", 13, segment="return"))
            conflict = [_observation("a", 14, x=0.9, segment="return"), _observation("b", 14, x=0.7)]
            for measurement in reversed(conflict) if reverse else conflict:
                await observe(measurement)
            now += 0.3
            await record(await activity.on_idle(None))
            assert read(identifier)["status"] != "CLOSE"

            # A later unopposed crossing must close even if the next observation is delayed.
            await observe(_observation("a", 15, x=0.9, segment="return"))
            now += 0.3
            await record(await activity.on_idle(None))
            closed = read(identifier)
            assert closed["status"] == "CLOSE" and closed["close_reason"] == "left_area"
            assert len(closed["participants"]) == len(closed["members"]) == 1
            assert all(member["closed"] for member in closed["members"].values())
            assert {item["camera_id"] for item in closed["evidence"].values()} == {"a", "b"}
            assert {item["episode_id"] for item in events} == {opening["episode_id"]}
            assert len(history.occurrences.deliveries(identifier)) == (1 if notice == "simulated" else 0)
            assert len(delivered) == (1 if notice == "in_app" else 0)
            assert len(history.list_sync()[0]) == 1

            for stamp in range(16, 22):
                await observe(_observation("a", stamp, segment="return"))
            assert [item["lifecycle"] for item in events if item["lifecycle"] != "UPDATE"] == [
                "OPEN", "CLOSE", "OPEN",
            ]
            assert events[-1]["episode_id"] != opening["episode_id"]
            assert events[-1]["started_at"] == 16
            assert len(history.list_sync()[0]) == 2
            assert len(delivered) == (2 if notice == "in_app" else 0)
        finally:
            await recorder.shutdown()

    asyncio.run(scenario())
