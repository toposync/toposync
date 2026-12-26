"""The original activity and its single local notice do not depend on a PTZ visit."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import numpy as np
import pytest
from pydantic import ValidationError

from toposync.runtime.notifications.activity_media import ActivityMediaStore
from toposync.runtime.notifications.runtime import NotificationsRuntime
from toposync.runtime.pipelines.occurrence_sink import RecordOccurrenceConfig, RecordOccurrenceRuntime
from toposync.runtime.pipelines.runtime import Artifact, Lifecycle, Packet
from toposync.runtime.pipelines.storage import PipelineStorageManager, PipelineStorageSettings
from toposync.runtime.services import ServiceRegistry
from toposync_ext_ptz_attention.models import AttentionProfile
from toposync_ext_ptz_attention.pipelines import PtzAttentionRequestRuntime
from toposync_ext_ptz_attention.route_capture import original_confirmed
from toposync_ext_vision.activity_evidence import ActivityEvidenceRuntime
from toposync_ext_vision.processing.tasks.crop_objects import VisionCropObjectsRuntime


@asynccontextmanager
async def recording(tmp_path, *, write=None):
    storage = PipelineStorageManager(data_dir=tmp_path, files_dir=tmp_path / "files",
                                     settings=PipelineStorageSettings(min_free_bytes=1))
    history = NotificationsRuntime(data_dir=tmp_path)
    history.activity_media = ActivityMediaStore(storage)
    notices = []
    history.on_live_notification = notices.append
    services = ServiceRegistry()
    services.register("occurrences.register_recorder", history.register_occurrence_recorder)
    services.register("occurrences.unregister_recorder", history.unregister_occurrence_recorder)
    services.register("occurrences.record", history.record_occurrence)
    services.register("occurrences.capture", write or history.capture_occurrence)
    services.register("occurrences.capture_failed", history.capture_failed)
    services.register("occurrences.capture_confirmed", history.capture_confirmed)
    dependencies = SimpleNamespace(services=services)
    sink = RecordOccurrenceRuntime({
        "objective_id": "arrival", "title": "Arrival", "kind": "presence",
        "scope": {"camera_ids": ["front"], "area_ids": ["street"]},
        "notice": "in_app", "captures_enabled": True, "forward_lifecycle": True,
    }, dependencies)
    profile = AttentionProfile(
        id="arrival", name="Arrival", mode="shadow", camera_id="front", ptz_device_id="front",
        source_id="wide", composition_id="street", panorama_element_id="map",
        same_head_observer_acknowledged=True, equal_priority_policy="keep_current",
        attention_region=[{"x": 0, "z": 0}, {"x": 1, "z": 0}, {"x": 1, "z": 1}],
        home_target={"x": 0.6, "z": 0.3},
        event_policies=[{"event_type": "arrival", "route": {"job_id": "map", "route_id": "street", "route_revision": 1}}],
    )
    controller = SimpleNamespace(store=SimpleNamespace(get_profile=lambda _: profile), submit_intent=AsyncMock())
    operator = PtzAttentionRequestRuntime({"profile_id": profile.id}, dependencies, controller)
    activity = ActivityEvidenceRuntime()
    crop = VisionCropObjectsRuntime({"output_artifact_name": "activity_capture", "fallback_to_detections": False,
                                     "missing_policy": "pass_through", "use_segmentation": True})

    async def event(lifecycle=Lifecycle.OPEN, sequence=1, *, private=False, replay=False):
        packet = Packet.create(stream_id="event", lifecycle=lifecycle, metadata={"replay": replay},
            payload={"camera_id": "front", "event_id": "event", "event_type": "arrival",
                     "subject": {"id": "event", "type": "event", "category": "person",
                                 "visit_update_sequence": sequence + int(lifecycle == Lifecycle.CLOSE),
                                 "observation_state": "observing", "lifecycle": lifecycle.value,
                                 "bbox01": [0.1, 0.2, 0.7, 0.8], "started_ts": 100.0},
                     "world_anchor": {"x": 0.7, "z": 0.4}, "source": {"source_id": "wide"},
                     "media": {"ts": 100.0 + sequence / 10},
                     "capture_evidence": {"capture_instance": "capture", "generation": 1, "sequence": sequence}},
            artifacts={"main": Artifact("main", np.full((64, 64, 3), 160, dtype=np.uint8), private=private)})
        [cropped] = await crop.process_packet(packet, None)
        [observed] = await activity.process_packet(cropped, None)
        return observed

    async def attend(packet):
        await operator.process_packet(packet, SimpleNamespace(node_id="attention", pipeline_name="street"))
        return controller.submit_intent.await_args.args[0]

    await sink.prepare(None)
    try:
        yield SimpleNamespace(history=history, sink=sink, services=services, event=event, attend=attend, notices=notices)
    finally:
        await sink.shutdown()
        storage.close()


def test_live_lifecycle_does_not_replace_annotation_output():
    assert not RecordOccurrenceConfig().forward_lifecycle
    with pytest.raises(ValidationError):
        RecordOccurrenceConfig(forward_lifecycle=True, enrich=True)


def test_one_notice_before_original_commit_and_same_original_until_close(tmp_path):
    async def scenario():
        release = asyncio.Event()

        async def delayed_write(**values):
            await release.wait()
            return await run.history.capture_occurrence(**values)

        async with recording(tmp_path, write=delayed_write) as run:
            try:
                opened = await run.event()
                [packet] = await run.sink.process_packet(opened, None)
                intent = await run.attend(packet)
                assert intent.lifecycle == "open" and intent.original_capture is not None
                assert len(run.notices) == 1
                assert not await original_confirmed(run.services, intent)
                assert await run.sink.process_packet(opened, None) == []
            finally:
                release.set()
            await run.sink._capture_queue.join()
            assert await original_confirmed(run.services, intent)
            assert not await original_confirmed(ServiceRegistry(), intent)
            [update] = await run.sink.process_packet(await run.event(Lifecycle.UPDATE, 2), None)
            current = await run.attend(update)
            assert current.original_capture == intent.original_capture
            assert current.original_capture.frame_sequence == 1 and current.capture_evidence["sequence"] == 2
            assert await original_confirmed(run.services, current)
            for key, changed in (("capture_instance", "restart"), ("generation", 2), ("sequence", 0)):
                changed_capture = {**current.capture_evidence, key: changed}
                assert not await original_confirmed(run.services, current.model_copy(update={"capture_evidence": changed_capture}))
            reference = current.original_capture.reference
            detail = await run.history.get_occurrence(reference.occurrence_id, read_filter=lambda _: True)
            [notice], _ = await run.history.list(read_filter=lambda _: True)
            assert notice["payload"]["occurrence_id"] == detail["id"] == reference.occurrence_id
            assert notice["payload"]["occurrence_revision"] == detail["revision"]
            assert len(run.notices) == 1
            [image] = run.history.activity_media.page(detail["id"])["images"]
            assert image["available"] and image["evidence_id"] == reference.evidence_id
            for key, changed in (("participant_id", "different"), ("occurrence_id", "another"), ("privacy_revision", 2)):
                altered = {**update.payload, "occurrence_reference": {**update.payload["occurrence_reference"], key: changed}}
                if key == "participant_id":
                    altered["activity_observation"] = {**altered["activity_observation"], key: changed}
                assert (await run.attend(replace(update, payload=altered))).original_capture is None
            [close] = await run.sink.process_packet(await run.event(Lifecycle.CLOSE, 2), None)
            assert close.payload["occurrence_reference"]["occurrence_id"] == reference.occurrence_id
            assert (await run.attend(close)).lifecycle == "close"
            assert not await original_confirmed(run.services, current)
            assert len(run.notices) == 1
    asyncio.run(scenario())


def test_later_frame_cannot_impersonate_missing_original(tmp_path):
    async def scenario():
        async with recording(tmp_path) as run:
            [opened] = await run.sink.process_packet(await run.event(private=True), None)
            first = await run.attend(opened)
            [update] = await run.sink.process_packet(await run.event(Lifecycle.UPDATE, 7), None)
            current = await run.attend(update)
            await run.sink._capture_queue.join()
            assert current.original_capture == first.original_capture
            identifier = first.original_capture.reference.occurrence_id
            [image] = run.history.activity_media.page(identifier)["images"]
            assert image["available"] and image["frame_sequence"] == 7
            assert not await original_confirmed(run.services, current)
            assert len(run.notices) == 1
    asyncio.run(scenario())


@pytest.mark.parametrize("condition", ["private", "write_refused", "subject_not_bound", "replay"])
def test_unconfirmed_capture_leaves_history_intact(tmp_path, condition):
    async def scenario():
        write = AsyncMock(side_effect=OSError("refused")) if condition == "write_refused" else None
        async with recording(tmp_path, write=write) as run:
            source = await run.event(private=condition == "private", replay=condition == "replay")
            if condition == "subject_not_bound":
                source.artifacts["activity_capture"].metadata.pop("subject_evidence_id")
            outputs = await run.sink.process_packet(source, None)
            await run.sink._capture_queue.join()
            if condition == "replay":
                assert outputs == [] and not run.notices
                return
            [packet] = outputs
            intent = await run.attend(packet)
            assert not await original_confirmed(run.services, intent)
            identifier = packet.payload["occurrence_reference"]["occurrence_id"]
            document = await run.history.get_occurrence(identifier, read_filter=lambda _: True)
            assert document["status"] == "OPEN" and len(run.notices) == 1
    asyncio.run(scenario())


@pytest.mark.parametrize("condition", ["privacy", "expiry", "removed", "lost_file", "interrupted"])
def test_recheck_before_departure_uses_live_history_and_media(tmp_path, monkeypatch, condition):
    async def scenario():
        async with recording(tmp_path) as run:
            [packet] = await run.sink.process_packet(await run.event(), None)
            intent = await run.attend(packet)
            await run.sink._capture_queue.join()
            assert await original_confirmed(run.services, intent)
            identifier = intent.original_capture.reference.occurrence_id
            document = await run.history.get_occurrence(identifier, read_filter=lambda _: True)
            if condition == "privacy":
                await run.history.revoke_occurrence_enrichment(identifier, expected_revision=document["revision"])
            elif condition == "expiry":
                monkeypatch.setattr("time.time", lambda: document["expires_at"] + 1)
            elif condition == "removed":
                await run.history.erase_occurrence(identifier, expected_revision=document["revision"])
                assert run.history.activity_media.page(identifier)["images"] == []
            elif condition == "lost_file":
                next(tmp_path.rglob("*.webp")).unlink()
            elif condition == "interrupted":
                await run.sink.shutdown()
            assert not await original_confirmed(run.services, intent)
            assert len(run.notices) == 1
    asyncio.run(scenario())
