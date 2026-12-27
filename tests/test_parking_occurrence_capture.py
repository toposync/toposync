"""Only a confirmed visit of this episode can defer its terminal observation."""

import asyncio

import numpy as np
import pytest

from test_activity_media import media_store
from test_camera_parking_activity import person, vehicle
from test_camera_parking_continuity import ObservedScene
from test_camera_parking_focus import FocusScene
from toposync.runtime.notifications.runtime import NotificationsRuntime
from toposync.runtime.pipelines.execution import PipelineRuntimeDependencies
from toposync.runtime.pipelines.occurrence_sink import RecordOccurrenceRuntime
from toposync.runtime.pipelines.runtime import Lifecycle
from toposync_ext_cameras.pipeline_templates import build_parking_activity_graph
from toposync_ext_vision.activity_evidence import ActivityEvidenceRuntime
from toposync_ext_vision.processing.tasks.crop_objects import VisionCropObjectsRuntime


@pytest.mark.parametrize("owned,hold", [(False, False), (True, False), (True, True)])
def test_only_the_dispatched_visit_can_finish_its_photo_before_close(tmp_path, owned, hold):
    async def scenario():
        history = NotificationsRuntime(data_dir=tmp_path)
        history.activity_media = media_store(tmp_path)
        notices = []
        history.on_live_notification = notices.append
        scene = FocusScene() if hold else ObservedScene(optical=True, separation=.025)
        active = None
        for name, method in {
            "register_recorder": history.register_occurrence_recorder,
            "unregister_recorder": history.unregister_occurrence_recorder,
            "record": history.record_occurrence, "capture": history.capture_occurrence,
            "capture_failed": history.capture_failed, "capture_confirmed": history.capture_confirmed,
            "attach_capture": history.attach_capture,
        }.items():
            scene.services.register("occurrences." + name, method)
        scene.services.register("cameras.panorama.optical_visit_active", lambda **keys: keys == active)
        graph = build_parking_activity_graph(activity=scene.runtime.config.model_dump(mode="json"),
            detection_model_id="model", objective_id="arrival", profile_id="optical")
        nodes = {node["id"]: node["config"] for node in graph["nodes"]}
        sink = RecordOccurrenceRuntime(nodes["occurrence"], PipelineRuntimeDependencies(services=scene.services))
        crop = VisionCropObjectsRuntime(nodes["activity_capture"])
        activity = ActivityEvidenceRuntime(nodes["activity_evidence"])

        async def record(event):
            cropped, = await crop.process_packet(event, None)
            observed, = await activity.process_packet(cropped, None)
            admitted, = await sink.process_packet(observed, None)
            return admitted.payload

        await sink.prepare(None)
        try:
            for tick in range(5):
                events = await scene.feed(100 + tick / 2, vehicle(), person())
            opened, = events
            assert opened.lifecycle == Lifecycle.OPEN
            payload = await record(opened)
            await sink._capture_queue.join()
            reference = payload["occurrence_reference"]
            evidence = payload["activity_observation"]
            identifier = reference["occurrence_id"]
            assert await history.capture_confirmed(reference=reference, evidence=evidence)
            assert not await history.capture_confirmed(reference=reference, evidence=evidence, closed_member=True)
            original = await history.best_capture(identifier=identifier, read_filter=lambda _: True)
            assert original["source_id"] == "wide"
            active = dict(camera_id="one", source_id="wide",
                occupancy_id=payload["parking_activity"]["occupancy_id"],
                subject_id=evidence["episode_id"] if owned else "different-episode")
            if hold:
                scene.focus = dict(active, phase="moving", event_id=active["subject_id"])
            transition = await scene.feed(102.5, vehicle(), person(), epoch=1)
            if owned:
                assert not transition
            else:
                closed, = transition
                assert closed.lifecycle == Lifecycle.CLOSE
                await record(closed)
            photo = dict(reference=reference, evidence=evidence, attempt_id="attempt",
                capture=dict(camera_id="one", source_id="detail", capture_instance="second",
                    capture_generation=1, frame_sequence=91, observed_at=104.0, source_bbox01=[.2, .1, .6, .9]),
                image=np.full((48, 32, 3), 211, np.uint8))
            attachment = await scene.services.call("occurrences.attach_capture", **photo)
            if owned:
                assert attachment
                active = None
                if hold:
                    scene.focus["phase"] = "holding"
                    for tick in range(9):
                        events = await scene.feed(104 + tick / 2, vehicle(.2, "after"), person(), epoch=2)
                    updated, = events
                    assert updated.lifecycle == Lifecycle.UPDATE
                    admitted = await record(updated)
                    assert admitted["occurrence_reference"]["occurrence_id"] == identifier
                    assert admitted["activity_observation"]["episode_id"] == evidence["episode_id"]
                    assert admitted["parking_activity"]["observed_seconds"] == 6
                    scene.focus["phase"] = "returning"
                    assert not await scene.runtime.on_idle(scene.context)
                    scene.focus = None
                closed, = await scene.runtime.on_idle(scene.context)
                assert closed.lifecycle == Lifecycle.CLOSE
                await record(closed)
            else:
                assert attachment is None
            document = await history.get_occurrence(identifier, read_filter=lambda _: True)
            assert document["status"] == "CLOSE"
            assert evidence["observed_at"] == 102.0
            assert document["last_observed_at"] == (108. if hold else 102.)
            assert not await history.attach_capture(**photo)
            assert not await history.capture_confirmed(reference=reference, evidence=evidence)
            assert await history.capture_confirmed(reference=reference, evidence=evidence, closed_member=True)
            assert not await history.capture_confirmed(reference=reference, closed_member=True,
                evidence=dict(evidence, frame_sequence=evidence["frame_sequence"] + 1))
            assert not await history.capture_confirmed(evidence=evidence, closed_member=True,
                reference=dict(reference, privacy_revision=reference["privacy_revision"] + 1))
            best = await history.best_capture(identifier=identifier, read_filter=lambda _: True)
            assert best["id"] == (attachment if owned else original["id"])
            assert history.activity_media.read(identifier, original["id"])
            assert not notices and not history.occurrences.deliveries(identifier)
        finally:
            await sink.shutdown()
            history.activity_media.storage.close()
            history.store._conn.close()
    asyncio.run(scenario())
