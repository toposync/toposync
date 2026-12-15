"""Persist publishing choices before any runtime work, including across restarts."""

import asyncio
import json
from functools import partial
from importlib.metadata import EntryPoint
from pathlib import Path

import pytest

from test_auth_local import _create_client as create_authenticated_client, _setup_owner
from test_streaming_camera_live_views import _create_client, _settings
from toposync.runtime.config_store import ConfigRevisionConflictError, ConfigStore, UserDataPaths
from toposync_ext_streaming.api.models import EXTENSION_ID
from toposync_ext_streaming.api.routes import prepare_camera_publications
from toposync_ext_streaming.api.settings_store import ensure_streaming_settings_defaults


CAMERAS = "com.toposync.cameras"
CAMERA_ROUTE = f"/api/settings/extensions/{CAMERAS}"
HEALTH = "/api/cameras/runtime/source-health"


def _install_dependency(store):
    store.register_extension_settings_dependency(
        EXTENSION_ID, CAMERAS, partial(prepare_camera_publications, current_server_id="local")
    )


def _read_choices(store):
    settings = json.loads(store.paths.config_path.read_text())["settings"]["extensions"]
    streams = settings[EXTENSION_ID]
    return {item["camera_source_id"]: item["enabled"] for item in streams["publications"]}


@pytest.mark.parametrize("scenario", ["first_run", "upgrade", "disabled", "missing", "processing"])
def test_engine_is_local_and_opt_in_survives_restart(tmp_path: Path, monkeypatch, scenario):
    paths = UserDataPaths(tmp_path, tmp_path / "config.json", tmp_path / "files")
    store = ConfigStore(paths=paths)
    asyncio.run(store.load())
    executable = tmp_path / "tool"
    if scenario != "missing":
        executable.touch(mode=0o755)
    monkeypatch.setenv("TOPOSYNC_STREAMING_ENGINE_PATH", str(executable))
    monkeypatch.setenv("TOPOSYNC_STREAMING_FFMPEG_PATH", str(executable))
    monkeypatch.setenv("TOPOSYNC_ROLE", "processing" if scenario == "processing" else "core")
    if scenario == "upgrade":
        raw = json.loads(paths.config_path.read_text())
        del raw["profile_generation"]
        paths.config_path.write_text(json.dumps(raw))
        store = ConfigStore(paths=paths)
    if scenario == "disabled":
        asyncio.run(store.patch_extension_settings(EXTENSION_ID, {"engine": {"enabled": False}}))
    engine = asyncio.run(ensure_streaming_settings_defaults(store))["engine"]
    assert engine["enabled"] is (scenario == "first_run")
    assert engine["expose_to_lan"] is False
    assert engine["media_auth"]["mode"] == "signed_proxy"
    if scenario == "first_run":
        asyncio.run(store.patch_extension_settings(EXTENSION_ID, {"engine": {"enabled": False}}))
    executable.touch(mode=0o755)
    monkeypatch.setenv("TOPOSYNC_ROLE", "core")
    reopened = ConfigStore(paths=paths)
    assert asyncio.run(ensure_streaming_settings_defaults(reopened))["engine"]["enabled"] is False


@pytest.mark.parametrize("replace", [False, True])
def test_camera_and_opt_out_share_one_revision(tmp_path: Path, replace):
    client = _create_client(tmp_path)
    store = client.app.state.config_store
    _install_dependency(store)
    asyncio.run(store.patch_extension_settings(CAMERAS, {"devices": []}))
    settings = _settings()
    devices = settings.extensions[CAMERAS]["devices"]
    main, sub, zoom = devices[0]["sources"]
    main["metadata"] = {"transmit": True}
    sub["metadata"] = {"transmit": False}
    # An older or unprivileged client that omits the field cannot publish by default.
    revision = asyncio.run(store.get_config())
    if replace:
        asyncio.run(store.replace_settings(settings, expected_config=revision))
    else:
        asyncio.run(store.patch_extension_settings(CAMERAS, {"devices": devices}, expected_config=revision))
    expected = {"main": True, "sub": False, "zoom": False}
    assert _read_choices(store) == expected
    # Retrying a stale camera draft cannot overwrite the accepted opt-out.
    sub["metadata"]["transmit"] = True
    with pytest.raises(ConfigRevisionConflictError):
        asyncio.run(store.patch_extension_settings(CAMERAS, {"devices": devices}, expected_config=revision))
    assert _read_choices(store) == expected

    # Reopen the file before the first reconciliation, as if the server stopped
    # immediately after accepting the settings.
    store = ConfigStore(paths=store.paths)
    _install_dependency(store)
    client.app.state.config_store = store
    for _ in range(2):
        response = client.post("/api/streams/reconcile")
        assert response.is_success, response.text
        assert _read_choices(store) == expected
        assert [item["camera_source_id"] for item in client.get("/api/streams/transmissions").json()] == ["main"]
        assert len(asyncio.run(store.list_pipelines())) == 1

    sub["metadata"]["transmit"] = False
    main["enabled"] = False
    asyncio.run(store.patch_extension_settings(CAMERAS, {"devices": devices}))
    assert _read_choices(store) == expected
    assert not client.get("/api/streams/transmissions").json()
    assert not client.get("/api/streams/camera-live-views").json()
    assert client.post("/api/streams/reconcile").is_success
    assert not asyncio.run(store.list_pipelines())
    main["enabled"] = True
    asyncio.run(store.patch_extension_settings(CAMERAS, {"devices": devices}))
    assert client.post("/api/streams/reconcile").is_success
    assert _read_choices(store) == expected
    assert len(asyncio.run(store.list_pipelines())) == 1

    # Removing the camera discards its intent even if a new device reuses the id
    # before another reconciliation.
    asyncio.run(store.patch_extension_settings(CAMERAS, {"devices": []}))
    assert _read_choices(store) == {}
    assert not client.get("/api/streams/transmissions").json()
    main["metadata"] = {"transmit": False}
    sub["metadata"] = {"transmit": True}
    asyncio.run(store.patch_extension_settings(CAMERAS, {"devices": devices}))
    assert _read_choices(store) == {"main": False, "sub": True, "zoom": False}


def test_direct_video_needs_explicit_choice_to_keep_an_existing_publication(tmp_path: Path):
    client = _create_client(tmp_path)
    store = client.app.state.config_store
    _install_dependency(store)
    assert client.post("/api/streams/reconcile").is_success
    devices = _settings().extensions[CAMERAS]["devices"]
    main, sub, zoom = devices[0]["sources"]
    for source in (main, sub, zoom):
        source["ingest"] = {"mode": "direct"}
    main["metadata"] = {"transmit": True}
    sub["metadata"] = {"transmit": False}
    asyncio.run(store.patch_extension_settings(CAMERAS, {"devices": devices}))
    assert _read_choices(store) == {"main": True, "sub": False, "zoom": False}
    assert client.put("/api/streams/publications/camera-sources/front/main", json={"enabled": False}).is_success
    devices[0]["enabled"] = False
    asyncio.run(store.patch_extension_settings(CAMERAS, {"devices": devices}))
    devices[0]["enabled"] = True
    asyncio.run(store.patch_extension_settings(CAMERAS, {"devices": devices}))
    assert not any(_read_choices(store).values())


def test_stopped_engine_and_unpublished_source_remain_off_after_restart_and_reconcile(tmp_path, monkeypatch):
    client = _create_client(tmp_path)
    store = client.app.state.config_store
    available = tmp_path / "tool"
    available.touch(mode=0o755)
    monkeypatch.setenv("TOPOSYNC_STREAMING_ENGINE_PATH", str(available))
    monkeypatch.setenv("TOPOSYNC_STREAMING_FFMPEG_PATH", str(available))
    assert client.put("/api/streams/publications/camera-sources/front/sub", json={"enabled": False}).is_success
    asyncio.run(store.patch_extension_settings(EXTENSION_ID, {"engine": {"enabled": True}}))
    assert client.post("/api/streams/engine/stop").is_success
    client.close()

    from test_streaming_models import _create_client as reopen_client

    with reopen_client(tmp_path) as reopened:
        store = reopened.app.state.config_store
        assert not asyncio.run(ensure_streaming_settings_defaults(store))["engine"]["enabled"]
        response = reopened.post("/api/streams/reconcile")
        assert response.is_success, response.text
        assert response.json()["engine"]["enabled"] is False
        assert reopened.get("/api/streams/engine/readiness").json()["running"] is False
        assert _read_choices(store) == {"main": True, "sub": False, "zoom": True}
        assert {item["camera_source_id"] for item in response.json()["transmissions"]} == {"main", "zoom"}


def test_camera_configuration_and_publication_have_separate_permissions(tmp_path, monkeypatch):
    monkeypatch.setenv("TOPOSYNC_STREAMING_ENGINE_PATH", str(tmp_path / "missing"))
    entries = [
        EntryPoint(name, f"toposync_ext_{name}.plugin:{plugin}Extension", "toposync.extensions")
        for name, plugin in (("cameras", "Cameras"), ("streaming", "Streaming"))
    ]
    with create_authenticated_client(tmp_path, monkeypatch, entry_points=entries) as client:
        _setup_owner(client)
        health = client.get(HEALTH).json()
        assert health["shared_ingest_available"] and health["can_publish_video"]
        member = client.post("/api/access/users", json={
            "username": "installer", "display_name": "Installer", "role": "member", "password": "password123"
        }).json()
        for action, resource, include in (
            ("core:extension:settings:write", "core:extension", [CAMERAS]),
            ("core:camera:configure", "core:camera", ["front"]),
            ("core:settings:read", "core:global", []),
        ):
            assert client.post(f"/api/access/users/{member['id']}/grants", json={
                "action": action, "resource_type": resource, "include": include, "exclude": []
            }).is_success
        assert client.post("/api/auth/login", json={
            "username": "installer", "password": "password123", "device_label": "test"
        }).is_success
        health = client.get(HEALTH).json()
        assert health["shared_ingest_available"] and not health["can_publish_video"]
        store = client.app.state.config_store
        devices = _settings().extensions[CAMERAS]["devices"]
        devices[0]["sources"][0]["metadata"] = {"transmit": True}
        before = store.paths.config_path.read_bytes()
        assert client.patch(CAMERA_ROUTE, json={"devices": devices}).status_code == 403
        assert store.paths.config_path.read_bytes() == before
        devices[0]["sources"][0]["metadata"]["transmit"] = False
        assert client.patch(CAMERA_ROUTE, json={"devices": devices}).is_success
        assert _read_choices(store) == {"main": False, "sub": False, "zoom": False}
        assert client.post("/api/streams/reconcile").status_code == 403
