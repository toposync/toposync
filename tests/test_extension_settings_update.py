"""Nested extension updates preserve concurrent edits and reject stale revisions."""
import asyncio
from pathlib import Path
from functools import partial

import pytest
from fastapi.testclient import TestClient

from toposync.app import create_app
from toposync.runtime.config_store import ConfigStore, UserDataPaths
from toposync.runtime.config_store import AppSettings
from toposync.extensions.manifest import ExtensionManifest


class PublicSettingsPlugin:
    def manifest(self):
        return ExtensionManifest(id="example", name="Example", version="1.0")

    async def setup(self, app, *, bus, services):
        pass


class SettingsEntryPoint:
    name = "example"
    value = "tests:PublicSettingsPlugin"

    def load(self):
        return PublicSettingsPlugin


@pytest.mark.parametrize("availability", ["active", "disabled", "incompatible", "removed"])
def test_private_settings_are_hidden_and_preserved(tmp_path, monkeypatch, availability):
    monkeypatch.setenv("TOPOSYNC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TOPOSYNC_AUTH_MODE", "bypass")
    monkeypatch.setenv("TOPOSYNC_NO_FRONTEND", "1")

    class PrivatePlugin(PublicSettingsPlugin):
        def manifest(self):
            return ExtensionManifest(id="private", name="Private", version="1.0", private_settings=True,
                requires_core_version=">=999" if availability == "incompatible" else None)

    class PrivateEntryPoint(SettingsEntryPoint):
        name = "private"
        value = "tests:PrivatePlugin"

        def load(self):
            return PrivatePlugin

    monkeypatch.setattr("toposync.extensions.manager._iter_entry_points",
        lambda _: [SettingsEntryPoint()] + ([] if availability == "removed" else [PrivateEntryPoint()]))
    if availability == "disabled":
        monkeypatch.setattr("toposync.app.disabled_extension_ids_from_settings", lambda _: {"private"})
    with TestClient(create_app()) as client:
        store = client.app.state.config_store
        secret = {"password": "synthetic-secret"}
        client.portal.call(store.patch_extension_settings, "private", secret)
        client.portal.call(store.patch_extension_settings, "example", {"label": "before"})
        response = client.get("/api/settings")
        assert response.status_code == 200 and "synthetic-secret" not in response.text
        public = response.json()
        assert "private" not in public["extensions"]
        public["extensions"]["example"]["label"] = "after"
        # A stale public snapshot must also preserve private data added or changed since its read.
        client.portal.call(store.patch_extension_settings, "private", {"password": "new-secret"})
        client.portal.call(store.patch_extension_settings, "removed-after-read", secret)
        saved = client.put("/api/settings", json=public)
        assert saved.status_code == 200 and "secret" not in saved.text
        assert saved.json()["extensions"]["example"] == {"label": "after"}
        assert client.portal.call(store.get_extension_settings, "private") == {"password": "new-secret"}
        assert client.portal.call(store.get_extension_settings, "removed-after-read") == secret
        for identifier in ("private", "removed-after-read"):
            rejected = client.patch(f"/api/settings/extensions/{identifier}", json={"password": "overwrite"})
            assert rejected.status_code == 403 and "secret" not in rejected.text
        public["extensions"]["private"] = {"password": "overwrite"}
        assert client.put("/api/settings", json=public).status_code == 403
        assert client.portal.call(store.get_extension_settings, "private") == {"password": "new-secret"}
        patched = client.patch("/api/settings/extensions/example", json={"label": "patch"})
        assert patched.status_code == 200 and patched.json()["settings"] == {"label": "patch"}


def test_settings_services_share_the_host_store(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("TOPOSYNC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TOPOSYNC_AUTH_MODE", "bypass")
    monkeypatch.setenv("TOPOSYNC_NO_FRONTEND", "1")
    monkeypatch.setattr("toposync.extensions.manager._iter_entry_points", lambda _group: [SettingsEntryPoint()])
    with TestClient(create_app()) as client:
        services = client.app.state.services

        def call(service_id: str, **kwargs):
            return client.portal.call(partial(services.call, service_id, **kwargs))

        assert call("extensions.settings.get", extension_id="example") == {}
        call("extensions.settings.update", extension_id="example",
             updater=lambda _: {"managed": {"revision": 1}})
        snapshot = call("extensions.settings.get", extension_id="example")
        snapshot["managed"]["revision"] = 99
        assert call("extensions.settings.get", extension_id="example") == {
            "managed": {"revision": 1}
        }
        call("extensions.settings.register_patch_filter", extension_id="example",
             callback=lambda current, proposed: {**proposed, "managed": current["managed"]})
        response = client.patch("/api/settings/extensions/example", json={
            "managed": {"revision": 99}, "label": "kept",
        })
        assert response.status_code == 200
        assert call("extensions.settings.get", extension_id="example") == {
            "managed": {"revision": 1}, "label": "kept",
        }


def test_nested_extension_updates_are_atomic_and_isolated(tmp_path: Path) -> None:
    async def run() -> None:
        store = ConfigStore(paths=UserDataPaths(
            data_dir=tmp_path, config_path=tmp_path / "config.json", files_dir=tmp_path / "files"
        ))
        await store.patch_extension_settings("example", {"revision": 0, "items": {"kept": 1}})

        def modify(key: str):
            def update(current: dict) -> dict:
                current["items"][key] = True
                current["revision"] += 1
                return current
            return update

        first, second = await asyncio.gather(
            store.update_extension_settings("example", modify("first")),
            store.update_extension_settings("example", modify("second")),
        )
        second["items"].clear()
        settings = (await store.get_settings()).extensions["example"]
        assert settings == {"revision": 2, "items": {"kept": 1, "first": True, "second": True}}
        before = (tmp_path / "config.json").read_bytes()

        def stale(current: dict) -> dict:
            current["items"].clear()
            if current["revision"] != first["revision"]:
                raise ValueError("revision_changed")
            return current

        with pytest.raises(ValueError, match="revision_changed"):
            await store.update_extension_settings("example", stale)
        assert (tmp_path / "config.json").read_bytes() == before
        assert (await store.get_settings()).extensions["example"] == settings
        for invalid in ([], {"bad": float("nan")}):
            with pytest.raises(ValueError):
                await store.update_extension_settings("example", lambda _: invalid)
        reloaded = ConfigStore(paths=store.paths)
        assert (await reloaded.get_settings()).extensions["example"] == settings
    asyncio.run(run())


def test_client_patch_filters_protect_managed_values_under_the_lock(tmp_path: Path) -> None:
    async def run() -> None:
        store = ConfigStore(paths=UserDataPaths(
            data_dir=tmp_path, config_path=tmp_path / "config.json", files_dir=tmp_path / "files"
        ))
        await store.patch_extension_settings("example", {"managed": {"revision": 1}, "label": "old"})

        def protect(current: dict, proposed: dict) -> dict:
            proposed["managed"] = current["managed"]
            return proposed

        store.register_extension_settings_patch_filter("example", protect)
        await store.update_extension_settings("example", lambda current: {
            **current, "managed": {"revision": 2}
        })
        updated = await store.patch_extension_settings("example", {
            "managed": {"revision": 1}, "label": "new"
        })
        assert updated == {"managed": {"revision": 2}, "label": "new"}
        await store.replace_settings(AppSettings(extensions={"example": {
            "managed": {"revision": 0}, "label": "replacement"
        }}))
        assert (await store.get_settings()).extensions["example"] == {
            "managed": {"revision": 2}, "label": "replacement"
        }
        before = store.paths.config_path.read_bytes()

        def reject(current: dict, proposed: dict) -> dict:
            current.clear()
            raise ValueError("rejected_patch")

        store.register_extension_settings_patch_filter("example", reject)
        with pytest.raises(ValueError, match="rejected_patch"):
            await store.patch_extension_settings("example", {"label": "lost"})
        assert store.paths.config_path.read_bytes() == before
    asyncio.run(run())
