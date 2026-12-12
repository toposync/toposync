"""Real tracker-envelope -> core.notify -> TypeScript reader, without video/models."""

import asyncio
import json
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from toposync.runtime.pipelines.execution import PipelineRuntimeDependencies
from toposync.runtime.pipelines.operators_sinks import NotifyRuntime
from toposync.runtime.pipelines.runtime import Lifecycle, Packet
from toposync_ext_vision.pipelines.schemas import VisionTrackConfig
from toposync_ext_vision.processing.tasks.event_assembler import TrackEventAssembler, _EventState


def read_notification(notification, assertions):
    root = Path(__file__).resolve().parents[1]
    if not shutil.which("node") or not (root / "node_modules/typescript").is_dir():
        pytest.skip("Cross-language contract requires the existing frontend dependencies")
    script = """
const fs = require('node:fs'), vm = require('node:vm'), ts = require('typescript');
const source = fs.readFileSync('extensions/cameras/ui/src/notifications/humanObservation.ts', 'utf8');
const context = {exports:{}};
vm.runInNewContext(ts.transpileModule(source, {compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022}}).outputText, context);
const notification = JSON.parse(fs.readFileSync(0,'utf8'));
""" + assertions
    result = subprocess.run(["node", "-e", script], input=json.dumps(notification), text=True,
                            capture_output=True, cwd=root, check=True)
    return json.loads(result.stdout)


def test_tracker_parent_frame_survives_notify_projection_and_uncalibrated_reader():
    source = Packet.create(
        stream_id="camera-source", lifecycle=Lifecycle.UPDATE,
        payload={
            "camera_id": "camera-a", "source_stream_id": "camera-source",
            "capture_evidence": {"capture_instance": "capture", "generation": 1,
                                 "sequence": 1, "published_at": 1000},
            "vision": {"pose_media_ts": 42, "poses": [{"tracking_id": "track-a",
                "camera_id": "camera-a", "source_stream_id": "camera-source",
                "landmarks": [{"name": "left_wrist", "position": [0.4, 0.2], "provenance": "image_estimate"}]}]},
            "spatial": {"camera": {"status": "unavailable", "reason": "ground_calibration_required"}},
        },
    )
    source.payload["vision"]["pose_frame_packet_id"] = source.packet_id
    assembler = TrackEventAssembler(VisionTrackConfig())
    state = _EventState(event_id="actor-a", event_code="1", stream_id="event-stream",
                        source_stream_id=source.stream_id, correlation_id="correlation", label="person")
    child = assembler._build_event_packet(source, lifecycle=Lifecycle.UPDATE,
        object_data={"tracking_id": "track-a", "camera_id": "camera-a", "label": "person",
                     "score": 0.9, "bbox01": [0.1, 0.1, 0.6, 0.9]}, state=state)
    assert child.packet_id != source.packet_id
    assert child.parent_packet_id == source.packet_id
    assert child.payload["vision"]["poses"][0]["actor_subject_id"] == "actor-a"
    emitted = []

    async def upsert(**kwargs):
        emitted.append(kwargs)

    notify = NotifyRuntime({"notification_type": "com.toposync.cameras.human_observation",
        "update_interval_seconds": 0,
        "include_payload_paths": ["subject", "camera_id", "source_stream_id", "capture_evidence",
            "vision.poses", "vision.pose_media_ts", "vision.pose_frame_packet_id", "spatial.camera.status"]},
        PipelineRuntimeDependencies(notifications_upsert=upsert))
    asyncio.run(notify.process_packet(child, SimpleNamespace(pipeline_name="fixture", node_id="notify")))
    notification = {"id": "notification", "type": emitted[0]["type"], "title": "Fixture", "payload": emitted[0]["payload"]}
    models = read_notification(notification, """
const good = context.exports.readHumanObservation(notification, 1000100);
notification.payload.parent_packet_id = 'unrelated-frame';
const bad = context.exports.readHumanObservation(notification, 1000100);
process.stdout.write(JSON.stringify({good,bad}));
""")
    assert models["good"]["state"] == "current"
    assert models["good"]["actor"] == "actor-a"
    assert models["good"]["pose2D"][0]["name"] == "left_wrist"
    assert models["good"]["body"]["position"] is None
    assert models["bad"]["state"] == "unavailable"


@pytest.mark.parametrize("record_joints", [False, True])
@pytest.mark.parametrize("reference, origin, expected_clock", [
    ({"kind": "video_position", "recording_id": "fixture"}, 8, "video_position"),
    ({"kind": "host_observation"}, 1_790_000_000, "host_observation"),
    (None, 8, None),
    ({"kind": "video_position"}, 8, None),
])
def test_gesture_episode_survives_sqlite_reopen_with_explicit_joint_storage(
    tmp_path, record_joints, reference, origin, expected_clock,
):
    from toposync.runtime.notifications.runtime import NotificationsRuntime
    from test_vision_gestures import packet, runtime

    async def scenario():
        store = NotificationsRuntime(data_dir=tmp_path)
        ids = set()

        async def upsert(**kwargs):
            record = await store.upsert(**kwargs)
            ids.add(record["id"])
            return record

        paths = ["subject", "camera_id", "source_stream_id", "capture_evidence",
                 "vision.pose_frame_packet_id", "vision.pose_media_ts", "vision.gestures"]
        if record_joints:
            paths.append("vision.poses")
        notify = NotifyRuntime({"notification_type": "com.toposync.cameras.human_observation",
            "dedupe_by_occurrence": True, "include_payload_paths": paths, "historical_evidence_paths": ["vision.gestures.episode_history"],
            "update_interval_seconds": 0}, PipelineRuntimeDependencies(notifications_upsert=upsert))
        gesture = runtime(output_mode="annotate")
        frames = [(step / 5, "raised", Lifecycle.UPDATE if step else Lifecycle.OPEN) for step in range(11)]
        frames.append((2.1, "raised", Lifecycle.UPDATE))
        frames.extend((30 + step / 5, "point", Lifecycle.UPDATE) for step in range(11))
        frames.append((32.1, "point", Lifecycle.CLOSE))
        for offset, kind, lifecycle in frames:
            instant = origin + offset
            source = packet(instant, kind, lifecycle=lifecycle)
            source.payload["media"] = {"ts": instant}
            if reference is not None:
                source.payload["media"]["time_reference"] = reference
            if offset == 2.1:
                source.payload["capture_evidence"]["published_at"] -= 10
            source.payload["vision"]["poses"][0]["coordinate_storage_probe"] = "joint-probe-18493"
            for annotated in await gesture.process_packet(source, None):
                await notify.process_packet(annotated, SimpleNamespace(pipeline_name="fixture", node_id="notify"))
        assert len(ids) == 1
        reopened = NotificationsRuntime(data_dir=tmp_path)
        saved = await reopened.get(ids.pop())
        assert saved["payload"]["lifecycle"] == "close"
        summary = saved["payload"]["data"]["historical_evidence"]["vision"]["gestures"]["episode_history"]
        assert summary["actor_subject_id"] == "person:1"
        assert all(ep.get("time_reference") == (reference if expected_clock else None)
                   for ep in summary["episodes"])
        assert sorted(ep["confirmation_order"] for ep in summary["episodes"]) == [1, 2]
        assert any(item["name"] == "pointing_candidate" and item["started_at"] == origin + 30 and item["ended_at"] == origin + 32
                   for item in summary["episodes"])
        assert any(item["name"] == "hand_raised" and item["side"] == "left"
                   and item["started_at"] == origin and item["ended_at"] == origin + 2 for item in summary["episodes"])
        rendered = read_notification(saved, """
const history = context.exports.readHumanGestureHistory(notification);
notification.payload.access_scope.camera_ids = ['other-camera'];
const foreign = context.exports.readHumanGestureHistory(notification);
process.stdout.write(JSON.stringify({history,foreign}));
""")
        assert any(item["name"] == "hand_raised" and item["actor"] == "person:1" and item["ended"] == origin + 2
                   for item in rendered["history"])
        assert all(item["clock"] == expected_clock for item in rendered["history"])
        assert rendered["foreign"] == []
        files = list((tmp_path / "notifications").glob("notifications.sqlite3*"))
        assert files and any(b"joint-probe-18493" in file.read_bytes() for file in files) == record_joints

    asyncio.run(scenario())


def test_calibrated_notification_preserves_pointing_until_support_expires(tmp_path):
    from test_person_ground import packet
    from test_person_pointing import pointing_fixture
    from toposync_ext_vision.processing.tasks.gestures import VisionGestureRecognizeRuntime
    from toposync_ext_cameras.pipelines.person_ground import PersonGroundRuntime

    paths = read_notification({}, "process.stdout.write(JSON.stringify(context.exports.humanObservationPayloadPaths));")
    emitted = []

    async def upsert(**kwargs):
        emitted.append(kwargs)

    async def scenario():
        pointing, template = await pointing_fixture(tmp_path, {"arm": "gesture"})
        dependencies = PipelineRuntimeDependencies(config_store=pointing.store, notifications_upsert=upsert)
        ground = PersonGroundRuntime({"maximum_history_seconds": 0.5}, dependencies)
        gestures = VisionGestureRecognizeRuntime({"minimum_duration_seconds": 0.2})
        notify = NotifyRuntime({
            "notification_type": "com.toposync.cameras.human_observation",
            "update_interval_seconds": 0,
            "include_payload_paths": [path for path in paths if path != "vision.poses"],
        }, dependencies)
        try:
            selected = []
            for timestamp in (1.0, 1.25, 1.4, 1.55):
                sample = packet(timestamp, actor="person", camera="camera")
                sample.payload["source_stream_id"] = sample.stream_id
                sample.payload["vision"]["poses"] = template.payload["vision"]["poses"]
                sample.payload["vision"]["pose_source_size"] = [1280, 720]
                annotated, = await gestures.process_packet(sample, None)
                located, = await ground.process_packet(annotated, None)
                aimed, = await pointing.process_packet(located, None)
                selected.append(aimed.payload["spatial"]["pointing"]["selected_entity_id"])
            assert selected == [None, None, None, "target"]
            await notify.process_packet(aimed, SimpleNamespace(pipeline_name="fixture", node_id="notify"))
        finally:
            await gestures.shutdown()
            await pointing.shutdown()
            await ground.shutdown()
            await notify.shutdown()

    asyncio.run(scenario())
    saved, closed = emitted
    assert closed["payload"]["lifecycle"] == "close"
    assert "poses" not in saved["payload"]["data"]["vision"]
    models = read_notification({"id": "fixture", "type": saved["type"], "payload": saved["payload"]}, """
const read = context.exports.createHumanObservationReader();
const published = notification.payload.data.capture_evidence.published_at * 1000;
process.stdout.write(JSON.stringify([499, 500].map(elapsed => read(notification, published + elapsed))));
""")
    current, expired = models
    assert current["pointing"]["selected"] == "target"
    assert current["pointing"]["ray"]["length"] > 0
    assert expired["pointing"]["selected"] is None and expired["pointing"]["ray"] is None
    assert expired["state"] == "current" and expired["gestures"]
