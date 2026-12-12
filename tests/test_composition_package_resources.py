"""HTTP transfers through the application with the official element providers."""

from __future__ import annotations

import io
import json
import struct
from hashlib import sha256
from importlib.metadata import EntryPoint
from urllib.parse import quote
from zipfile import ZipFile

import pytest
from PIL import Image

from test_auth_local import _create_client, _setup_owner
from test_composition_packages import apply, preview

EXPORT = "/api/compositions/laboratory/package"
PLUGINS = {
    "images": "ImagesExtension",
    "models": "ModelsExtension",
    "home_assistant": "HomeAssistantExtension",
    "structural": "StructuralExtension",
}
UNRELATED = "files/mesh/unrelated.png"


def _client(directory, monkeypatch, *, plugins=PLUGINS):
    entries = [
        EntryPoint(
            name=name,
            value=f"toposync_ext_{name}.plugin:{PLUGINS[name]}",
            group="toposync.extensions",
        )
        for name in plugins
    ]
    return _create_client(directory, monkeypatch, entry_points=entries)


@pytest.fixture
def owner(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch) as client:
        _setup_owner(client)
        yield client


def _pixel(color):
    stream = io.BytesIO()
    Image.new("RGB", (1, 1), color).save(stream, format="PNG")
    return stream.getvalue()


def _triangle(*, binary=False):
    # Three positions and three texture coordinates. Both formats use an external texture.
    vertices = struct.pack("<15f", 0, 0, 0, 0, 1, 1, 1, 0, 0, 0, 0, 0, 1, 1, 0)
    primitive = {"attributes": {"POSITION": 0, "TEXCOORD_0": 1}, "material": 0}
    document = {
        "asset": {"version": "2.0"},
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [{"mesh": 0}],
        "meshes": [{"primitives": [primitive]}],
        "buffers": [{"byteLength": len(vertices)}],
        "bufferViews": [
            {"buffer": 0, "byteLength": 36},
            {"buffer": 0, "byteOffset": 36, "byteLength": 24},
        ],
        "accessors": [
            {
                "bufferView": 0,
                "componentType": 5126,
                "count": 3,
                "type": "VEC3",
                "min": [0, 0, 0],
                "max": [1, 1, 1],
            },
            {"bufferView": 1, "componentType": 5126, "count": 3, "type": "VEC2"},
        ],
        "images": [{"uri": "paint%20blue.png"}],
        "textures": [{"source": 0}],
        "materials": [{"pbrMetallicRoughness": {"baseColorTexture": {"index": 0}}}],
    }
    files = {"paint blue.png": _pixel("navy" if binary else "blue"), "preview.png": _pixel("green")}
    if binary:
        encoded = json.dumps(document).encode()
        encoded += b" " * (-len(encoded) % 4)
        chunks = struct.pack("<I4s", len(encoded), b"JSON") + encoded
        chunks += struct.pack("<I4s", len(vertices), b"BIN\0") + vertices
        files["triangle.glb"] = struct.pack("<4sII", b"glTF", 2, 12 + len(chunks)) + chunks
    else:
        document["buffers"][0]["uri"] = "geometry.bin"
        files["geometry.bin"] = vertices
        files["triangle.gltf"] = json.dumps(document).encode()
    directory = "lamp" if binary else "mesh"
    props = {
        "dir": directory,
        "model": "triangle.glb" if binary else "triangle.gltf",
        "preview": "preview.png",
        "center": dict.fromkeys("xyz", 0.5),
        "size": dict.fromkeys("xyz", 1),
        "min_y": 0,
        "scale": 1,
    }
    return props, {f"files/{directory}/{name}": data for name, data in files.items()}


def _composition(props):
    element = {"id": "mesh", "type": "com.toposync.models.gltf", "props": props}
    return {"id": "laboratory", "name": "Laboratory", "elements": [element]}


def _lamp(props):
    return {
        "id": "lamp",
        "type": "com.toposync.home_assistant.item",
        "props": {
            "special_view": "model",
            "model3d": props,
            "server_id": "synthetic",
            "items": [{"kind": "entity", "id": "light.example"}],
            "primary_entity_id": "light.example",
        },
    }


def _upload(client, files):
    for path, data in files.items():
        _, directory, name = path.split("/")
        response = client.post(
            "/api/files/upload", data={"dir": directory}, files={"file": (name, data)}
        )
        assert response.raise_for_status().json()["url"] == f"/{path}"


def _inventory(files):
    return [
        {"path": path, "size": len(data), "sha256": sha256(data).hexdigest()}
        for path, data in sorted(files.items())
    ]


def _v1(composition, files, *, extension="com.toposync.models"):
    # Build an independent, internally consistent archive. Old writers could omit a
    # dependency from both the manifest and the ZIP without reporting missing files.
    manifest = {
        "format": "toposync-composition",
        "version": 1,
        "product_version": "0.12.0.dev0",
        "composition": composition,
        "extensions": [extension],
        "files": _inventory(files),
        "missing_files": [],
    }
    stream = io.BytesIO()
    with ZipFile(stream, "w") as archive:
        archive.writestr("manifest.json", json.dumps(manifest))
        for path, data in files.items():
            archive.writestr(path, data)
    return stream.getvalue()


def _assert_blocked(client, package, conflict):
    before = client.get("/api/compositions").raise_for_status().json()
    plan = preview(client, package).raise_for_status().json()
    assert conflict in plan["conflicts"]
    assert apply(client, package, plan).status_code == 409
    assert client.get("/api/compositions").raise_for_status().json() == before


def _assert_invalid_model(client, props, files):
    composition = _composition(props)
    conflict = "invalid_element_resources:mesh"
    _assert_blocked(client, _v1(composition, files), conflict)
    _upload(client, files)
    client.put("/api/composition", json=composition).raise_for_status()
    response = client.get(EXPORT)
    assert response.status_code == 400
    assert response.json()["detail"] == conflict


def test_transfer_models_image_and_ruler_then_reopen_and_repeat(tmp_path, monkeypatch):
    model, files = _triangle()
    model["resources"] = ["geometry.bin", "paint blue.png"]
    nested, lamp_files = _triangle(binary=True)
    files.update(lamp_files)
    files["files/plans/floor.png"] = _pixel("white")
    composition = _composition(model)
    segment = {"a": {"x": -1, "z": 0}, "b": {"x": 1, "z": 0}}
    composition["elements"].extend(
        [
            _lamp(nested),
            {
                "id": "floor",
                "type": "com.toposync.images.image",
                "props": {
                    "dir": "plans",
                    "file": "floor.png",
                    "width_m": 1,
                    "depth_m": 1,
                    "mode": "overlay",
                },
            },
            {"id": "wall", "type": "com.toposync.structural.wall", "props": segment},
            {
                "id": "ruler",
                "type": "com.toposync.core.measurement.line",
                "props": {**segment, "width": 0.02, "color": "#38bdf8"},
            },
        ]
    )
    with _client(tmp_path / "source", monkeypatch) as source:
        _setup_owner(source)
        _upload(source, {**files, UNRELATED: _pixel("red")})
        saved = source.put("/api/composition", json=composition).raise_for_status().json()
        package = source.get(EXPORT).raise_for_status().content

    with ZipFile(io.BytesIO(package)) as archive:
        assert sorted(archive.namelist()) == sorted(["manifest.json", *files])
        manifest = json.loads(archive.read("manifest.json"))
        assert manifest["composition"] == saved
        assert set(manifest["extensions"]) == {"com.toposync." + name for name in PLUGINS}
        assert manifest["missing_files"] == []
        assert sorted(manifest["files"], key=lambda item: item["path"]) == _inventory(files)
        assert all(archive.read(path) == data for path, data in files.items())

    with _client(tmp_path / "target", monkeypatch) as target:
        _setup_owner(target)
        plan = preview(target, package).raise_for_status().json()
        assert plan["package_sha256"] == sha256(package).hexdigest()
        assert plan["pending"] == plan["conflicts"] == []
        assert plan["composition_action"] == "create"
        assert sorted(plan["create_files"]) == sorted(files)
        assert apply(target, package, plan).raise_for_status().json()["applied"]
        target.post("/api/compositions/laboratory/activate").raise_for_status()

    with _client(tmp_path / "target", monkeypatch) as reopened:
        reopened.post(
            "/api/auth/login", json={"username": "owner", "password": "password123"}
        ).raise_for_status()
        assert reopened.get("/api/composition").raise_for_status().json() == saved
        for path, data in files.items():
            assert reopened.get("/" + quote(path)).raise_for_status().content == data
        assert reopened.get("/" + UNRELATED).status_code == 404
        plan = preview(reopened, package).raise_for_status().json()
        assert plan["composition_action"] == "reuse"
        assert plan["create_files"] == plan["conflicts"] == plan["pending"] == []
        assert sorted(plan["reuse_files"]) == sorted(files)
        assert apply(reopened, package, plan).raise_for_status().json()["applied"]
        index = reopened.get("/api/compositions").raise_for_status().json()
        assert [item["id"] for item in index["compositions"]].count("laboratory") == 1


@pytest.mark.parametrize("preview_present", [True, False])
def test_v1_without_resource_list_recovers_required_assets(owner, preview_present):
    props, files = _triangle()
    if not preview_present:
        del files["files/mesh/preview.png"]
    package = _v1(_composition(props), files)
    plan = preview(owner, package).raise_for_status().json()
    assert plan["conflicts"] == []
    if preview_present:
        assert plan["pending"] == []
    else:
        assert plan["pending"] in (
            ["optional_file_missing:mesh"],
            ["missing_source_file:files/mesh/preview.png"],
        )
    assert apply(owner, package, plan).raise_for_status().json()["applied"]
    for path, data in files.items():
        assert owner.get("/" + quote(path)).raise_for_status().content == data


@pytest.mark.parametrize("name", ["triangle.gltf", "geometry.bin", "paint blue.png"])
def test_v1_missing_dependency_cannot_use_an_existing_destination_file(owner, name):
    props, files = _triangle()
    path = f"files/mesh/{name}"
    missing = files.pop(path)
    _upload(owner, {path: missing})
    _assert_blocked(owner, _v1(_composition(props), files), "required_file_missing:mesh")
    assert owner.get("/" + quote(path)).raise_for_status().content == missing
    assert owner.get("/files/mesh/preview.png").status_code == 404


@pytest.mark.parametrize("name", ["triangle.gltf", "geometry.bin", "paint blue.png"])
def test_export_cannot_omit_required_model_files(owner, name):
    props, files = _triangle()
    del files[f"files/mesh/{name}"]
    _upload(owner, files)
    owner.put("/api/composition", json=_composition(props)).raise_for_status()
    assert owner.get(EXPORT).status_code == 400


def test_model_export_requires_file_visibility(owner):
    props, files = _triangle()
    _upload(owner, files)
    owner.put("/api/composition", json=_composition(props)).raise_for_status()
    assert owner.get(EXPORT).status_code == 200
    credentials = {"username": "admin", "password": "isolated-password"}
    owner.post(
        "/api/access/users", json={**credentials, "display_name": "Admin", "role": "admin"}
    ).raise_for_status()
    owner.cookies.clear()
    owner.post("/api/auth/login", json=credentials).raise_for_status()
    assert owner.get("/files/mesh/triangle.gltf").status_code == 404
    assert owner.get(EXPORT).status_code == 404


def test_import_rejects_file_unrelated_to_any_element(owner):
    props, files = _triangle()
    files[UNRELATED] = _pixel("red")
    _assert_blocked(owner, _v1(_composition(props), files), "undeclared_package_file")
    assert owner.get("/" + UNRELATED).status_code == 404


@pytest.mark.parametrize("uri", ["../other.png", "sub%2Fother.png", "bad%GG.png", r"sub\other.png"])
def test_malformed_texture_reference_blocks_import_and_export(owner, uri):
    props, files = _triangle()
    path = "files/mesh/triangle.gltf"
    model = json.loads(files[path])
    model["images"][0]["uri"] = uri
    files[path] = json.dumps(model).encode()
    _assert_invalid_model(owner, props, files)


@pytest.mark.parametrize(
    "resources",
    [
        ["geometry.bin"],
        ["geometry.bin", "paint%20blue.png"],
        ["geometry.bin", "paint blue.png", "unrelated.png"],
        ["geometry.bin", "geometry.bin"],
        "geometry.bin",
    ],
)
def test_declared_resources_must_match_decoded_model_dependencies(owner, resources):
    props, files = _triangle()
    props["resources"] = resources
    _assert_invalid_model(owner, props, files)


def test_truncated_buffer_with_correct_names_and_checksum_is_not_portable(owner):
    props, files = _triangle()
    props["resources"] = ["geometry.bin", "paint blue.png"]
    path = "files/mesh/geometry.bin"
    files[path] = files[path][:-1]
    _assert_invalid_model(owner, props, files)


def test_nested_home_assistant_model_requires_the_models_extension(tmp_path, monkeypatch):
    props, files = _triangle(binary=True)
    composition = {"id": "laboratory", "name": "Laboratory", "elements": [_lamp(props)]}
    with _client(tmp_path / "source", monkeypatch) as source:
        _setup_owner(source)
        _upload(source, files)
        source.put("/api/composition", json=composition).raise_for_status()
        package = source.get(EXPORT).raise_for_status().content
    with ZipFile(io.BytesIO(package)) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        assert set(manifest["extensions"]) == {"com.toposync.home_assistant", "com.toposync.models"}

    with _client(tmp_path / "target", monkeypatch, plugins=["home_assistant"]) as target:
        _setup_owner(target)
        conflict = "extension_required:com.toposync.models"
        _assert_blocked(target, package, conflict)
        # Legacy archives listed only the owner of the outer element.
        legacy = _v1(composition, files, extension="com.toposync.home_assistant")
        _assert_blocked(target, legacy, conflict)
        _upload(target, files)
        target.put("/api/composition", json=composition).raise_for_status()
        response = target.get(EXPORT)
        assert response.status_code == 400
        assert response.json()["detail"] == conflict


def test_mixed_model_and_image_package_waits_for_explicit_camera_mapping(tmp_path):
    import asyncio

    from test_composition_packages import make_app, populate, source_settings
    from toposync.runtime.config_store import CompositionElement, ConfigStore
    from toposync.runtime.event_bus import EventBus
    from toposync_ext_models.plugin import ModelsExtension

    source_app, origin, source = make_app(tmp_path / "source")
    target_app, destination, target = make_app(tmp_path / "target")
    for app in (source_app, target_app):
        asyncio.run(ModelsExtension().setup(app, bus=EventBus(), services=app.state.services))

    populate(origin, with_camera=True)
    composition = asyncio.run(origin.get_active_composition())
    files = {"files/plans/floor.png": _pixel("white")}
    for binary in (False, True):
        props, model_files = _triangle(binary=binary)
        element = CompositionElement(id=props["dir"], type="com.toposync.models.gltf", props=props)
        composition.elements.append(element)
        files.update(model_files)
    asyncio.run(origin.set_active_composition(composition))
    for name, data in files.items():
        path = origin.paths.data_dir / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(data)

    settings = source_settings()
    camera = settings["devices"][0]
    camera["id"] = "camera-b"
    camera["control"]["password"] = "local-only"
    stream = camera["sources"][0]
    stream["id"] = "alternate"
    stream["origin"]["rtsp_url"] = "rtsp://destination:local-only@different.invalid/relay"
    stream["metadata"]["untouched"] = "destination"
    asyncio.run(destination.patch_extension_settings("com.toposync.cameras", settings))
    before = asyncio.run(destination.load()).model_copy(deep=True)

    with source, target:
        package = source.get(EXPORT).raise_for_status().content
        with ZipFile(io.BytesIO(package)) as archive:
            assert sorted(archive.namelist()) == sorted(["manifest.json", *files])
            assert b"never-export" not in archive.read("manifest.json")
            assert all(archive.read(path) == data for path, data in files.items())

        unmapped = preview(target, package).raise_for_status().json()
        assert "explicit_source_mapping_required:camera-a/main" in unmapped["conflicts"]
        assert apply(target, package, unmapped).status_code == 409
        assert asyncio.run(destination.load()) == before
        assert not any((destination.paths.data_dir / name).exists() for name in files)

        mapping = {"camera-a/main": "camera-b/alternate"}
        plan = preview(target, package, mapping).raise_for_status().json()
        assert plan["conflicts"] == []
        assert "calibration_identity_review:camera-a/main" in plan["pending"]
        assert sorted(plan["create_files"]) == sorted(files)
        assert apply(target, package, plan, mapping).raise_for_status().json()["applied"]
        repeated = preview(target, package, mapping).raise_for_status().json()
        assert repeated["composition_action"] == "reuse"
        assert repeated["conflicts"] == repeated["create_files"] == []
        assert sorted(repeated["reuse_files"]) == sorted(files)

    restored = asyncio.run(ConfigStore(paths=destination.paths).load())
    assert restored.settings == before.settings
    expected = composition.model_copy(deep=True)
    camera_element = next(item for item in expected.elements if item.id == "camera-element")
    camera_element.props.update(camera_id="camera-b", source_id="alternate")
    assert [item for item in restored.compositions if item.id == expected.id] == [expected]
    for path, data in files.items():
        assert (destination.paths.data_dir / path).read_bytes() == data
