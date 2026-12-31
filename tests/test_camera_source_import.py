from __future__ import annotations

import asyncio
from unittest.mock import Mock

import pytest
from fastapi import Request

from test_auth_local import _setup_owner
from test_camera_pipeline_presets import _create_client
from toposync.runtime.config_store import (
    AppSettings,
    ConfigRevisionConflictError,
    ConfigStore,
    Pipeline,
    PipelineAlreadyExistsError,
    PipelineValidationError,
    UserDataPaths,
)
from toposync_ext_cameras.settings import (
    CameraSourceSettings,
    flatten_camera_device_for_ui,
    get_camera_source,
    get_camera_source_credentials,
)

PROVIDER = "test.camera.provider"
CAMERAS = "com.toposync.cameras"
CHANNEL = {
    "id": "entrance", "enabled": True, "motion": {"enabled": True},
    "record": {"enabled": True}, "detect": {"enabled": True, "width": 1280, "height": 720},
    "classes": ["person", "dog", "cat"], "zones": [], "events_available": True,
}


@pytest.fixture
def client(tmp_path, monkeypatch):
    test_client = _create_client(tmp_path, monkeypatch)
    monkeypatch.setenv("TOPOSYNC_AUTH_MODE", "enforced")
    with test_client as client:
        app = client.app
        _setup_owner(client)

        def list_bindings(*, settings):
            return settings.get("bindings", [])

        def prepare_bindings(*, settings, bindings):
            channels = {binding["channel_id"] for binding in bindings}
            preserved = [item for item in list_bindings(settings=settings) if item["channel_id"] not in channels]
            return {**settings, "bindings": [*preserved, *bindings], "password": "private-credential"}

        @app.post("/api/test-import/{action}")
        async def run_import(request: Request, action: str, body: dict):
            return await app.state.services.call(
                f"cameras.import.{action}", request=request, provider_id=PROVIDER, connection_id="recorder",
                channels=[CHANNEL, {**CHANNEL, "id": "garage"}], selection=body,
                prepare_bindings=prepare_bindings, list_bindings=list_bindings,
            )

        yield client


def _preview(client, items):
    preview = client.post("/api/test-import/preview", json={"items": items})
    assert preview.status_code == 200, preview.text
    assert "private-credential" not in preview.text
    assert not preview.json()["applied"]
    return preview.json()


def _apply(client, items, revision):
    response = client.post("/api/test-import/apply", json={"items": items, "revision": revision})
    assert response.status_code == 200, response.text
    assert "private-credential" not in response.text
    return response.json()


def test_import_data_camera_with_compiled_graph_is_atomic_and_replayable(client, monkeypatch):
    items = [{"channel_id": "entrance", "external_classes": ["person", "dog", "cat"], "recording": True}]
    store = client.app.state.config_store
    before = client.portal.call(store.get_config)
    preview = _preview(client, items)
    row = preview["items"][0]
    assert row["error"] is None, row
    assert row["action"] == "create"
    assert client.portal.call(store.get_config) is before
    refresh = Mock()
    monkeypatch.setattr(client.app.state.pipelines_orchestrator, "trigger_reload", refresh)
    applied = _apply(client, items, preview["revision"])
    assert applied["applied"] and applied["items"] == preview["items"]
    refresh.assert_called_once_with()
    saved = client.portal.call(store.get_config)
    device, = saved.settings.extensions[CAMERAS]["devices"]
    binding, = saved.settings.extensions[PROVIDER]["bindings"]
    pipeline, = saved.pipelines
    assert not pipeline.enabled
    client.app.state.pipeline_graph_compiler.compile_pipeline(pipeline)
    assert row["pipelines"] == [pipeline.name]
    assert binding["import_reference"] == pipeline.graph["meta"]["source_import"]["reference"]
    assert [node["operator"] for node in pipeline.graph["nodes"]][:2] == [
        "camera.tracked_objects", "vision.tracked_object_activity",
    ]
    assert get_camera_source(device) is None
    source = get_camera_source(device, kind="data", source_id=row["source_id"])
    assert source["origin"]["type"] == "data"
    assert not source["origin"]["rtsp_url"]
    assert not source["is_default"]
    assert flatten_camera_device_for_ui(device)["sources"][0]["origin"]["type"] == "data"
    assert get_camera_source_credentials(device, source) == ("", "")
    replay = _apply(client, items, preview["revision"])
    assert replay["applied"] and replay["items"][0]["action"] == "reuse"
    assert client.portal.call(store.get_config) is saved


def test_hybrid_recipe_reuses_existing_source_and_does_not_replace_credentials(client):
    camera = {
        "id": "existing", "control": {"type": "onvif"},
        "onvif": {"xaddr": "unavailable.invalid", "password": "private-credential"},
        "sources": [{"id": "wide", "kind": "video", "origin": {
            "type": "rtsp", "rtsp_url": "rtsp://video.invalid/main",
        }}],
    }
    store = client.app.state.config_store
    client.portal.call(store.patch_extension_settings, CAMERAS, {"devices": [camera]})
    items = [{"channel_id": "entrance", "camera_id": "existing", "source_id": "wide",
              "external_classes": ["person"], "local_classes": ["dog", "cat"]}]
    preview = _preview(client, items)
    row = preview["items"][0]
    assert row["action"] == "reuse" and len(row["pipelines"]) == 2, row
    assert _apply(client, items, preview["revision"])["applied"]
    current = client.portal.call(store.get_config)
    assert current.settings.extensions[CAMERAS]["devices"] == [camera]
    assert all(not pipeline.enabled for pipeline in current.pipelines)
    assert {p.graph["nodes"][0]["operator"] for p in current.pipelines} == {
        "camera.tracked_objects", "camera.event_gate",
    }


@pytest.mark.parametrize(("invalid", "reason"), [
    ({"external_classes": ["bear"]}, "external_unavailable"),
    ({"local_classes": ["dog"]}, "video_required"),
    ({"external_classes": ["dog"], "local_classes": ["dog"], "video_url": "rtsp://example.test"},
     "classes_overlap"),
    ({"video_url": "rtsp://user:private-credential@example.test/live"}, "invalid_video_url"),
    ({"video_url": "file:///forbidden"}, "invalid_video_url"),
])
def test_invalid_row_blocks_whole_selection(client, invalid, reason):
    store = client.app.state.config_store
    before = client.portal.call(store.get_config)
    items = [{"channel_id": "entrance"}, {"channel_id": "garage", **invalid}]
    preview = _preview(client, items)
    assert preview["items"][1]["error"] == reason
    assert not _apply(client, items, preview["revision"])["applied"]
    assert client.portal.call(store.get_config) is before


def test_review_and_apply_reject_unauthorized_camera_without_exposing_binding(client):
    items = [{"channel_id": "entrance"}, {"channel_id": "garage"}]
    preview = _preview(client, items)
    assert _apply(client, items, preview["revision"])["applied"]
    first_id = preview["items"][0]["camera_id"]
    second_id = preview["items"][1]["camera_id"]
    store = client.app.state.config_store
    before = client.portal.call(store.get_config)
    member = client.app.state.auth.store.create_user(
        username="operator", display_name="Operator", role="admin", password="password123",
    )
    client.app.state.auth.store.upsert_grant(
        user_id=member.id, action="core:camera:read", resource_type="core:camera",
        include=[first_id], exclude=[],
    )
    client.cookies.clear()
    assert client.post("/api/auth/login", json={
        "username": "operator", "password": "password123", "device_label": "pytest",
    }).status_code == 200
    assert _preview(client, items[:1])["items"][0]["camera_id"] == first_id
    explicit = [{"channel_id": "garage", "camera_id": second_id, "source_id": "data"}]
    for selected in (items, explicit):
        for action in ("preview", "apply"):
            response = client.post(f"/api/test-import/{action}", json={
                "items": selected, "revision": preview["revision"],
            })
            assert response.status_code == 403 and second_id not in response.text
    assert client.portal.call(store.get_config) is before


def test_review_ignores_volatile_session_status_but_rechecks_detection_dimensions(client, monkeypatch):
    items = [{"channel_id": "entrance", "external_classes": ["person"]}]
    monkeypatch.setitem(CHANNEL, "object_status", "waiting")
    preview = _preview(client, items)
    monkeypatch.setitem(CHANNEL, "object_status", "receiving")
    monkeypatch.setitem(CHANNEL, "detect", {**CHANNEL["detect"], "width": 1920})
    assert client.post("/api/test-import/apply", json={
        "items": items, "revision": preview["revision"],
    }).status_code == 409
    monkeypatch.setitem(CHANNEL, "detect", {**CHANNEL["detect"], "width": 1280})
    assert _apply(client, items, preview["revision"])["applied"]


def test_changed_review_or_configuration_cannot_create_a_camera(client):
    items = [{"channel_id": "entrance"}]
    preview = _preview(client, items)
    stale = {"items": items, "revision": preview["revision"]}
    response = client.post("/api/test-import/apply", json={**stale, "items": [{"channel_id": "garage"}]})
    assert response.status_code == 409
    store = client.app.state.config_store
    client.portal.call(store.patch_extension_settings, "other.extension", {"keep": True})
    before = client.portal.call(store.get_config)
    assert client.post("/api/test-import/apply", json=stale).status_code == 409
    assert client.portal.call(store.get_config) is before
    assert client.post("/api/test-import/apply", json={"items": items}).status_code == 409
    invalid = [{"channel_id": "entrance", "graph": {"schema_version": 2}}]
    assert client.post("/api/test-import/preview", json={"items": invalid}).status_code == 422


def test_reimport_can_add_a_disjoint_branch_without_overwriting_existing_tracking(client):
    initial = [{"channel_id": "garage", "external_classes": ["dog"], "video_url": "rtsp://example.test/live"}]
    assert _apply(client, initial, _preview(client, initial)["revision"])["applied"]
    store = client.app.state.config_store
    existing, = client.portal.call(store.list_pipelines)
    overlap = [{"channel_id": "garage", "local_classes": ["dog"]}]
    assert _preview(client, overlap)["items"][0]["error"] == "classes_overlap"
    addition = [{"channel_id": "garage", "local_classes": ["cat"]}]
    assert _apply(client, addition, _preview(client, addition)["revision"])["applied"]
    current = client.portal.call(store.get_config)
    assert current.pipelines[0] == existing and len(current.pipelines) == 2
    assert len(current.settings.extensions[CAMERAS]["devices"]) == 1
    binding, = current.settings.extensions[PROVIDER]["bindings"]
    assert binding["imported_branches"] == ["external", "local"]


def test_preview_filter_cannot_silently_discard_required_binding(client):
    store = client.app.state.config_store
    before = client.portal.call(store.get_config)
    store.register_extension_settings_patch_filter(PROVIDER, lambda current, proposed: current)
    preview = client.post("/api/test-import/preview", json={"items": [{"channel_id": "entrance"}]})
    assert preview.status_code == 409
    assert client.portal.call(store.get_config) is before


def test_resync_preserves_edits_renames_and_deletions(client):
    items = [{"channel_id": "entrance", "external_classes": ["person"]}]
    assert _apply(client, items, _preview(client, items)["revision"])["applied"]
    store = client.app.state.config_store
    original, = client.portal.call(store.list_pipelines)
    renamed = original.model_copy(update={"name": "custom_name"})
    client.portal.call(store.replace_pipeline, original.name, renamed)
    assert _preview(client, items)["items"][0]["pipelines"] == ["custom_name"]
    edited = renamed.model_copy(deep=True)
    edited.graph["nodes"][0]["config"]["classes"] = ["dog"]
    client.portal.call(store.replace_pipeline, renamed.name, edited)
    assert _preview(client, items)["items"][0]["error"] == "pipeline_changed"
    assert client.portal.call(store.list_pipelines) == [edited]
    client.portal.call(store.delete_pipeline, edited.name)
    preview = _preview(client, items)
    assert preview["items"][0]["error"] == "pipeline_removed"
    assert not _apply(client, items, preview["revision"])["applied"]
    assert not client.portal.call(store.list_pipelines)


def test_duplicate_pipeline_does_not_claim_the_import_on_replay(client):
    items = [{"channel_id": "entrance", "external_classes": ["person"]}]
    preview = _preview(client, items)
    saved = _apply(client, items, preview["revision"])
    original, = saved["items"][0]["pipelines"]
    url = f"/api/pipelines/{original}"
    duplicate = client.post(f"{url}/duplicate", json={"new_name": "manual_copy"})
    assert duplicate.status_code == 201, duplicate.text
    assert not duplicate.json()["enabled"]
    assert duplicate.json()["graph"]["uid"] == "manual_copy"
    assert "source_import" not in duplicate.json()["graph"].get("meta", {})
    assert "source_import" in client.get(url).json()["graph"]["meta"]
    retry = _apply(client, items, preview["revision"])
    assert retry["applied"]
    assert retry["items"][0]["pipelines"] == [original]
    assert {pipeline["name"] for pipeline in client.get("/api/pipelines").json()["pipelines"]} == {
        original, "manual_copy",
    }


def test_pipeline_edit_without_graph_metadata_preserves_the_original_import_reference(client):
    items = [{"channel_id": "entrance", "external_classes": ["person"]}]
    saved = _apply(client, items, _preview(client, items)["revision"])
    original, = saved["items"][0]["pipelines"]
    url = f"/api/pipelines/{original}"
    document = client.get(url)
    assert document.status_code == 200, document.text
    edit = document.json()
    provenance = edit["graph"].pop("meta")["source_import"]
    edit["graph"]["nodes"][0]["config"]["classes"] = ["dog"]
    response = client.put(url, json=edit)
    assert response.status_code == 200, response.text
    assert response.json()["graph"]["meta"]["source_import"] == provenance
    assert _preview(client, items)["items"][0]["error"] == "pipeline_changed"
    assert client.get(url).json()["graph"]["nodes"][0]["config"]["classes"] == ["dog"]


def test_manual_pipeline_cannot_copy_or_forge_an_import_reference(client):
    items = [{"channel_id": "entrance", "external_classes": ["person"]}]
    saved = _apply(client, items, _preview(client, items)["revision"])
    original, = saved["items"][0]["pipelines"]
    url = f"/api/pipelines/{original}"
    pipeline = client.get(url).json()
    manual = {**pipeline, "name": "forged_import"}
    manual.pop("revision")
    assert client.post("/api/pipelines", json=manual).status_code == 400
    pipeline["graph"]["meta"]["source_import"]["reference"] = "other_reference"
    assert client.put(url, json=pipeline).status_code == 400
    assert _preview(client, items)["items"][0]["pipelines"] == [original]


def test_reload_error_reports_saved_state_and_retry_does_not_write_twice(client, monkeypatch):
    items = [{"channel_id": "entrance", "video_url": "rtsp://example.test/live"}]
    preview = _preview(client, items)
    refresh = Mock(side_effect=[RuntimeError("private-credential"), None])
    monkeypatch.setattr(client.app.state.pipelines_orchestrator, "trigger_reload", refresh)
    result = _apply(client, items, preview["revision"])
    assert result["applied"] and result["reload_pending"]
    store = client.app.state.config_store
    saved = client.portal.call(store.get_config)
    device, = saved.settings.extensions[CAMERAS]["devices"]
    source = get_camera_source(device)
    assert source["ingest"]["mode"] == "direct"
    assert source["origin"]["rtsp_url"] == items[0]["video_url"]
    replay = _apply(client, items, preview["revision"])
    assert replay["applied"] and not replay.get("reload_pending")
    assert client.portal.call(store.get_config) is saved
    assert refresh.call_count == 2


def test_data_origins_never_publish_or_expose_video_credentials():
    source = CameraSourceSettings.model_validate({
        "kind": "data", "is_default": True, "metadata": {"transmit": True},
        "origin": {"type": "rtsp", "has_ptz": True, "rtsp_url": "rtsp://private.invalid",
                   "stream_username": "username", "stream_password": "password"},
    })
    assert source.origin.type == "data" and not source.origin.has_ptz
    assert not source.is_default and "transmit" not in source.metadata
    assert not source.origin.stream_password and not source.origin.rtsp_url
    assert source.ingest.mode == "direct"


def test_settings_confirmation_checks_all_drafts_before_publishing(tmp_path):
    async def run():
        store = ConfigStore(paths=UserDataPaths(tmp_path, tmp_path / "config.json", tmp_path / "files"))
        original = await store.get_config()
        settings = AppSettings(extensions={PROVIDER: {"pending": True}})
        draft = Pipeline(name="candidate", enabled=False, graph={"schema_version": 2})
        for update in (
            {"enabled": True},
            {"editor_mode": "python"},
            {"graph": {"schema_version": 2, "meta": {"result_consumer": {"id": "private"}}}},
            {"graph": {"schema_version": 2, "meta": {"automatic": {"intent_id": "private"}}}},
            {"name": "candidate"},
            {"name": "another", "display_name": "candidate"},
        ):
            async with store.preview_settings(settings, preserve_extension_settings=lambda _: False) as confirm:
                assert (await store.get_settings()).extensions[PROVIDER]["pending"]
                with pytest.raises((PipelineValidationError, PipelineAlreadyExistsError)):
                    await confirm(drafts=[draft, draft.model_copy(update=update)])
            assert await store.get_config() is original

        # An unrelated writer started outside this preview must win over its stale candidate.
        unblock = asyncio.Event()

        async def concurrent_write():
            await unblock.wait()
            await store.patch_extension_settings("concurrent", {"keep": True})

        writer = asyncio.create_task(concurrent_write())
        async with store.preview_settings(settings, preserve_extension_settings=lambda _: False) as confirm:
            unblock.set()
            await asyncio.wait_for(writer, timeout=3)
            with pytest.raises(ConfigRevisionConflictError):
                await confirm(drafts=[draft])
        current = await store.get_config()
        assert current.settings.extensions == {"concurrent": {"keep": True}}
        assert not current.pipelines
        with pytest.raises(ConfigRevisionConflictError):
            async with store.preview_settings(
                settings, expected_config=original, preserve_extension_settings=lambda _: False,
            ):
                pytest.fail("A stale import cannot be prepared")

    asyncio.run(run())
