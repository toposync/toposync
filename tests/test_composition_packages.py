from __future__ import annotations

import asyncio
import copy
import io
import json
import stat
import zipfile
from importlib.metadata import EntryPoint
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from toposync.runtime.composition_packages import (
    digest, install_composition_package_routes, json_bytes, read_package, sanitize,
)
from toposync.runtime.config_store import (
    Composition, CompositionElement, ConfigStore, Pipeline, UserDataPaths,
)
from toposync_ext_cameras.composition_package import CameraCompositionPackage
from toposync_ext_cameras.source_panorama import _identity, _geometry_identity, SourcePanoramaService


def install_package_services(app):
    from toposync.runtime.composition_files import register_core_package_elements, register_package_element
    from toposync.runtime.event_bus import EventBus
    from toposync.runtime.services import ServiceRegistry
    from toposync_ext_images.plugin import ImagesExtension
    from toposync_ext_structural.plugin import StructuralExtension

    services = app.state.services = ServiceRegistry()
    register_core_package_elements(services)
    for plugin in (ImagesExtension(), StructuralExtension()):
        asyncio.run(plugin.setup(app, bus=EventBus(), services=services))
    # The panorama fixture uses the camera adapter without starting any hardware or transport.
    register_package_element(
        services, owner="com.toposync.cameras", element_type="com.toposync.cameras.camera",
    )


def make_app(directory):
    store = ConfigStore(paths=UserDataPaths(data_dir=directory, config_path=directory / "config.json", files_dir=directory / "files"))
    asyncio.run(store.load())
    app = FastAPI()
    app.state.config_store = store

    def authorize(request, **_):
        if request.headers.get("authorization") != "test-owner":
            raise HTTPException(401)

    install_package_services(app)
    install_composition_package_routes(app, authorize)
    service = object.__new__(SourcePanoramaService)
    service.store = store
    service.authorize = authorize
    app.state.composition_package_cameras = CameraCompositionPackage(service)
    return app, store, TestClient(app, headers={"authorization": "test-owner"})


def source_settings():
    return {"schema_version": 4, "devices": [{
        "id": "camera-a", "name": "Camera A", "control": {"type": "onvif", "password": "never-export"},
        "sources": [{"id": "main", "name": "Main", "kind": "video", "enabled": True,
                     "origin": {"type": "rtsp", "rtsp_url": "rtsp://user:never-export@synthetic.invalid/video"},
                     "metadata": {"untouched": "keep"}}],
    }]}


def composition(with_camera=False):
    elements = [CompositionElement(id="background", type="com.toposync.images.image", props={"dir": "plans", "file": "floor.png"})]
    if with_camera:
        elements.append(CompositionElement(id="camera-element", type="com.toposync.cameras.camera", props={
            "camera_id": "camera-a", "source_id": "main", "calibrated_views": [{"signature": "original-signature"}],
        }))
    return Composition(id="laboratory", name="Laboratory", elements=elements)


def populate(store, with_camera=False):
    asyncio.run(store.set_active_composition(composition(with_camera)))
    directory = store.paths.files_dir / "plans"
    directory.mkdir(parents=True)
    (directory / "floor.png").write_bytes(b"synthetic-floor")
    if with_camera:
        asyncio.run(store.patch_extension_settings("com.toposync.cameras", source_settings()))


def preview(client, package, mapping=None):
    return client.post("/api/compositions/package/preview", content=package, headers={
        "x-composition-mapping": json.dumps(mapping or {}),
    })


def apply(client, package, plan, mapping=None):
    return client.post("/api/compositions/package/import", content=package, headers={
        "x-composition-mapping": json.dumps(mapping or {}),
        "x-package-sha256": plan["package_sha256"], "x-destination-revision": plan["destination_revision"],
    })


def rewrite(package, change):
    with zipfile.ZipFile(io.BytesIO(package)) as source:
        manifest = json.loads(source.read("manifest.json"))
        files = {name: source.read(name) for name in source.namelist() if name != "manifest.json"}
    change(manifest, files)
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as target:
        target.writestr("manifest.json", json_bytes(manifest))
        for name, data in files.items():
            target.writestr(name, data)
    return output.getvalue()


@pytest.fixture
def pair(tmp_path):
    first = make_app(tmp_path / "first")
    second = make_app(tmp_path / "second")
    populate(first[1])
    yield first, second
    first[2].close()
    second[2].close()


def test_two_instances_roundtrip_reopen_and_idempotency(pair):
    (_, origin, source), (_, destination, target) = pair
    config = asyncio.run(origin.load())
    config.pipelines.append(Pipeline(name="private_pipeline", enabled=True, graph={"schema_version": 2, "nodes": []}))
    asyncio.run(origin._persist_locked(config))
    package = source.get("/api/compositions/laboratory/package").content
    manifest, _ = read_package(package)
    assert manifest["pipelines"] == []
    plan = preview(target, package).json()
    assert plan["composition_action"] == "create"
    assert plan["create_files"] == ["files/plans/floor.png"]
    assert apply(target, package, plan).status_code == 200
    reopened = ConfigStore(paths=destination.paths)
    restored = asyncio.run(reopened.load())
    assert next(item for item in restored.compositions if item.id == "laboratory") == composition()
    assert restored.pipelines == []
    assert (destination.paths.files_dir / "plans/floor.png").read_bytes() == b"synthetic-floor"
    repeated = preview(target, package).json()
    assert repeated["composition_action"] == "reuse"
    assert not repeated["create_files"]
    assert apply(target, package, repeated).status_code == 200


def test_explicit_pipeline_selection_never_activates(pair):
    (_, origin, source), (_, destination, target) = pair
    config = asyncio.run(origin.load())
    config.pipelines.append(Pipeline(name="selected", enabled=True, graph={"schema_version": 2, "nodes": []}))
    asyncio.run(origin._persist_locked(config))
    package = source.get("/api/compositions/laboratory/package?pipelines=selected").content
    plan = preview(target, package).json()
    assert apply(target, package, plan).status_code == 200
    assert not asyncio.run(destination.load()).pipelines[0].enabled


def test_missing_background_is_declared_as_source_problem(pair):
    (_, origin, source), (_, _, target) = pair
    (origin.paths.files_dir / "plans/floor.png").unlink()
    package = source.get("/api/compositions/laboratory/package").content
    plan = preview(target, package).json()
    assert plan["pending"] == ["missing_source_file:files/plans/floor.png"]
    assert apply(target, package, plan).status_code == 200


def test_crossing_elements_and_explicit_references_survive_package_reopen(pair):
    from toposync.runtime.pipelines.templates import build_pipeline_graph_v2
    from toposync_ext_cameras.line_barriers import resolve_barriers

    (_, origin, source), (_, destination, target) = pair
    fixture = Path(__file__).parent / "fixtures" / "structural_crossings.json"
    scene = Composition.model_validate(json.loads(fixture.read_text())["composition"])
    asyncio.run(origin.set_active_composition(scene))
    selected = [element.id for element in scene.elements]
    graph = build_pipeline_graph_v2(
        graph_uid="crossing",
        nodes=[{
            "id": "crossing", "operator": "camera.line_crossing",
            "config": {"composition_id": scene.id, "element_ids": selected, "categories": ["dog"]},
        }],
        edges=[],
    )
    config = asyncio.run(origin.load())
    config.pipelines.append(Pipeline(name="crossing", enabled=True, graph=graph))
    asyncio.run(origin._persist_locked(config))
    package = source.get(f"/api/compositions/{scene.id}/package?pipelines=crossing")
    assert package.status_code == 200
    plan = preview(target, package.content).json()
    assert apply(target, package.content, plan).status_code == 200
    restored = asyncio.run(ConfigStore(paths=destination.paths).load())
    imported = next(item for item in restored.compositions if item.id == scene.id)
    assert resolve_barriers(imported, selected) == resolve_barriers(scene, selected)
    assert restored.pipelines[0].graph == graph
    assert restored.pipelines[0].enabled is False


def test_collision_and_revision_preserve_previous_data(pair):
    (_, _, source), (_, destination, target) = pair
    package = source.get("/api/compositions/laboratory/package").content
    plan = preview(target, package).json()
    asyncio.run(destination.create_composition(name="Concurrent work", composition_id="concurrent"))
    assert apply(target, package, plan).status_code == 409
    assert not (destination.paths.files_dir / "plans/floor.png").exists()
    asyncio.run(destination.set_active_composition(Composition(id="laboratory", name="Do not overwrite")))
    conflict = preview(target, package).json()
    assert "composition_collision:laboratory" in conflict["conflicts"]
    assert apply(target, package, conflict).status_code == 409
    assert (asyncio.run(destination.get_active_composition())).name == "Do not overwrite"


def test_file_collision_is_never_overwritten(pair):
    (_, _, source), (_, destination, target) = pair
    package = source.get("/api/compositions/laboratory/package").content
    folder = destination.paths.files_dir / "plans"
    folder.mkdir()
    (folder / "floor.png").write_bytes(b"destination")
    plan = preview(target, package).json()
    assert "file_collision:files/plans/floor.png" in plan["conflicts"]
    assert apply(target, package, plan).status_code == 409
    assert (folder / "floor.png").read_bytes() == b"destination"


def test_failure_rolls_back_new_files_and_preserves_configuration(pair, monkeypatch):
    (_, _, source), (_, destination, target) = pair
    package = source.get("/api/compositions/laboratory/package").content
    plan = preview(target, package).json()
    before = destination.paths.config_path.read_bytes()
    async def fail(_):
        raise OSError("simulated disk failure")
    with monkeypatch.context() as failure:
        failure.setattr(destination, "_persist_locked", fail)
        rejected = apply(target, package, plan)
    assert rejected.status_code == 503
    assert rejected.json() == {"detail": "package_storage_unavailable"}
    assert destination.paths.config_path.read_bytes() == before
    assert not (destination.paths.files_dir / "plans/floor.png").exists()
    assert not list(destination.paths.data_dir.glob(".composition-import-*"))
    repaired = preview(target, package).json()
    assert apply(target, package, repaired).status_code == 200
    assert (destination.paths.files_dir / "plans/floor.png").read_bytes() == b"synthetic-floor"


@pytest.mark.parametrize("path", ["../config.json", "/config.json", "files/../config.json", "files\\bad", "runtime/auth.sqlite3"])
def test_rejects_unsafe_paths(pair, path):
    (_, _, source), (_, _, target) = pair
    package = source.get("/api/compositions/laboratory/package").content
    malicious = rewrite(package, lambda manifest, files: files.update({path: b"bad"}))
    assert preview(target, malicious).status_code == 400


def test_rejects_corruption_duplicate_symlink_limits_and_credentials(pair, monkeypatch):
    (_, _, source), (_, _, target) = pair
    package = source.get("/api/compositions/laboratory/package").content
    corrupt = rewrite(package, lambda manifest, files: files.update({"files/plans/floor.png": b"corrupt"}))
    assert preview(target, corrupt).status_code == 400
    secret = rewrite(package, lambda manifest, files: manifest["composition"]["meta"].update({"password": "hidden"}))
    assert preview(target, secret).status_code == 400
    output = io.BytesIO(package)
    with zipfile.ZipFile(output, "a") as archive:
        info = zipfile.ZipInfo("files/link")
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        archive.writestr(info, "../outside")
    assert preview(target, output.getvalue()).status_code == 400
    import toposync.runtime.composition_packages as module
    monkeypatch.setattr(module, "MAX_FILES", 1)
    assert preview(target, package).status_code == 400


def test_authentication_required(pair):
    (_, _, source), (_, _, target) = pair
    response = source.get("/api/compositions/laboratory/package", headers={"authorization": ""})
    assert response.status_code == 401
    assert target.post("/api/compositions/package/preview", headers={"authorization": ""}, content=b"bad").status_code == 401


@pytest.mark.parametrize("divergent", [False, True])
def test_explicit_mapping_identity_and_credentials_preserved(tmp_path, divergent):
    _, origin, source = make_app(tmp_path / "source")
    _, destination, target = make_app(tmp_path / "target")
    populate(origin, with_camera=True)
    settings = source_settings()
    camera, original_source = settings["devices"][0], settings["devices"][0]["sources"][0]
    artifact_id, job_id = "a" * 32, "b" * 32
    original_source["metadata"]["panorama"] = {"active": {"artifact_id": artifact_id, "revision": 1}}
    asyncio.run(origin.patch_extension_settings("com.toposync.cameras", settings))
    artifact_dir = origin.paths.data_dir / f"runtime/cameras/source-panorama/artifacts/{artifact_id}"
    artifact_dir.mkdir(parents=True)
    artifact = {"id": artifact_id, "camera_id": camera["id"], "source_id": original_source["id"], "_job_id": job_id,
                "_files": {"panorama": "panorama.png"}, "crop": {"u_start": 0, "u_width": 1, "v_start": 0, "v_height": 1},
                "_identity": _identity(camera, original_source), "_geometry_identity": _geometry_identity(camera, original_source)}
    (artifact_dir / "artifact.json").write_bytes(json_bytes(artifact))
    (artifact_dir / "panorama.png").write_bytes(b"synthetic-panorama")
    job_dir = origin.paths.data_dir / f"runtime/cameras/source-panorama/jobs/{job_id}"
    job_dir.mkdir(parents=True)
    (job_dir / "job.json").write_bytes(json_bytes({"id": job_id, "camera_id": camera["id"], "source_id": original_source["id"],
                                                "created_at": 1, "status": "completed", "source_url": "rtsp://user:never-export@synthetic.invalid/video"}))
    destination_settings = source_settings()
    if divergent:
        destination_settings["devices"][0]["sources"][0]["origin"]["rtsp_url"] = "rtsp://destination:keep-password@different.invalid/relay"
    asyncio.run(destination.patch_extension_settings("com.toposync.cameras", destination_settings))
    before_credentials = copy.deepcopy(destination_settings["devices"][0])
    package = source.get("/api/compositions/laboratory/package").content
    manifest, files = read_package(package)
    assert b"never-export" not in json_bytes(manifest)
    assert all(b"never-export" not in value for value in files.values())
    missing = preview(target, package).json()
    assert "explicit_source_mapping_required:camera-a/main" in missing["conflicts"]
    mapping = {"camera-a/main": "camera-a/main"}
    plan = preview(target, package, mapping).json()
    assert ("calibration_identity_review:camera-a/main" in plan["pending"]) == divergent
    assert plan["restart_required"]
    assert apply(target, package, plan, mapping).status_code == 200
    settings_after = asyncio.run(destination.get_settings()).extensions["com.toposync.cameras"]
    camera_after = settings_after["devices"][0]
    assert camera_after["control"] == before_credentials["control"]
    assert camera_after["sources"][0]["origin"] == before_credentials["sources"][0]["origin"]
    assert camera_after["sources"][0]["metadata"]["untouched"] == "keep"
    assert bool(camera_after["sources"][0]["metadata"].get("panorama")) != divergent
    restored_artifact = json.loads((destination.paths.data_dir / f"runtime/cameras/source-panorama/artifacts/{artifact_id}/artifact.json").read_bytes())
    assert restored_artifact["_identity"] == artifact["_identity"]
    assert restored_artifact["_geometry_identity"] == artifact["_geometry_identity"]
    source.close()
    target.close()


def test_sanitizes_urls_and_sensitive_keys_recursively():
    assert sanitize({"nested": [{"url": "rtsp://user:password@camera.test/a?token=abc", "password": "bad"}]}) == {
        "nested": [{"url": "rtsp://camera.test/a"}],
    }


def test_full_application_authenticated_transfer_and_reopen(tmp_path, monkeypatch):
    from toposync.app import create_app
    import toposync.extensions.manager as extension_manager
    from test_auth_local import _setup_owner

    monkeypatch.setenv("TOPOSYNC_AUTH_MODE", "enforced")
    monkeypatch.setenv("TOPOSYNC_NO_FRONTEND", "1")
    monkeypatch.setattr(extension_manager, "_iter_entry_points", lambda _group: [
        EntryPoint(name="images", value="toposync_ext_images.plugin:ImagesExtension", group="toposync.extensions"),
    ])
    monkeypatch.setenv("TOPOSYNC_DATA_DIR", str(tmp_path / "real-source"))
    with TestClient(create_app()) as source:
        _setup_owner(source)
        response = source.put("/api/composition", json=composition().model_dump())
        assert response.status_code == 200
        path = tmp_path / "real-source/files/plans"
        path.mkdir(parents=True)
        (path / "floor.png").write_bytes(b"synthetic-floor")
        response = source.get("/api/compositions/laboratory/package")
        assert response.status_code == 200
        package = response.content
        source.cookies.clear()
        assert source.get("/api/compositions/laboratory/package").status_code == 401
    monkeypatch.setenv("TOPOSYNC_DATA_DIR", str(tmp_path / "real-target"))
    with TestClient(create_app()) as target:
        _setup_owner(target)
        plan = preview(target, package).json()
        assert apply(target, package, plan).status_code == 200
        assert target.post("/api/compositions/laboratory/activate").status_code == 200
        assert target.get("/api/composition").json() == composition().model_dump()
        assert target.get("/files/plans/floor.png").content == b"synthetic-floor"
        target.cookies.clear()
        assert preview(target, package).status_code == 401
        assert apply(target, package, plan).status_code == 401
    with TestClient(create_app()) as reopened:
        assert reopened.post("/api/auth/login", json={"username": "owner", "password": "password123"}).status_code == 200
        assert reopened.get("/api/composition").json()["id"] == "laboratory"
        assert reopened.get("/files/plans/floor.png").content == b"synthetic-floor"


def test_export_preserves_file_visibility_boundary(tmp_path, monkeypatch):
    from toposync.app import create_app
    import toposync.extensions.manager as extension_manager
    from test_auth_local import _setup_owner
    monkeypatch.setenv("TOPOSYNC_AUTH_MODE", "enforced")
    monkeypatch.setenv("TOPOSYNC_NO_FRONTEND", "1")
    monkeypatch.setenv("TOPOSYNC_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(extension_manager, "_iter_entry_points", lambda _group: [
        EntryPoint(name="images", value="toposync_ext_images.plugin:ImagesExtension", group="toposync.extensions"),
    ])
    with TestClient(create_app()) as client:
        _setup_owner(client)
        assert client.put("/api/composition", json=composition().model_dump()).status_code == 200
        folder = tmp_path / "data/files/plans"
        folder.mkdir(parents=True)
        (folder / "floor.png").write_bytes(b"private-file")
        assert client.post("/api/access/users", json={
            "username": "admin", "display_name": "Admin", "role": "admin", "password": "isolated-password",
        }).status_code == 200
        client.cookies.clear()
        assert client.post("/api/auth/login", json={"username": "admin", "password": "isolated-password"}).status_code == 200
        assert client.get("/files/plans/floor.png").status_code == 404
        assert client.get("/api/compositions/laboratory/package").status_code == 404


def test_pipeline_credential_references_are_excluded_before_collecting_files(pair):
    (_, origin, source), _ = pair
    folder = origin.paths.files_dir / "keys"
    folder.mkdir()
    (folder / "client.key").write_bytes(b"private-material")
    config = asyncio.run(origin.load())
    config.pipelines.append(Pipeline(name="selected", graph={
        "schema_version": 2, "nodes": [{"config": {"credential_file": {"dir": "keys", "file": "client.key"}}}],
    }))
    asyncio.run(origin._persist_locked(config))
    response = source.get("/api/compositions/laboratory/package?pipelines=selected")
    manifest, files = read_package(response.content)
    assert "files/keys/client.key" not in files
    assert "credential_file" not in str(manifest)


def test_missing_panorama_and_corrupt_unreferenced_job(tmp_path):
    _, origin, source = make_app(tmp_path / "origin")
    _, destination, target = make_app(tmp_path / "destination")
    populate(origin, with_camera=True)
    settings = source_settings()
    settings["devices"][0]["sources"][0]["metadata"]["panorama"] = {
        "active": {"artifact_id": "e" * 32, "revision": 1},
    }
    asyncio.run(origin.patch_extension_settings("com.toposync.cameras", settings))
    asyncio.run(destination.patch_extension_settings("com.toposync.cameras", source_settings()))
    package = source.get("/api/compositions/laboratory/package").content
    mapping = {"camera-a/main": "camera-a/main"}
    result = preview(target, package, mapping).json()
    assert f'missing_source_file:runtime/cameras/source-panorama/artifacts/{"e" * 32}/artifact.json' in result["pending"]
    def inject(manifest, files):
        path = f'runtime/cameras/source-panorama/jobs/{"f" * 32}/job.json'
        data = json_bytes({"id": "f" * 32})
        files[path] = data
        manifest["files"].append({"path": path, "size": len(data), "sha256": digest(data)})
    assert preview(target, rewrite(package, inject), mapping).status_code == 400
    assert not (destination.paths.data_dir / "runtime").exists()
    source.close()
    target.close()


def test_external_edit_and_destination_symlink_block_import(pair, tmp_path):
    (_, _, source), (_, destination, target) = pair
    package = source.get("/api/compositions/laboratory/package").content
    plan = preview(target, package).json()
    current = json.loads(destination.paths.config_path.read_bytes())
    current["compositions"][0]["name"] = "External change"
    destination.paths.config_path.write_bytes(json_bytes(current))
    assert apply(target, package, plan).status_code == 409
    outside = tmp_path / "outside"
    outside.mkdir()
    (destination.paths.files_dir / "plans").symlink_to(outside, target_is_directory=True)
    assert preview(target, package).status_code == 400
    assert not list(outside.iterdir())


def test_cancelled_client_waits_for_commit_before_releasing_files(tmp_path, monkeypatch):
    from toposync.runtime.composition_packages import revision
    _, store, client = make_app(tmp_path / "cancelled")
    async def scenario():
        current = await store.load()
        candidate = current.model_copy(deep=True)
        candidate.compositions.append(composition())
        started, release = asyncio.Event(), asyncio.Event()
        persist = store._persist_locked
        async def delayed(value):
            started.set()
            await release.wait()
            return await persist(value)
        monkeypatch.setattr(store, "_persist_locked", delayed)
        operation = asyncio.create_task(store.import_composition_package(
            candidate, expected_revision=revision(current), files={"files/plans/floor.png": b"complete"}))
        await started.wait()
        operation.cancel()
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await operation
        assert any(item.id == "laboratory" for item in (await store.load()).compositions)
        assert (store.paths.files_dir / "plans/floor.png").read_bytes() == b"complete"
    asyncio.run(scenario())
    client.close()


def test_panorama_service_recognizes_import_after_restart_without_capture(tmp_path):
    from test_camera_source_panorama_api import make_app as panorama_app, create, wait_done, BASE, JOBS

    source_app, _, source_service, _ = panorama_app(tmp_path / "source")
    source_app.state.composition_package_cameras = CameraCompositionPackage(source_service)
    install_package_services(source_app)
    install_composition_package_routes(source_app, source_service.authorize)
    with TestClient(source_app) as source:
        selected = Composition(id="panorama-map", name="Panorama map", elements=[
            CompositionElement(id="camera", type="com.toposync.cameras.camera", props={"camera_id": "simulated", "source_id": "main"}),
        ])
        source.portal.call(source_app.state.config_store.set_active_composition, selected)
        job = wait_done(source, create(source))
        assert job["status"] == "ready"
        original_identity = source_service.jobs[job["id"]]["_identity"]
        panorama = source.get(BASE).json()["active"]
        original_image = source.get(panorama["image_url"]).content
        package_response = source.get("/api/compositions/panorama-map/package")
        assert package_response.status_code == 200, package_response.text
        package = package_response.content
        manifest, payloads = read_package(package)
        assert manifest["relocated_records"]
        imported_job = json.loads(payloads[f"runtime/cameras/source-panorama/jobs/{job['id']}/job.json"])
        assert all(not item["path"].startswith("/") for item in imported_job["_captures"])
        source.portal.call(source_service.shutdown)
    target_app, _, target_service, _ = panorama_app(tmp_path / "target")
    target_app.state.composition_package_cameras = CameraCompositionPackage(target_service)
    install_package_services(target_app)
    install_composition_package_routes(target_app, target_service.authorize)
    mapping = {"simulated/main": "simulated/main"}
    with TestClient(target_app) as target:
        response = preview(target, package, mapping)
        assert response.status_code == 200, response.text
        plan = response.json()
        assert not plan["conflicts"], plan
        assert apply(target, package, plan, mapping).status_code == 200
        assert plan["restart_required"]
        assert target_service.jobs == {}
        target.portal.call(target_service.shutdown)
    reopened_app, scanner, reopened_service, _ = panorama_app(tmp_path / "target")
    with TestClient(reopened_app) as reopened:
        current = reopened.get(BASE).json()["active"]
        assert current["id"] == panorama["id"]
        assert reopened.get(current["image_url"]).content == original_image
        assert reopened.get(f"{JOBS}/{job['id']}").status_code == 200
        restored = reopened_service.jobs[job["id"]]
        assert restored["_identity"] == original_identity
        validated = reopened_service._validated_captures(restored)
        assert validated and all(Path(item["path"]).is_relative_to(reopened_service.root) for item in validated)
        for capture in restored["_captures"]:
            path = reopened_service._private_path(reopened_service._job_directory(restored), capture["path"])
            assert path.is_file()
        assert not reopened_service.tasks
        reopened.portal.call(reopened_service.shutdown)


def test_failed_dependency_is_not_available_to_package_import(pair, monkeypatch):
    from toposync.extensions.manager import ExtensionManager
    import toposync.extensions.manager as manager_module
    from toposync.extensions.manifest import ExtensionManifest
    from toposync.runtime.event_bus import EventBus
    from toposync.runtime.services import ServiceRegistry

    class BrokenImages:
        def manifest(self):
            return ExtensionManifest(id="com.toposync.images", name="Images", version="1")

        async def setup(self, app, **_):
            app.state.composition_package_cameras = object()
            raise RuntimeError("setup failed")

    class ImagesEntry:
        name = "images"
        value = "fixture:BrokenImages"

        def load(self):
            return BrokenImages

    (_, _, origin), (app, store, target) = pair
    monkeypatch.setattr(manager_module, "_iter_entry_points", lambda group: [ImagesEntry()])
    manager = ExtensionManager(group="test")
    asyncio.run(manager.load(app=app, bus=EventBus(), services=ServiceRegistry()))
    app.state.extensions = manager
    package = origin.get("/api/compositions/laboratory/package").content
    plan = preview(target, package).json()
    assert "extension_required:com.toposync.images" in plan["conflicts"]
    assert apply(target, package, plan).status_code == 409
    assert not (store.paths.files_dir / "plans/floor.png").exists()
    assert all(item.id != "laboratory" for item in asyncio.run(store.load()).compositions)


def test_only_the_registered_element_provider_can_select_files(pair):
    from toposync.runtime.composition_files import ElementFiles, package_file, register_package_element

    (source_app, origin, source), (target_app, destination, target) = pair
    element = CompositionElement(id="floor", type="third.party.asset.visual",
                                 props={"asset": "plan.png", "other": {"dir": "plans", "file": "floor.png"}})
    scene = Composition(id="example", name="Example", elements=[element])
    asyncio.run(origin.set_active_composition(scene))
    path = origin.paths.files_dir / "plans" / "plan.png"
    path.write_bytes(b"selected")
    url = "/api/compositions/example/package"
    assert source.get(url).json()["detail"] == "element_provider_required:floor"

    async def declare(props, read):
        return ElementFiles(required=frozenset({package_file("plans", props["asset"])}))

    def register(app):
        register_package_element(app.state.services, owner="third.party", element_type=element.type, resolve=declare)

    register(source_app)
    with pytest.raises(ValueError, match="already registered"):
        register(source_app)
    package = source.get(url).content
    manifest, files = read_package(package)
    assert manifest["extensions"] == ["third.party"]
    assert files == {"files/plans/plan.png": b"selected"}
    plan = preview(target, package).json()
    assert "element_provider_required:floor" in plan["conflicts"]
    assert apply(target, package, plan).status_code == 409
    register(target_app)
    repaired = preview(target, package).json()
    assert repaired["conflicts"] == []
    assert apply(target, package, repaired).status_code == 200
    assert (destination.paths.files_dir / "plans" / "plan.png").read_bytes() == b"selected"
    assert not (destination.paths.files_dir / "plans" / "floor.png").exists()


def test_only_one_setup_may_publish_an_element_type():
    from toposync.extensions.setup import extension_setup
    from toposync.runtime.composition_files import register_package_element
    from toposync.runtime.services import ServiceRegistry

    async def scenario():
        app, services = FastAPI(), ServiceRegistry()
        owners = ["first", "second"]
        failures = []
        barrier = asyncio.Barrier(2)

        async def register(owner):
            try:
                async with extension_setup(app, owner):
                    register_package_element(services, owner=owner, element_type="one.type")
                    services.register(f"marker.{owner}", lambda: None)
                    await barrier.wait()
            except ValueError:
                failures.append(owner)

        await asyncio.gather(*(register(owner) for owner in owners))
        assert len(failures) == 1
        winner = next(name for name in owners if name not in failures)
        assert services.list_ids("marker.") == [f"marker.{winner}"]
        files = await services.call("composition.package.files.one.type", props={}, read=None)
        assert files.extensions == {winner}
        with pytest.raises(ValueError, match="owner"):
            async with extension_setup(app, "other"):
                register_package_element(services, owner=winner, element_type="different.type")

    asyncio.run(scenario())


def test_legacy_core_measurement_does_not_require_an_invented_extension(pair):
    (_, origin, source), (app, _, target) = pair
    scene = Composition(id="lines", name="Lines", elements=[
        CompositionElement(id="line", type="com.toposync.core.measurement.line"),
    ])
    asyncio.run(origin.set_active_composition(scene))
    package = source.get("/api/compositions/lines/package").content
    manifest, _ = read_package(package)
    assert not manifest["extensions"]
    old = rewrite(package, lambda manifest, files: manifest.update(extensions=["com.toposync.core.measurement"]))
    app.state.extensions = {}
    plan = preview(target, old).json()
    assert plan["conflicts"] == []
    assert apply(target, old, plan).status_code == 200


def test_a_package_cannot_declare_the_same_file_present_and_missing(pair):
    (_, _, source), (_, _, target) = pair
    package = source.get("/api/compositions/laboratory/package").content
    inconsistent = rewrite(
        package,
        lambda manifest, files: manifest.update(missing_files=["files/plans/floor.png"]),
    )
    rejected = preview(target, inconsistent)
    assert rejected.status_code == 400
    assert rejected.json() == {"detail": "package_file_inventory_mismatch"}


def test_selected_pipeline_file_is_retained_but_unrelated_element_props_are_not(pair):
    (_, origin, source), (_, destination, target) = pair
    config = asyncio.run(origin.load())
    (origin.paths.files_dir / "plans/selected.bin").write_bytes(b"selection")
    (origin.paths.files_dir / "plans/unrelated.bin").write_bytes(b"unrelated")
    config.pipelines.append(Pipeline(
        name="selected", enabled=True, graph={
            "schema_version": 2, "nodes": [{"config": {"source": "/files/plans/selected.bin"}}],
        },
    ))
    scene = next(item for item in config.compositions if item.id == "laboratory")
    scene.elements[0].props["notes"] = "/files/plans/unrelated.bin"
    asyncio.run(origin._persist_locked(config))
    package = source.get("/api/compositions/laboratory/package?pipelines=selected").content
    _, files = read_package(package)
    assert sorted(files) == ["files/plans/floor.png", "files/plans/selected.bin"]
    plan = preview(target, package).json()
    assert not plan["conflicts"]
    assert apply(target, package, plan).status_code == 200
    assert not (destination.paths.files_dir / "plans/unrelated.bin").exists()
    assert not asyncio.run(destination.load()).pipelines[0].enabled


def test_read_failure_is_safe_and_does_not_poison_the_next_export(pair, monkeypatch):
    (_, origin, source), (_, _, _) = pair
    path = origin.paths.files_dir / "plans/floor.png"
    original = Path.read_bytes

    def unavailable(file):
        if file == path:
            raise OSError("private-error-marker")
        return original(file)

    with monkeypatch.context() as failure:
        failure.setattr(Path, "read_bytes", unavailable)
        rejected = source.get("/api/compositions/laboratory/package")
    assert rejected.status_code == 503
    assert rejected.json() == {"detail": "package_storage_unavailable"}
    response = source.get("/api/compositions/laboratory/package")
    assert response.status_code == 200
    assert read_package(response.content)[1]["files/plans/floor.png"] == b"synthetic-floor"


def test_initial_view_keeps_transparent_area_reference_after_transfer(pair):
    (_, origin, source), (_, destination, target) = pair
    drawing = composition()
    drawing.elements.append(CompositionElement(
        id="property", type="com.toposync.structural.area",
        props={"vertices": [{"x": 0, "z": 0}, {"x": 6, "z": 0}, {"x": 6, "z": 30}], "opacity": 0},
    ))
    drawing.meta = {"initial_view_area_id": "property"}
    asyncio.run(origin.set_active_composition(drawing))
    package = source.get("/api/compositions/laboratory/package").content
    apply(target, package, preview(target, package).json()).raise_for_status()
    restored = asyncio.run(ConfigStore(paths=destination.paths).load())
    assert next(item for item in restored.compositions if item.id == drawing.id) == drawing
