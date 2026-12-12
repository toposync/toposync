from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from toposync.extensions.manifest import ExtensionManifest
from toposync.runtime.config_store import AppSettings, ConfigStore, UserDataPaths
from toposync.runtime.pipelines import OperatorRegistry, PipelineGraphCompiler
from toposync.runtime.pipelines.distributed import processing_server
from toposync.runtime.pipelines.distributed.orchestrator import (
    PipelinesOrchestrator,
    _processing_settings_payload,
    _remote_config_payload,
)


def extension(identifier: str, **attributes):
    class Plugin:
        def manifest(self):
            return ExtensionManifest(id=identifier, name=identifier, version="1.0", **attributes)

        async def setup(self, app, *, services, bus):
            services.register(identifier + ".probe", lambda: True)
            if identifier in ("public", "failed"):
                await services.call(
                    "pipelines.register_operator", operator_id=identifier + ".source"
                )
            if identifier == "failed":
                raise RuntimeError("controlled failure")

    return SimpleNamespace(name=identifier, value="tests:Plugin", load=lambda: Plugin)


@pytest.fixture
def worker(tmp_path, monkeypatch):
    monkeypatch.setenv("TOPOSYNC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TOPOSYNC_ROLE", "processing")
    monkeypatch.delenv("TOPOSYNC_PROCESSING_USERNAME", raising=False)
    monkeypatch.delenv("TOPOSYNC_PROCESSING_PASSWORD", raising=False)
    monkeypatch.setattr(
        "toposync.extensions.manager._iter_entry_points",
        lambda _: [
            extension("public"),
            extension("private", private_settings=True),
            extension("disabled"),
            extension("failed"),
            extension("dependent", requires_extensions=["failed"]),
            extension("incompatible", requires_core_version=">=9999"),
            extension("other"),
        ],
    )
    store = ConfigStore(paths=UserDataPaths.resolve())
    asyncio.run(
        store.replace_settings(
            AppSettings(
                core={
                    "timezone": "UTC",
                    "extension_management": {"disabled_extension_ids": ["disabled"]},
                    "installation_specific": {"label": "worker"},
                    "processing_servers": [
                        {
                            "id": "local_peer",
                            "name": "Peer",
                            "kind": "http",
                            "url": "http://peer.invalid",
                        }
                    ],
                },
                extensions={
                    identifier: {"label": "worker"}
                    for identifier in (
                        "public",
                        "private",
                        "disabled",
                        "failed",
                        "dependent",
                        "incompatible",
                        "unknown",
                        "other",
                    )
                },
            )
        )
    )
    with TestClient(processing_server.create_processing_app()) as client:
        yield client


def persisted(client):
    return asyncio.run(ConfigStore(paths=client.app.state.config_store.paths).get_settings())


def test_processing_uses_local_readiness_for_both_operators_and_settings(worker):
    manager = worker.app.state.extensions
    assert manager.shareable_extension_ids() == {"public", "other"}
    assert manager.is_ready("private") and not manager.can_share_settings("private")
    assert manager.get("disabled") is None
    assert manager.get("failed") is None
    assert manager.get("dependent") is None
    services = worker.app.state.services
    assert "public.probe" in services.list_ids()
    assert "failed.probe" not in services.list_ids()
    assert "disabled.probe" not in services.list_ids()
    registry = worker.app.state.pipeline_operator_registry
    assert registry.get("public.source") is not None
    assert registry.get("failed.source") is None

    before = persisted(worker)
    incoming = {
        "core": {
            "timezone": "America/Sao_Paulo",
            "extension_management": {},
            "installation_specific": "origin",
        },
        "extensions": {key: {"label": "origin"} for key in before.extensions},
        "managed_extension_ids": [key for key in before.extensions if key != "other"],
    }
    response = worker.post(
        "/api/processing/config", json=_remote_config_payload([], settings_payload=incoming)
    )
    assert response.status_code == 200
    after = persisted(worker)
    assert after.extensions == {**before.extensions, "public": {"label": "origin"}}
    assert after.core == {**before.core, "timezone": "America/Sao_Paulo"}
    assert (
        "managed_extension_ids" not in worker.app.state.config_store.paths.config_path.read_text()
    )


def test_origin_omission_never_erases_local_values_without_explicit_management(worker):
    before = persisted(worker)
    response = worker.post(
        "/api/processing/config", json={"settings": {"extensions": {"public": {"value": 1}}}}
    )
    assert response.status_code == 200
    changed = persisted(worker)
    assert changed.extensions == {**before.extensions, "public": {"value": 1}}
    assert changed.core == before.core

    response = worker.post(
        "/api/processing/config",
        json=_remote_config_payload(
            [],
            settings_payload={
                "extensions": {},
                "managed_extension_ids": ["public", "failed", "private", "unknown", "disabled"],
            },
        ),
    )
    assert response.status_code == 200
    after = persisted(worker)
    assert after.extensions == {
        key: value for key, value in before.extensions.items() if key != "public"
    }
    assert after.core == before.core


def test_origin_sends_only_ready_public_values_and_local_timezone(worker, monkeypatch):
    manager = worker.app.state.extensions
    local = persisted(worker)
    local.extensions["private"] = {"password": "sentinel"}
    local.core["automatic"] = {"password": "sentinel"}
    local.extensions.pop("other")
    projected = _processing_settings_payload(
        local,
        can_share_settings=manager.can_share_settings,
        shareable_extension_ids=manager.shareable_extension_ids,
    )
    assert projected == {
        "core": {"timezone": "UTC"},
        "extensions": {"public": {"label": "worker"}},
        "managed_extension_ids": ["other", "public"],
    }
    payload = _remote_config_payload([], settings_payload=projected)
    assert "sentinel" not in json.dumps(payload)
    assert payload["required_capabilities"] == ["managed_extension_settings_v1"]

    # Simulate the previous endpoint's allowlist. Unsupported capabilities are
    # checked before apply_config can mutate either settings or pipelines.
    monkeypatch.setattr(processing_server, "MANAGED_EXTENSION_SETTINGS_CAPABILITY", "unsupported")
    config_path = worker.app.state.config_store.paths.config_path
    before = config_path.read_bytes()
    assert worker.post("/api/processing/config", json=payload).status_code == 409
    assert config_path.read_bytes() == before


def test_no_projection_omits_settings_unless_timezone_is_configured():
    local = AppSettings(extensions={"unknown": {"password": "sentinel"}})
    payload = _remote_config_payload([], settings_payload=_processing_settings_payload(local))
    assert "settings" not in payload and payload["required_capabilities"] == []
    local.core["timezone"] = "UTC"
    projected = _processing_settings_payload(local)
    assert projected == {"core": {"timezone": "UTC"}, "extensions": {}, "managed_extension_ids": []}


def test_declared_operational_camera_and_streaming_settings_remain_intact():
    root = Path(__file__).resolve().parents[1] / "extensions"
    public = set()
    for name in ("cameras", "streaming"):
        manifest = root / name / "src" / f"toposync_ext_{name}" / "extension.json"
        declaration = ExtensionManifest.model_validate_json(manifest.read_text())
        assert not declaration.private_settings
        public.add(declaration.id)
    settings = AppSettings(
        extensions={
            "com.toposync.cameras": {"devices": [{"id": "camera", "sources": [{"id": "source"}]}]},
            "com.toposync.streaming": {"transmissions": [{"id": "output", "path": "test"}]},
        }
    )
    projected = _processing_settings_payload(
        settings,
        can_share_settings=public.__contains__,
        shareable_extension_ids=lambda: public,
    )
    assert projected["extensions"] == settings.extensions
    settings.extensions["com.toposync.cameras"]["devices"].clear()
    assert projected["extensions"]["com.toposync.cameras"]["devices"]


def test_processing_rejects_incomplete_management_contract_before_writing(worker):
    config_path = worker.app.state.config_store.paths.config_path
    before = config_path.read_bytes()
    for message in [
        {"settings": {"managed_extension_ids": ["public"]}},
        {"required_capabilities": ["managed_extension_settings_v1"], "settings": {}},
    ]:
        assert worker.post("/api/processing/config", json=message).status_code == 409
        assert config_path.read_bytes() == before


def test_private_edits_stay_local_and_public_changes_still_synchronize(tmp_path):
    async def scenario():
        paths = UserDataPaths(
            data_dir=tmp_path, config_path=tmp_path / "config.json", files_dir=tmp_path / "files"
        )
        store = ConfigStore(paths=paths)
        registry = OperatorRegistry()
        orchestrator = PipelinesOrchestrator(
            config_store=store,
            operator_registry=registry,
            compiler=PipelineGraphCompiler(registry),
            notifications=SimpleNamespace(),
            files_dir=paths.files_dir,
            can_share_settings=lambda identifier: identifier == "public",
            shareable_extension_ids=lambda: {"public"},
        )
        synchronize = AsyncMock(wraps=orchestrator._sync_remote_settings)
        orchestrator._sync_remote_settings = synchronize
        try:
            await orchestrator._reconcile()
            await store.patch_extension_settings("private", {"password": "sentinel"})
            await orchestrator._reconcile()
            synchronize.assert_not_awaited()
            await store.patch_extension_settings("public", {"label": "new"})
            await orchestrator._reconcile()
            await orchestrator._reconcile()
            synchronize.assert_awaited_once()
            payload = synchronize.await_args.kwargs["settings_payload"]
            assert payload["extensions"] == {"public": {"label": "new"}}
            assert "sentinel" not in json.dumps(payload)
        finally:
            await orchestrator.stop()

    asyncio.run(scenario())
