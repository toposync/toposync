from __future__ import annotations

from importlib.metadata import EntryPoint
from pathlib import Path
import time

from fastapi import HTTPException
from fastapi.testclient import TestClient
import pytest

import toposync_ext_cameras.plugin as cameras_plugin
from test_agent_access import _bearer, _issue
from test_auth_local import _create_client, _setup_owner
from test_camera_snapshot_hub import (
    _FakeCameraHub,
    _PublishingFakeGrabber,
    _UnverifiedFakeGrabber,
)

SUMMARY = "/api/cameras/summary"
SNAPSHOT = "/api/cameras/cameras/front/snapshot"


@pytest.fixture
def camera_hub(monkeypatch: pytest.MonkeyPatch):
    hub = _FakeCameraHub()
    monkeypatch.setattr(cameras_plugin, "get_global_camera_hub", lambda: hub)

    async def unexpected_fallback(*args, **kwargs):
        pytest.fail("Snapshot tests must use the fake camera hub")

    monkeypatch.setattr(cameras_plugin, "_ffmpeg_snapshot", unexpected_fallback)
    return hub


@pytest.fixture
def camera_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, camera_hub):
    monkeypatch.setenv("TOPOSYNC_CAMERA_SNAPSHOT_TTL_S", "30")
    monkeypatch.setenv("TOPOSYNC_CAMERA_SNAPSHOT_WARM_WAIT_MS", "250")
    extension = EntryPoint(
        name="cameras",
        value="toposync_ext_cameras.plugin:CamerasExtension",
        group="toposync.extensions",
    )
    with _create_client(tmp_path, monkeypatch, entry_points=[extension]) as client:
        _setup_owner(client)
        response = client.patch(
            "/api/settings/extensions/com.toposync.cameras",
            json={
                "schema_version": 4,
                "devices": [
                    {
                        "id": "front",
                        "name": "Front",
                        "sources": [
                            {
                                "id": "main",
                                "kind": "video",
                                "is_default": True,
                                "origin": {
                                    "type": "rtsp",
                                    "rtsp_url": "rtsp://camera.invalid/main",
                                    "stream_password": "private-camera-value",
                                },
                                "ingest": {"mode": "direct"},
                            },
                            {"id": "audio", "kind": "audio"},
                            {"id": "other", "kind": "video", "enabled": False},
                        ],
                        "metadata": {"internal": "private-camera-value"},
                    },
                    {"id": "back", "name": "Back", "enabled": False},
                ],
            },
        )
        assert response.status_code == 200
        yield client


def test_camera_catalog_marks_the_snapshot_as_binary_and_image_only(camera_client: TestClient):
    paths = camera_client.app.openapi()["paths"]
    assert paths[SUMMARY]["get"]["x-toposync-agent"] == "read"
    operation = paths["/api/cameras/cameras/{camera_id}/snapshot"]["get"]
    assert operation["x-toposync-agent"] == "images"
    assert operation["responses"]["200"]["content"] == {
        "image/jpeg": {"schema": {"type": "string", "format": "binary"}}
    }


def test_agent_camera_summary_exposes_only_video_ids_and_no_images(camera_client: TestClient):
    headers = _bearer(_issue(camera_client))
    assert camera_client.get(SUMMARY, headers=headers).json() == {
        "cameras": [
            {"id": "front", "name": "Front", "enabled": True, "video_source_ids": ["main"]},
            {"id": "back", "name": "Back", "enabled": False, "video_source_ids": []},
        ]
    }
    assert camera_client.get(SNAPSHOT, headers=headers).status_code == 403
    assert camera_client.get("/api/cameras/index", headers=headers).status_code == 403


def test_agent_snapshot_rechecks_camera_grants_before_reading_cache(
    camera_client: TestClient, camera_hub
):
    camera_hub.grabber = _PublishingFakeGrabber(initial_frame_ts=time.time() - 1)
    kit = _issue(camera_client, images=True)
    headers = _bearer(kit)
    fresh = camera_client.get(SNAPSHOT + "?source_id=main&fresh=true", headers=headers)
    assert fresh.status_code == 200
    assert fresh.headers["content-type"] == "image/jpeg"
    assert fresh.content.startswith(b"\xff\xd8")
    assert fresh.headers["x-toposync-snapshot-freshness"] == "verified"
    assert "x-toposync-snapshot-captured-timestamp" in fresh.headers
    assert "x-toposync-snapshot-backend" not in fresh.headers

    cached = camera_client.get(SNAPSHOT, headers=headers)
    assert cached.content == fresh.content
    assert "no-store" in cached.headers["cache-control"]
    assert "x-toposync-snapshot-freshness" not in cached.headers
    assert "x-toposync-snapshot-source" not in cached.headers
    assert cached.headers["x-toposync-snapshot-capture-evidence"] == "verified"
    assert camera_client.get(SNAPSHOT + "?source_id=other", headers=headers).status_code == 404

    store = camera_client.app.state.auth.store
    session = store.get_service_token_session(kit["token"])
    assert session is not None
    store.upsert_grant(
        user_id=session.user.id,
        action="core:camera:read",
        resource_type="core:camera",
        include=["*"],
        exclude=["front"],
        include_agent=True,
    )
    assert camera_client.get(SNAPSHOT, headers=headers).status_code == 403
    assert [
        item["id"] for item in camera_client.get(SUMMARY, headers=headers).json()["cameras"]
    ] == ["back"]
    assert camera_client.get(SNAPSHOT).headers["x-toposync-snapshot-backend"] == "camera-hub"


def test_agent_snapshot_failure_preserves_evidence_and_hides_diagnostics(
    camera_client: TestClient, camera_hub, monkeypatch: pytest.MonkeyPatch
):
    camera_hub.grabber = _UnverifiedFakeGrabber()
    headers = _bearer(_issue(camera_client, images=True))
    response = camera_client.get(SNAPSHOT + "?fresh=true", headers=headers)
    assert response.status_code == 503
    assert response.headers["x-toposync-snapshot-freshness"] == "unverifiable"
    assert response.headers["x-toposync-snapshot-capture-evidence"] == "unverified"

    async def fail_capture(*args, **kwargs):
        raise HTTPException(
            502, "private-camera-value", headers={"X-Source": "private-camera-value"}
        )

    monkeypatch.setattr(cameras_plugin, "_wait_for_grabber_frame", fail_capture)
    failure = camera_client.get(SNAPSHOT, headers=headers)
    assert failure.status_code == 503
    assert "private-camera-value" not in failure.text
    assert "x-source" not in failure.headers

    async def disconnect(*args, **kwargs):
        raise ConnectionError("private-camera-value")

    monkeypatch.setattr(cameras_plugin, "_wait_for_grabber_frame", disconnect)
    failure = camera_client.get(SNAPSHOT, headers=headers)
    assert failure.status_code == 503
    assert "private-camera-value" not in failure.text


def test_kit_discovers_only_the_permitted_camera_contracts(camera_client: TestClient):
    # All four profiles share the same camera projection. A settings grant
    # can reveal credentials, but it never enables the JPEG route itself.
    for images, sensitive in ((False, False), (True, False), (False, True), (True, True)):
        kit = _issue(camera_client, images=images, sensitive=sensitive)
        headers = _bearer(kit)
        index = camera_client.get(
            "/api/catalog", params={"extension": "com.toposync.cameras"}, headers=headers
        )
        assert index.status_code == 200
        assert "private-camera-value" not in index.text
        paths = {entry["path"]: entry for entry in index.json()["items"]}
        expected = {SUMMARY}
        if images:
            expected.add("/api/cameras/cameras/{camera_id}/snapshot")
        assert set(paths) == expected
        for path, operation in paths.items():
            detail = camera_client.get(operation["detail_path"], headers=headers)
            assert detail.status_code == 200
            assert "private-camera-value" not in detail.text
            schema = detail.json()["schema"]
            assert list(schema["paths"]) == [path]
            if operation["access"] == "images":
                get = schema["paths"][path]["get"]
                assert {item["name"] for item in get["parameters"]} == {
                    "camera_id",
                    "source_id",
                    "fresh",
                    "freshness",
                }
                assert "image/jpeg" in get["responses"]["200"]["content"]
        settings = camera_client.get("/api/settings", headers=headers)
        assert settings.status_code == (200 if sensitive else 403)
        assert ("private-camera-value" in settings.text) == sensitive
        if not images:
            assert camera_client.get(SNAPSHOT, headers=headers).status_code == 403


def test_ptz_operational_identifiers_survive_secret_filter(camera_client, monkeypatch):
    services = camera_client.app.state.services
    call = services.call
    preset = {"token": "position-1", "name": "Door"}

    async def simulated(service_id, **kwargs):
        if service_id == "cameras.ptz.list_presets":
            return [preset]
        if service_id == "cameras.ptz.set_preset":
            return preset
        if service_id == "cameras.ptz.get_status":
            return {"preset_token": preset["token"]}
        return await call(service_id, **kwargs)

    monkeypatch.setattr(services, "call", simulated)
    headers = _bearer(_issue(camera_client, mode="operate"))
    path = "/api/cameras/cameras/front/ptz/"
    created = camera_client.post(path + "presets", json={"name": "Door"}, headers=headers)
    assert created.json()["token"] == preset["token"]
    listed = camera_client.get(path + "presets", headers=headers)
    parsed = cameras_plugin.CameraPtzPresetsResponse.model_validate(listed.json())
    assert parsed.presets[0].token == preset["token"]
    status = camera_client.get(path + "status", headers=headers)
    assert status.json()["status"]["preset_token"] == preset["token"]


def test_operational_identifier_exception_is_limited_to_one_string_path():
    from toposync.runtime.agent_preview import project

    value = {"presets": [{"token": "A", "access_token": "hidden"}, {"token": {"key": "hidden"}}],
             "token": "hidden", "other": {"token": "hidden"}}
    assert project(value, frozenset({"read"}), identifier=("presets", "token")) == {
        "presets": [{"token": "A"}, {}], "other": {},
    }
    assert "A" not in str(project(value, frozenset({"read"})))
    assert project({"password": "hidden"}, frozenset({"read"}), identifier=("password",)) == {}
