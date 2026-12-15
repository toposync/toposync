"""Synthetic tracked positions enter the actual Automatic area and recording pipeline."""
import asyncio
from dataclasses import replace
from io import BytesIO
from queue import Queue
import time

import numpy as np
from PIL import Image

from test_auth_local import _create_client, _setup_owner
from test_automatic_observations import configuration, intent, register_observation_operators
from test_vision_association_runtime import packet
from toposync.runtime.pipelines import SourceOperatorRuntime, TransformOperatorRuntime
from toposync.runtime.pipelines.runtime import Artifact, Lifecycle
from toposync_ext_cameras.area_events import AreaOccurrenceRuntime
from toposync_ext_cameras.automatic import register_automatic_planner
from toposync_ext_vision.automatic import register_automatic_capabilities


def _eventually(read):
    deadline = time.monotonic() + 4
    while not (value := read()):
        assert time.monotonic() < deadline, "Timed out waiting for the recording pipeline"
        time.sleep(0.01)
    return value


def _read_image(client, path):
    response = client.get(path)
    assert response.status_code == 200 and response.headers["content-type"] == "image/webp"
    with Image.open(BytesIO(response.content)) as image:
        image.load()
        assert image.format == "WEBP" and 0 < image.width < 160 and 0 < image.height < 120
    return response.content


def test_automatic_area_records_separate_visits_and_reopens_image_after_restart(tmp_path, legacy_automatic, monkeypatch):
    incoming = asyncio.Queue()
    processed = Queue()

    class TrackedSource(SourceOperatorRuntime):
        async def run(self, context):
            while not context.cancel_event.is_set():
                try:
                    item = await asyncio.wait_for(incoming.get(), 0.1)
                except TimeoutError:
                    continue
                await context.emit(item)

    class AlreadyTracked(TransformOperatorRuntime):
        async def process_packet(self, packet, context):
            return [packet]

    # Synchronize on classification, so "outside" cannot pass on an idle pipeline.
    process_area = AreaOccurrenceRuntime.process_packet

    async def observe_area(self, value, context):
        results = await process_area(self, value, context)
        [subject] = self.states.values()
        processed.put((subject.inside, [event.lifecycle for event in results]))
        return results

    monkeypatch.setattr(AreaOccurrenceRuntime, "process_packet", observe_area)
    with _create_client(tmp_path, monkeypatch) as client:
        _setup_owner(client)
        automatic = client.app.state.automatic
        register_observation_operators(automatic.operators)
        register_automatic_planner(automatic.services)
        register_automatic_capabilities(automatic.services)
        client.portal.call(automatic.store.save_config, configuration())
        for name in ("camera.source", "vision.detect", "camera.camera_mapping", "vision.track"):
            factory = (lambda *_: TrackedSource()) if name == "camera.source" else (lambda *_: AlreadyTracked())
            automatic.operators._items[name] = replace(automatic.operators.get(name),
                runtime_factory=factory, diagnostics_factory=None)

        activity = intent(kind="physical_area", categories=["person"], minimum_duration_seconds=0.25)
        body = {"expected_revision": 0, "configuration": {"enabled": True, "intents": [{
            **activity.model_dump(mode="json"), "id": "garage_presence",
            "consequence": {"capability": "core.record", "parameters": {
                "captures_enabled": True, "notice": "in_app"}},
        }]}}
        review = client.post("/api/automatic/preview", json=body)
        assert review.status_code == 200, review.text
        body["reviewed_preparations"] = review.json()["preparations"]
        saved = client.put("/api/automatic", json=body)
        assert saved.status_code == 200 and not saved.json()["activation_errors"], saved.text
        query = {"objective_id": "garage_presence", "in_app_only": True,
                 "created_after": saved.json()["activation_started_at"]}

        def step(sequence, x, expected):
            position = {"x": x, "z": 0.5}
            stamp = sequence / 4
            value = packet("a", stamp=stamp, world=position, frame_ts=stamp,
                source={"device_id": "a", "source_id": "a", "clock_domain": "fixture"},
                subject={"type": "event", "id": "1", "category": "person",
                         "world_anchor": position, "bbox01": [0.2, 0.2, 0.6, 0.8]},
                capture_evidence={"capture_instance": "fixture", "generation": 1,
                                  "sequence": sequence, "published_at": time.time()})
            frame = np.full((120, 160, 3), sequence * 20, dtype=np.uint8)
            value = replace(value, lifecycle=Lifecycle.OPEN if sequence == 1 else Lifecycle.UPDATE)
            client.portal.call(incoming.put, value.with_artifact(Artifact("main", frame)))
            assert processed.get(timeout=3) == (x == 0.5, expected)

        def history():
            return client.get("/api/activity", params=query).json()["occurrences"]

        def notifications():
            return client.get("/api/notifications").json()["notifications"]

        step(1, 1.5, [])
        step(2, 1.5, [])
        assert client.get("/api/activity").json()["occurrences"] == [] and not notifications()
        step(3, 0.5, [])
        step(4, 0.5, [Lifecycle.OPEN])
        [first_notice] = _eventually(notifications)
        [first] = history()
        assert first["status"] == "OPEN" and first["in_app_notification_id"] == first_notice["id"]
        assert first_notice["payload"]["occurrence_id"] == first["id"]
        assert first["scope"]["area_ids"] == ["garage"] and first["scope"]["camera_ids"] == ["a"]
        occurrence_path = "/api/activity/" + first["id"]
        [capture] = _eventually(lambda: client.get(occurrence_path + "/images").json()["images"])
        assert capture["camera_id"] == capture["source_id"] == "a"
        assert capture["position"] == [0.5, 0.5] and capture["coordinate_reference"] == "ground"
        assert capture["mapping_revision"] == "1" and capture["frame_sequence"] == 4
        image_path = occurrence_path + "/" + capture["image_href"]
        original = _read_image(client, image_path)

        step(5, 1.5, [Lifecycle.CLOSE])
        _eventually(lambda: history()[0]["status"] == "CLOSE")
        detail = client.get(occurrence_path).json()
        assert detail["deliveries"] == [] and detail["occurrence"]["close_reason"] == "left_area"
        step(6, 1.5, [])
        assert len(notifications()) == 1
        step(7, 0.5, [])
        step(8, 0.5, [Lifecycle.OPEN])
        _eventually(lambda: len(notifications()) == 2)
        [second, previous] = history()
        assert previous["id"] == first["id"] and second["id"] != first["id"]
        assert second["in_app_notification_id"] and second["in_app_notification_id"] != first_notice["id"]
        assert {(item["id"], item["payload"]["occurrence_id"]) for item in notifications()} == {
            (first_notice["id"], first["id"]), (second["in_app_notification_id"], second["id"])}
        second_path = "/api/activity/" + second["id"]
        [next_image] = _eventually(lambda: client.get(second_path + "/images").json()["images"])
        assert next_image["frame_sequence"] == 8 and next_image["id"] != capture["id"]
        assert _read_image(client, second_path + "/" + next_image["image_href"]) != original
        step(9, 1.5, [Lifecycle.CLOSE])
        _eventually(lambda: [item["status"] for item in history()] == ["CLOSE", "CLOSE"])

    # Reopen the same server data without registering any camera or vision operator.
    with _create_client(tmp_path, monkeypatch) as restarted:
        login = restarted.post("/api/auth/login", json={
            "username": "owner", "password": "password123", "device_label": "restart"})
        assert login.status_code == 200
        records = restarted.get("/api/activity", params=query).json()["occurrences"]
        assert [item["id"] for item in records] == [second["id"], first["id"]]
        assert all(item["status"] == "CLOSE" for item in records)
        assert records[1]["in_app_notification_id"] == first_notice["id"]
        [oldest] = restarted.get("/api/activity", params={
            **query, "order": "oldest", "limit": 1}).json()["occurrences"]
        assert oldest["id"] == first["id"]
        [restored] = restarted.get(occurrence_path + "/images").json()["images"]
        assert restored["id"] == capture["id"] and restored["available"]
        assert _read_image(restarted, image_path) == original
