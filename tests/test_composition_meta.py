from __future__ import annotations

import asyncio

from pathlib import Path

from toposync.runtime.config_store import Composition, ConfigStore, UserDataPaths


def _create_store(tmp_path: Path) -> ConfigStore:
    data_dir = tmp_path / "data"
    paths = UserDataPaths(
        data_dir=data_dir,
        config_path=data_dir / "config.json",
        files_dir=data_dir / "files",
    )
    return ConfigStore(paths=paths)


def test_composition_meta_roundtrips_via_config_store(tmp_path: Path) -> None:
    store = _create_store(tmp_path)

    created = asyncio.run(store.create_composition(name="RoomPlan meta test", composition_id="c1"))
    updated = Composition(
        id=created.id,
        name=created.name,
        elements=[],
        meta={"source": "roomplan", "geo": {"latitude": -23.55, "longitude": -46.63}},
    )
    asyncio.run(store.set_active_composition(updated))

    reloaded_store = _create_store(tmp_path)
    loaded = asyncio.run(reloaded_store.get_active_composition())
    assert loaded.meta.get("source") == "roomplan"
    assert loaded.meta.get("geo") == {"latitude": -23.55, "longitude": -46.63}


def test_only_the_system_ground_name_is_translatable_until_explicitly_renamed(tmp_path, monkeypatch):
    from test_auth_local import _create_client, _setup_owner

    with _create_client(tmp_path, monkeypatch) as client:
        _setup_owner(client)
        ground = {"id": "ground", "name": "Térreo", "default_name_key": "ground"}
        custom = {"id": "other", "name": "Térreo"}
        assert client.get("/api/compositions").json()["compositions"] == [ground]
        assert client.post("/api/compositions", json=custom).json()["meta"] == {}
        assert client.get("/api/compositions").json()["compositions"] == [ground, custom]
        deleted = client.delete("/api/compositions/other").json()
        assert deleted["compositions"] == [ground]
        assert deleted["active_composition"]["meta"] == {"default_name_key": "ground"}

        client.patch("/api/compositions/ground/meta", json={
            "changes": {"source": "floorplan"}, "expected": {"source": None},
        }).raise_for_status()
        draft = {"id": "ground", "name": "Térreo", "elements": [{"id": "wall", "type": "wall"}]}
        saved = client.put("/api/composition", json=draft).json()
        assert saved["meta"] == {"default_name_key": "ground", "source": "floorplan"}

        renamed = client.patch("/api/compositions/ground", json={"name": "Térreo"}).json()
        assert renamed["meta"] == {"source": "floorplan"}
        assert renamed["elements"] == saved["elements"]
        # Neither an older editor snapshot nor an arbitrary metadata patch can restore the label.
        assert client.put("/api/composition", json=saved).json()["meta"] == renamed["meta"]
        patched = client.patch("/api/compositions/ground/meta", json={
            "changes": {"default_name_key": "ground"}, "expected": {"default_name_key": None},
        })
        assert patched.json()["meta"] == renamed["meta"]
        assert client.get("/api/compositions").json()["compositions"] == [{"id": "ground", "name": "Térreo"}]


def test_ground_name_edit_clears_the_label_without_inferring_it_from_legacy_text(tmp_path):
    store = _create_store(tmp_path)
    initial = asyncio.run(store.get_active_composition())
    edited = initial.model_copy(update={"name": "Main", "meta": {**initial.meta, "source": "import"}})
    saved = asyncio.run(store.set_active_composition(edited))
    assert saved.meta == {"source": "import"}
    assert asyncio.run(_create_store(tmp_path).get_active_composition()) == saved

    for name, meta in [("Térreo", {}), ("Custom", {"default_name_key": "ground"})]:
        config = asyncio.run(store.get_config()).model_copy(deep=True)
        config.compositions[0] = Composition(id="ground", name=name, meta={**meta, "source": "import"})
        store.paths.config_path.write_text(config.model_dump_json(), encoding="utf-8")
        loaded = asyncio.run(_create_store(tmp_path).get_active_composition())
        assert loaded.name == name
        assert loaded.meta == {"source": "import"}



def test_georeference_preserves_internal_coordinates_and_camera_calibration(tmp_path: Path) -> None:
    store = _create_store(tmp_path)
    asyncio.run(store.create_composition(name="Map", composition_id="map"))
    original = Composition.model_validate({
        "id": "map", "name": "Map",
        "elements": [{"id": "camera", "type": "camera", "position": {"x": 3, "y": 2, "z": -4},
                      "props": {"calibration": {"world_quad": [[0, 0], [1, 0], [1, 1], [0, 1]]}}}],
        "meta": {"source": "existing", "georeference": {
            "version": 1, "latitude": -23.55, "longitude": -46.63,
            "rotationDegrees": 37, "scale": 1.2, "axes": "x-east-z-south", "units": "metres",
        }},
    })
    asyncio.run(store.set_active_composition(original))
    loaded = asyncio.run(_create_store(tmp_path).get_active_composition())
    assert loaded.model_dump() == original.model_dump()


def test_metadata_patch_preserves_active_composition_and_concurrent_edits(tmp_path: Path) -> None:
    store = _create_store(tmp_path)
    original = asyncio.run(store.create_composition(name="First", composition_id="first"))
    original.meta = {"unrelated": "retained"}
    original.elements = Composition.model_validate({"id": "first", "name": "First", "elements": [{"id": "new", "type": "wall", "position": {"x": 12}}]}).elements
    asyncio.run(store.set_active_composition(original))
    asyncio.run(store.create_composition(name="Other tab", composition_id="second"))
    asyncio.run(store.activate_composition("second"))
    updated = asyncio.run(store.patch_composition_meta("first", changes={"georeference": {"scale": 2}}, expected={"georeference": None}))
    assert updated.elements == original.elements
    assert updated.meta == {"unrelated": "retained", "georeference": {"scale": 2}}
    assert asyncio.run(store.get_active_composition()).id == "second"
    import pytest
    with pytest.raises(ValueError, match="composition_metadata_changed"):
        asyncio.run(store.patch_composition_meta("first", changes={"georeference": {}}, expected={"georeference": None}))


def test_metadata_api_requires_expected_values_and_preserves_active(tmp_path: Path, monkeypatch) -> None:
    from fastapi.testclient import TestClient
    from toposync.app import create_app
    import toposync.extensions.manager as extensions

    monkeypatch.setenv("TOPOSYNC_DATA_DIR", str(tmp_path / "api"))
    monkeypatch.setenv("TOPOSYNC_NO_FRONTEND", "1")
    monkeypatch.setenv("TOPOSYNC_AUTH_MODE", "bypass")
    monkeypatch.setattr(extensions, "_iter_entry_points", lambda _: [])
    with TestClient(create_app()) as client:
        first = client.post("/api/compositions", json={"name": "First"}).json()
        second = client.post("/api/compositions", json={"name": "Second"}).json()
        client.post(f"/api/compositions/{second['id']}/activate")
        route = f"/api/compositions/{first['id']}/meta"
        assert client.patch(route, json={"changes": {"georeference": {}}, "expected": {}}).status_code == 400
        assert client.patch(route, json={"changes": {"georeference": {"scale": 1}}, "expected": {"georeference": None}}).status_code == 200
        assert client.patch(route, json={"changes": {"georeference": {}}, "expected": {"georeference": None}}).status_code == 409
        assert client.get("/api/composition").json()["id"] == second["id"]
        assert client.patch("/api/compositions/missing/meta", json={"changes": {}, "expected": {}}).status_code == 404


def test_first_space_claim_is_conditional_and_persists_the_explicit_default_name(tmp_path, monkeypatch):
    from test_auth_local import _create_client, _setup_owner

    with _create_client(tmp_path, monkeypatch) as client:
        _setup_owner(client)
        index = client.get("/api/compositions").json()
        assert index["first_space_pending"] is True
        assert index["can_manage"] is True
        assert index["active_composition_id"] == "ground"
        url = "/api/compositions/ground"
        assert client.patch(url, json={"name": "  ", "first_space": True}).status_code == 400
        assert client.get("/api/compositions").json() == index
        first = client.patch(url, json={"name": "  Térreo  ", "first_space": True})
        assert first.status_code == 200
        assert first.json()["meta"] == {}
        assert client.patch(url, json={"name": "Second tab", "first_space": True}).status_code == 409
        assert client.get("/api/compositions").json() == {
            "first_space_pending": False, "can_manage": True, "active_composition_id": "ground",
            "compositions": [{"id": "ground", "name": "Térreo"}],
        }

    restored = asyncio.run(_create_store(tmp_path).get_config())
    assert not restored.first_space_pending
    assert restored.compositions == [Composition(id="ground", name="Térreo")]


def test_first_space_is_never_required_of_a_member_without_management(tmp_path, monkeypatch):
    from test_auth_local import _create_client, _setup_owner

    with _create_client(tmp_path, monkeypatch) as client:
        _setup_owner(client)
        client.post("/api/access/users", json={
            "username": "reader", "display_name": "Reader", "role": "member", "password": "password123",
        }).raise_for_status()
        client.cookies.clear()
        client.post("/api/auth/login", json={
            "username": "reader", "password": "password123", "device_label": "pytest",
        }).raise_for_status()
        index = client.get("/api/compositions").json()
        assert index["first_space_pending"] is True
        assert index["can_manage"] is False
        response = client.patch("/api/compositions/ground", json={"name": "Forbidden", "first_space": True})
        assert response.status_code == 403
        assert client.get("/api/compositions").json() == index


def test_preferences_preserve_pending_and_legacy_profiles_never_opt_in(tmp_path):
    import json

    store = _create_store(tmp_path)
    initial = asyncio.run(store.get_config())
    asyncio.run(store.replace_settings(initial.settings))
    restored = asyncio.run(_create_store(tmp_path).get_config())
    assert restored.first_space_pending
    legacy = json.loads(restored.model_dump_json())
    del legacy["first_space_pending"]
    store.paths.config_path.write_text(json.dumps(legacy), encoding="utf-8")
    assert not asyncio.run(_create_store(tmp_path).get_config()).first_space_pending


def test_older_clients_complete_first_space_on_any_deliberate_write(tmp_path):
    import pytest

    async def check(action: str):
        store = _create_store(tmp_path / action)
        initial = await store.get_active_composition()
        if action == "save":
            await store.set_active_composition(initial)
        elif action == "metadata":
            await store.patch_composition_meta(initial.id, changes={"source": "imported"}, expected={"source": None})
        elif action == "rename":
            await store.rename_composition(initial.id, name="Home")
        elif action == "new":
            await store.create_composition(name="Second", composition_id="second")
            await store.delete_composition("second")
        elif action == "import":
            from toposync.runtime.composition_packages import revision

            config = await store.get_config()
            await store.import_composition_package(config, expected_revision=revision(config), files={})
        reopened = _create_store(tmp_path / action)
        assert not (await reopened.get_config()).first_space_pending
        with pytest.raises(ValueError, match="first_space_changed"):
            await reopened.rename_composition(initial.id, name="Other tab", first_space=True)

    for action in ("save", "metadata", "rename", "new", "import"):
        asyncio.run(check(action))


def test_initial_view_choice_roundtrips_per_space_and_requires_write_access(tmp_path, monkeypatch):
    from test_auth_local import _create_client, _setup_owner

    with _create_client(tmp_path, monkeypatch) as client:
        _setup_owner(client)
        first = client.get("/api/composition").json()
        first["elements"] = [{"id": "home", "type": "com.toposync.structural.area"}]
        first["meta"]["initial_view_area_id"] = "home"
        first = client.put("/api/composition", json=first).json()
        assert first["meta"]["initial_view_area_id"] == "home"

        second = client.post("/api/compositions", json={"id": "upper", "name": "Upper"}).json()
        assert "initial_view_area_id" not in second["meta"]
        second["elements"] = [{"id": "bedroom", "type": "com.toposync.structural.area"}]
        second["meta"]["initial_view_area_id"] = "bedroom"
        second = client.put("/api/composition", json=second).json()
        assert client.post("/api/compositions/ground/activate").json() == first
        assert client.post("/api/compositions/upper/activate").json() == second
        del second["meta"]["initial_view_area_id"]
        assert client.put("/api/composition", json=second).json() == second
        assert client.post("/api/compositions/ground/activate").json() == first

        client.post("/api/access/users", json={
            "username": "reader", "display_name": "Reader", "role": "member", "password": "password123",
        }).raise_for_status()
        client.cookies.clear()
        client.post("/api/auth/login", json={
            "username": "reader", "password": "password123", "device_label": "pytest",
        }).raise_for_status()
        assert client.get("/api/composition").json() == first
        assert client.put("/api/composition", json={**first, "meta": {}}).status_code == 403
        assert client.get("/api/composition").json() == first
