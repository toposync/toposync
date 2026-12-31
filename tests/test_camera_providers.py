from __future__ import annotations

import asyncio
import time

import pytest
from fastapi import HTTPException

from toposync.runtime.camera_providers import (
    CameraProviderUnavailable,
    call_camera_provider,
    camera_provider_capabilities,
    register_camera_provider,
)
from toposync.runtime.pipelines import Packet, PipelineRuntimeDependencies
from toposync.runtime.registrations import RegistrationBatch
from toposync.runtime.services import ServiceRegistry
from toposync_ext_cameras.object_recipes import build_object_recipe
from toposync_ext_cameras.pipelines.recording_reference import RecordingReferenceRuntime

from test_camera_pipeline_presets import _create_client

PROVIDER = "org.example.observations"


async def _reference(**kwargs):
    return {
        "provider": PROVIDER, "resource_id": "door", "connection_id": "site",
        "timestamp": kwargs["timestamp"], "time_basis": kwargs["time_basis"],
    }


def test_only_the_owner_can_publish_a_provider_and_only_closed_operations_can_be_called():
    services = ServiceRegistry()

    def register():
        register_camera_provider(services, provider_id=PROVIDER, recording_reference=_reference)

    with RegistrationBatch("org.another").collect(), pytest.raises(ValueError):
        register()
    with RegistrationBatch(PROVIDER).collect():
        register()
        assert asyncio.run(camera_provider_capabilities(services, PROVIDER)) == ("recording_reference",)
    assert services.list_ids() == []
    batch = RegistrationBatch(PROVIDER)
    with batch.collect():
        register()
        batch.validate()
        batch.publish()
    with pytest.raises(ValueError):
        register()
    for identifier, operation in [(PROVIDER, "read_signal"), ("invalid/id", "recording_reference"),
                                  ("org.missing", "recording_reference"), (PROVIDER, "extensions.settings.get")]:
        with pytest.raises(CameraProviderUnavailable):
            asyncio.run(call_camera_provider(services, identifier, operation))


def test_recording_clock_capture_identity_replay_and_optional_provider_errors():
    services = ServiceRegistry()
    runtime = RecordingReferenceRuntime({"provider_id": PROVIDER}, PipelineRuntimeDependencies(services=services))
    evidence = {"camera_id": "entrance", "source_id": "wide", "capture_instance": "source",
                "frame_sequence": 1, "capture_generation": 3, "observed_at": 100}
    capture = {"capture_instance": "source", "sequence": 1, "generation": 3, "published_at": 105}

    def process(**changes):
        packet = Packet.create(stream_id="test", payload={
            "activity_observation": evidence, "capture_evidence": capture, **changes,
        })
        result, = asyncio.run(runtime.process_packet(packet, None))
        assert "recording_references" not in evidence
        return result.payload["activity_observation"].get("recording_references", [])

    assert not process()
    response = {}

    async def reference(**kwargs):
        if response.get("fail"):
            raise RuntimeError("private")
        if kwargs["time_basis"] == "provider_observation":
            assert kwargs["binding_revision"] == "revision"
        return {**await _reference(**kwargs), **response}

    register_camera_provider(services, provider_id=PROVIDER, recording_reference=reference)
    local, = process()
    assert local["timestamp"] == 105 and local["time_basis"] == "source_publication"
    assert not process(activity_observation={**evidence, "replay": True})
    with pytest.raises(ValueError, match="capture_identity_mismatch"):
        process(activity_observation={**evidence, "capture_generation": 4})
    external = {"provider_id": PROVIDER, "frame_time": 100, "binding_id": "", "binding_revision": "revision"}
    linked, = process(external_observation=external)
    assert linked["time_basis"] == "provider_observation" and linked["timestamp"] == 100
    for change in ({"binding_revision": ""}, {"provider_id": "other"}, {"binding_id": "another"},
                   {"frame_time": 101}, {"frame_time": float("nan")}):
        assert not process(external_observation={**external, **change})
    for change in ({"timestamp": 99}, {"provider": "other"}, {"url": "private"}, {"fail": True}):
        response = change
        assert not process(external_observation=external)


def _pipeline():
    graph = build_object_recipe(
        preset="external_objects", graph_uid="sample", camera_id="entrance", source_id="wide",
        provider_id=PROVIDER, binding_id="entry", classes=["person", "dog", "cat"],
        composition_id="", recording_reference=True, detection_model_id="", signals=[],
        min_long_px=0, min_short_px=0,
    )
    return {"name": "example", "enabled": False, "graph": graph}


def test_permissions_follow_saved_graphs_compilation_previews_and_python(tmp_path, monkeypatch):
    with _create_client(tmp_path, monkeypatch) as client:
        path = "/api/pipelines"
        pipeline = _pipeline()
        response = client.post(path, json=pipeline)
        assert response.status_code == 201, response.text
        # A disabled draft remains editable without the provider. Starting it is unsafe.
        activate = client.patch(path + "/example/enabled", json={"enabled": True})
        assert activate.status_code == 400 and "provider" in activate.text.lower(), activate.text
        auth = client.app.state.auth
        original = auth.authorize
        denied = "entrance"

        def restrict(**kwargs):
            if kwargs.get("resource_selector") == denied:
                raise HTTPException(403, "Access denied")
            return original(**kwargs)

        monkeypatch.setattr(auth, "authorize", restrict)
        python = {**pipeline, "name": "manual", "editor_mode": "python", "python_source":
                  'manual = camera.tracked_objects(provider_id="org.example.observations", '
                  'camera_id="entrance", source_id="wide", binding_id="entry")'}
        for denied in ("entrance", PROVIDER):
            assert client.get(path).json()["pipelines"] == []
            for suffix in ("", "/stats", "/storage"):
                assert client.get(path + "/example" + suffix).status_code == 403
            assert client.post(path + "/example/duplicate").status_code == 403
            assert client.patch(path + "/example/enabled", json={"enabled": True}).status_code == 403
            assert client.put(path + "/example", json=pipeline).status_code == 403
            assert client.post(path + "/compile", json={"pipeline": pipeline}).status_code == 403
            assert client.post(path + "/preview/frame", json={"pipeline": pipeline}).status_code == 403
            assert client.post(path, json={**pipeline, "name": "manual"}).status_code == 403
            alternate = _pipeline()
            for node in alternate["graph"]["nodes"]:
                node["operator_id"] = node.pop("operator")
            assert client.post(path, json=alternate).status_code == 403
            response = client.post(path, json=python)
            assert response.status_code == 403, response.text
            assert client.delete(path + "/example").status_code == 403


def test_generic_graph_runs_with_an_independent_provider_and_records_original_boxes(tmp_path, monkeypatch):
    with _create_client(tmp_path, monkeypatch, patch_model_readiness=False) as client:
        state = client.app.state
        source = {"id": "wide", "kind": "data", "view_id": "fixed", "origin": {"type": "data"}}
        camera = {"id": "entrance", "control": {"type": "none"}, "sources": [source]}
        response = client.patch("/api/settings/extensions/com.toposync.cameras", json={"devices": [camera]})
        assert response.status_code == 200, response.text
        timestamp = time.time() - 4
        closed = []

        async def events():
            try:
                for label in ("person", "cat", "dog"):
                    yield {"type": "new", "start_time": timestamp, "frame_time": timestamp,
                           "id": label, "label": label, "score": 0.86, "binding_revision": "one",
                           "box": [11, 22, 33, 44], "width": 1280, "height": 720}
                await asyncio.Event().wait()
            finally:
                closed.append(True)

        async def subscribe(**kwargs):
            return events()

        async def validate(**kwargs):
            return kwargs["binding_id"] == "entry"

        register_camera_provider(state.services, provider_id=PROVIDER, subscribe_objects=subscribe,
                                 validate_binding=validate, recording_reference=_reference)
        pipeline = _pipeline()
        pipeline["enabled"] = True
        receiver = pipeline["graph"]["nodes"][-1]["config"]
        receiver["kind"] = "incorrect"
        response = client.post("/api/pipelines", json=pipeline)
        assert response.status_code == 400 and "scope" in response.text, response.text
        receiver["kind"] = "object_activity"
        response = client.post("/api/pipelines", json=pipeline)
        assert response.status_code == 201, response.text
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            items = client.get("/api/activity").json()["occurrences"]
            if len(items) == 3:
                break
            time.sleep(0.05)
        assert len(items) == 3, items
        for item in items:
            detail = client.get("/api/activity/" + item["id"]).json()["occurrence"]
            sample, = detail["evidence"].values()
            assert sample["image_box"] == {"box": [11, 22, 33, 44], "width": 1280, "height": 720}
            reference, = sample["recording_references"]
            assert reference["time_basis"] == "provider_observation" and reference["timestamp"] == timestamp
            assert not detail["artifacts"]
    assert closed == [True]
