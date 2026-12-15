"""Exercise a downloaded kit over loopback from a separate, standard-library-only client."""

from importlib.metadata import EntryPoint
import inspect
from io import BytesIO
import json
import subprocess
import sys
import time
from uuid import uuid4

from fastapi import Response
import httpx
from PIL import Image
import pytest

from test_agent_access import AGENTS, _bearer
from test_auth_local import _create_client, _setup_owner
from test_camera_snapshot_hub import _FakeCameraHub, _PublishingFakeGrabber, _UnverifiedFakeGrabber
from test_processing_server_interconnect import _LiveProcessingServer
import toposync_ext_cameras.plugin as cameras_plugin


def _camera_executor():
    """Runs in isolation. No known API paths, camera IDs, owner session or application imports."""
    from http.client import HTTPConnection
    import json
    import sys
    from urllib.parse import quote, urlencode, urlsplit

    kit = json.load(sys.stdin.buffer)
    assert kit["format"] == "toposync-agent/v1"
    base = kit["base_url"]
    origin = urlsplit(base)
    assert origin.scheme == "http" and origin.hostname == "127.0.0.1"
    auth = kit["authentication"]
    headers = {auth["header"]: auth["scheme"] + " " + kit["token"]}
    connection = HTTPConnection(origin.hostname, origin.port, timeout=5)

    def get(url, **query):
        assert url.startswith(base + "/")
        path = urlsplit(url).path
        if query:
            path += "?" + urlencode(query)
        connection.request("GET", path, headers=headers)
        response = connection.getresponse()
        assert response.getheader("Set-Cookie") is None
        assert response.getheader("Location") is None
        return response, response.read()

    offset = 0
    operations = {}
    while offset is not None:
        response, data = get(kit["catalog_url"], q="camera", method="GET", offset=offset, limit=1)
        if response.status == 401:
            return {"catalog": 401}
        assert response.status == 200
        page = json.loads(data)
        for item in page["items"]:
            assert item["id"] not in operations
            operations[item["id"]] = item
        offset = page["next_offset"]
        assert offset is None or offset == len(operations)
    assert len(operations) == page["total"]

    summary = snapshot = None
    for item in operations.values():
        response, data = get(base + item["detail_path"])
        assert response.status == 200
        schema = json.loads(data)["schema"]
        operation = schema["paths"][item["path"]][item["method"].lower()]
        content = operation["responses"]["200"]["content"]
        if "image/jpeg" in content:
            assert {p["name"] for p in operation["parameters"]} >= {
                "camera_id",
                "source_id",
                "fresh",
                "freshness",
            }
            snapshot = item["path"]
        elif "application/json" in content:
            model = content["application/json"]["schema"]
            if "$ref" in model:
                model = schema["components"]["schemas"][model["$ref"].split("/")[-1]]
            if "cameras" in model.get("properties", {}):
                summary = item["path"]
    assert summary is not None
    response, data = get(base + summary)
    assert response.status == 200
    cameras = json.loads(data)["cameras"]
    camera = next(item for item in cameras if item["enabled"] and item["video_source_ids"])
    assert set(camera) == {"id", "name", "enabled", "video_source_ids"}
    result = {"catalog": 200, "operations": len(operations), "cameras": len(cameras)}
    if snapshot is not None:
        path = snapshot.format(camera_id=quote(camera["id"], safe=""))
        response, data = get(
            base + path, source_id=camera["video_source_ids"][0], fresh="true", freshness="physical"
        )
        result["snapshot"] = response.status
        result["freshness"] = response.getheader("X-Toposync-Snapshot-Freshness")
        if response.status == 200:
            assert response.getheader("Content-Type") == "image/jpeg"
            assert data.startswith(bytes.fromhex("ffd8")) and data.endswith(bytes.fromhex("ffd9"))
        else:
            assert response.status == 503 and "detail" in json.loads(data)
    return result


def _run_executor(directory, download):
    # Only the attachment crosses stdin. Never put the token in a file, argument or environment.
    script = (
        inspect.getsource(_camera_executor) + "\nimport json\nprint(json.dumps(_camera_executor()))"
    )
    run = subprocess.run(
        [sys.executable, "-I", "-S", "-c", script],
        cwd=directory,
        env={},
        input=download,
        capture_output=True,
        timeout=15,
    )
    assert run.returncode == 0, run.stderr.decode()
    return json.loads(run.stdout)


@pytest.fixture
def camera_server(tmp_path, monkeypatch):
    hub = _FakeCameraHub()
    monkeypatch.setattr(cameras_plugin, "get_global_camera_hub", lambda: hub)
    monkeypatch.setenv("TOPOSYNC_CAMERA_SNAPSHOT_TTL_S", "30")
    monkeypatch.setenv("TOPOSYNC_CAMERA_SNAPSHOT_WARM_WAIT_MS", "250")

    async def no_external_capture(*args, **kwargs):
        pytest.fail("Synthetic camera must stay on the test hub")

    monkeypatch.setattr(cameras_plugin, "_ffmpeg_snapshot", no_external_capture)
    cameras = EntryPoint(
        name="cameras",
        value="toposync_ext_cameras.plugin:CamerasExtension",
        group="toposync.extensions",
    )
    app = _create_client(tmp_path, monkeypatch, entry_points=[cameras]).app
    app.root_path = "/house/toposync"

    @app.middleware("http")
    async def require_proxy_prefix(request, call_next):
        if not request.scope["path"].startswith(app.root_path + "/"):
            return Response(status_code=404)
        if "authorization" in request.headers and "cookie" in request.headers:
            return Response(status_code=400)
        return await call_next(request)

    server = _LiveProcessingServer(app)
    server.start()
    try:
        base = server.base_url + app.root_path
        with httpx.Client(base_url=base, trust_env=False) as owner:
            _setup_owner(owner)
            # A non-default source forces the executor to encode both identifiers correctly.
            source = {
                "id": "video #1",
                "kind": "video",
                "is_default": False,
                "origin": {"type": "rtsp", "rtsp_url": "rtsp://camera.invalid/main"},
                "ingest": {"mode": "direct"},
            }
            camera = {"id": "front door", "name": "Front", "sources": [source]}
            response = owner.patch(
                "/api/settings/extensions/com.toposync.cameras",
                json={"schema_version": 4, "devices": [camera]},
            )
            assert response.status_code == 200
            yield owner, hub, base
    finally:
        server.stop()


@pytest.mark.integration
@pytest.mark.parametrize("sensitive", [False, True])
@pytest.mark.parametrize("images,verified", [(False, False), (True, False), (True, True)])
def test_agent_discovers_camera_from_download_over_http(
    camera_server, tmp_path, images, verified, sensitive
):
    owner, hub, base = camera_server
    hub.grabber = (
        _PublishingFakeGrabber(initial_frame_ts=time.time() - 1)
        if verified
        else _UnverifiedFakeGrabber()
    )
    reference = uuid4()
    response = owner.post(
        AGENTS,
        json={
            "request_id": str(reference),
            "label": "Camera journey",
            "base_url": base,
            "ttl_days": 1,
            "images": images,
            "sensitive": sensitive,
        },
    )
    assert response.status_code == 200
    assert response.headers["x-toposync-kit-id"] == response.json()["id"] == reference.hex
    assert response.headers["content-disposition"] == (
        f'attachment; filename="toposync-agent-{reference.hex}.json"'
    )
    directory = tmp_path / "executor"
    directory.mkdir()
    actual = _run_executor(directory, response.content)
    expected = {"catalog": 200, "operations": 2 if images else 1, "cameras": 1}
    if images:
        expected.update(
            snapshot=200 if verified else 503,
            freshness="verified" if verified else "unverifiable",
        )
    assert actual == expected
    assert bool(hub.acquire_calls) == images

    # Probe known paths independently. The executor only calls discovered operations.
    kit = response.json()
    with httpx.Client(base_url=base, headers=_bearer(kit), trust_env=False) as client:
        assert client.get("/api/settings").status_code == (200 if sensitive else 403)
        assert client.get(AGENTS).status_code == 403
        photo = "/api/cameras/cameras/front%20door/snapshot?source_id=video%20%231"
        cached = client.get(photo)
        assert cached.status_code == (200 if images else 403)
        if images:
            assert "x-toposync-snapshot-freshness" not in cached.headers
            with Image.open(BytesIO(cached.content)) as decoded:
                assert decoded.format == "JPEG" and decoded.size == (12, 8)
                if verified:
                    assert decoded.getpixel((0, 0))[1] > 200
        assert owner.delete(f"{AGENTS}/{kit['id']}").status_code == 200
        assert _run_executor(directory, response.content) == {"catalog": 401}
        for path in ("/api/cameras/summary", photo, AGENTS):
            assert client.get(path).status_code == 401


@pytest.mark.integration
def test_v2_source_freshness_and_live_revocation(camera_server):
    owner, hub, base = camera_server
    kit = owner.post(AGENTS, json={
        "label": "Observer", "base_url": base, "mode": "operate", "images": True,
    }).json()
    hub.grabber = _PublishingFakeGrabber(initial_frame_ts=time.time() - 1)
    with httpx.Client(base_url=base, headers=_bearer(kit), trust_env=False, timeout=4) as agent:
        operations = agent.get("/api/catalog", params={"q": "snapshot"}).json()["items"]
        snapshot = next(item for item in operations if item["path"].endswith("/{camera_id}/snapshot"))
        photo = agent.get(snapshot["path"].format(camera_id="front%20door"), params={
            "source_id": "video #1", "fresh": "true", "freshness": "physical",
        })
        assert photo.status_code == 200
        assert photo.headers["X-Toposync-Snapshot-Freshness"] == "verified"
        assert Image.open(BytesIO(photo.content)).size == (12, 8)
        with agent.stream("GET", "/api/notifications/stream") as stream:
            assert stream.status_code == 200
            iterator = stream.iter_lines()
            assert next(iterator).startswith("retry:")
            start = time.monotonic()
            assert owner.delete(f"{AGENTS}/{kit['id']}").status_code == 200
            assert all('"notification"' not in line for line in iterator)
            assert time.monotonic() - start < 2


def test_camera_recipe_with_saved_source_and_no_raw_settings(tmp_path, monkeypatch):
    from test_agent_access import _issue
    from test_camera_pipeline_presets import _create_client as recipe_client, _configure_camera

    client = recipe_client(tmp_path, monkeypatch)
    monkeypatch.setenv("TOPOSYNC_AUTH_MODE", "enforced")
    with client:
        _setup_owner(client)
        client.portal.call(client.app.state.pipelines_orchestrator.stop)
        _configure_camera(client)
        headers = _bearer(_issue(client, mode="operate", images=True))
        cameras = client.get("/api/cameras/summary", headers=headers)
        assert cameras.status_code == 200 and "example.local" not in cameras.text
        source = cameras.json()["cameras"][0]["sources"][0]
        assert source["role"] == "main"
        path = "/api/cameras/cameras/cam1/pipelines"
        recipe = {"preset": "people_simple", "source_id": source["id"]}
        preview = client.post(path + "/presets/preview", json=recipe, headers=headers)
        assert preview.status_code == 200, preview.text
        assert "example.local" not in preview.text
        created = client.post(path + "/presets", json=recipe, headers=headers)
        assert created.status_code == 200, created.text
        name = created.json()["pipeline_name"]
        summary = client.get(path, headers=headers).json()["pipelines"][0]
        assert summary["name"] == name and not summary["enabled"]
        assert summary["source_ids"] == [source["id"]]
        assert client.get("/api/settings", headers=headers).status_code == 403
