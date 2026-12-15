from __future__ import annotations

import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.metadata import EntryPoint
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

import toposync.extensions.manager as extension_manager
from toposync.app import create_app
from toposync_ext_streaming.api import routes
from toposync_ext_streaming.streaming.engine_manager import MediaMtxPorts

from test_auth_local import _setup_owner
from test_streaming_webrtc import _EngineManagerStub


@pytest.fixture(params=["direct", "ingress_http", "ingress_https", "proxy_http", "proxy_https"])
def signed_hls_app(request, tmp_path, monkeypatch):
    context = request.param
    ingress = context.startswith(("ingress", "proxy"))
    proxy = context.startswith("proxy")
    prefix = "/api/hassio_ingress/laboratory" if ingress else ""
    monkeypatch.setenv("TOPOSYNC_ROLE", "core")
    monkeypatch.setenv("TOPOSYNC_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("TOPOSYNC_NO_FRONTEND", "1")
    monkeypatch.setenv(
        "TOPOSYNC_AUTH_MODE",
        "home_assistant_hybrid" if proxy else ("home_assistant_ingress" if ingress else "enforced"),
    )
    monkeypatch.setenv("TOPOSYNC_AUTH_INGRESS_TRUSTED_IPS", "testclient")
    monkeypatch.setenv("TOPOSYNC_AUTH_INGRESS_PROXY_TOKEN", "isolated-proxy-token-" + "a" * 32 if proxy else "")
    monkeypatch.setattr(extension_manager, "_iter_entry_points", lambda _group: [
        EntryPoint(
            name="streaming",
            value="toposync_ext_streaming.plugin:StreamingExtension",
            group="toposync.extensions",
        )
    ])
    resources = {
        "/laboratory/index.m3u8": (
            b'#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=100000\nvideo/media.m3u8\n'
        ),
        "/laboratory/video/media.m3u8": (
            b'#EXTM3U\n#EXT-X-MAP:URI="init.mp4"\n'
            b'#EXT-X-KEY:METHOD=AES-128,URI="../keys/key.bin"\n'
            b'#EXTINF:1,\nsegment.m4s\n#EXT-X-ENDLIST\n'
        ),
        "/laboratory/video/init.mp4": b"initialization fixture",
        "/laboratory/video/segment.m4s": b"segment fixture",
        "/laboratory/keys/key.bin": b"0123456789abcdef",
    }
    upstream_requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            upstream_requests.append(self.path)
            body = resources.get(self.path)
            self.send_response(200 if body is not None else 404)
            self.send_header(
                "Content-Type",
                "application/vnd.apple.mpegurl" if self.path.endswith(".m3u8")
                else "application/octet-stream",
            )
            self.end_headers()
            self.wfile.write(body or b"missing")

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        scheme = "http" if context.endswith("_http") else "https"
        with TestClient(create_app(), base_url=f"{scheme}://toposync.test") as client:
            if ingress:
                client.headers.update({
                    "x-remote-user-id": "laboratory-owner",
                    "x-remote-user-name": "owner",
                    "x-ingress-path": prefix,
                    "x-forwarded-proto": scheme,
                })
                if proxy:
                    client.headers["x-toposync-ingress-token"] = "isolated-proxy-token-" + "a" * 32
            else:
                _setup_owner(client)
            assert any(
                route.extension_id == "com.toposync.streaming"
                for route in client.app.state.extensions.auth_routes()
            )
            client.app.state.streaming_engine_manager = _EngineManagerStub(
                data_dir=tmp_path / "data",
                ports=MediaMtxPorts(
                    rtsp=18758, hls=server.server_port, webrtc=18760,
                    api=18761, rtp=50000, rtcp=50001,
                ),
            )
            # The fixture itself serves the playlist. Never start a real engine.
            engine = client.app.state.streaming_engine_manager

            async def ensure_running(*_args, **_kwargs):
                return await engine.get_status()

            monkeypatch.setattr(engine, "ensure_running", ensure_running)
            response = client.post("/api/streams/transmissions", json={
                "name": "Laboratory", "path": "laboratory",
                "outputs": [{"id": "hls", "protocol": "hls", "enabled": True}],
            })
            assert response.status_code == 200, response.text
            transmission = response.json()
            endpoint = f"/api/streams/transmissions/{transmission['id']}/urls"
            response = client.get(endpoint)
            assert response.status_code == 200, response.text
            output = response.json()["outputs"][0]
            yield client, output, prefix, endpoint, transmission, resources, upstream_requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _backend_url(url, prefix):
    assert url.startswith(prefix + "/api/streams/media/hls/laboratory/")
    assert not prefix or url.count(prefix) == 1
    return url[len(prefix):]


def test_signed_hls_application_fetches_playlist_tree_without_session(signed_hls_app):
    client, output, prefix, endpoint, _, resources, requested = signed_hls_app
    original_token = parse_qs(urlsplit(output["url"]).query)["media_token"][0]
    assert client.get(_backend_url(output["url"], prefix)).status_code == 200

    client.cookies.clear()
    for name in ("x-remote-user-id", "x-remote-user-name"):
        client.headers.pop(name, None)
    assert client.get(endpoint).status_code == 401
    assert client.get("/api/streams/transmissions").status_code == 401
    queue = [output["url"]]
    fetched = set()
    while queue:
        url = queue.pop()
        assert parse_qs(urlsplit(url).query)["media_token"] == [original_token]
        response = client.get(_backend_url(url, prefix))
        assert response.status_code == 200, response.text
        source_path = urlsplit(url).path.split("/media/hls", 1)[1]
        fetched.add(source_path)
        if source_path.endswith(".m3u8"):
            queue.extend(re.findall(r'URI="([^"]+)"', response.text))
            queue.extend(
                line for line in response.text.splitlines()
                if line and not line.startswith("#")
            )
        else:
            assert response.content == resources[source_path]
    assert fetched == set(resources)
    assert set(requested) == set(resources)


@pytest.mark.parametrize("failure", [
    "missing", "malformed", "signature", "expired", "path",
    "transmission", "output", "transport", "scope", "server", "disabled_output", "disabled_transmission",
])
def test_signed_hls_application_rejects_invalid_scope_even_with_session(signed_hls_app, failure):
    client, output, prefix, _, transmission, _, upstream_requests = signed_hls_app
    token = parse_qs(urlsplit(output["url"]).query)["media_token"][0]
    store = client.app.state.config_store
    payload = routes._verify_media_token(config_store=store, token=token)
    if failure == "missing":
        token = ""
    elif failure == "malformed":
        token = "not-a-token"
    elif failure == "signature":
        encoded, signature = token.split(".")
        token = encoded + "." + ("A" if signature[0] != "A" else "B") + signature[1:]
    elif failure == "server":
        client.app.state.streaming_server_id = "another-server"
    elif failure in {"disabled_output", "disabled_transmission"}:
        if failure == "disabled_output":
            transmission["outputs"][0]["enabled"] = False
        else:
            transmission["enabled"] = False
        response = client.put(
            f"/api/streams/transmissions/{transmission['id']}", json=transmission,
        )
        assert response.status_code == 200, response.text
    else:
        field, value = {
            "expired": ("exp", time.time() - 1),
            "path": ("engine_path", "another-path"),
            "transmission": ("transmission_id", "another-transmission"),
            "output": ("output_id", "another-output"),
            "transport": ("transport", "jsmpeg"),
            "scope": ("scope", "unrelated-scope"),
        }[failure]
        payload[field] = value
        token = routes._sign_media_payload(
            secret=routes._media_token_secret(store), payload=payload,
        )
    response = client.get(
        "/api/streams/media/hls/laboratory/index.m3u8", params={"media_token": token},
    )
    assert response.status_code == 401, response.text
    assert response.json()["detail"] == (
        "media_token_expired" if failure == "expired" else "media_token_invalid"
    )
    assert upstream_requests == []


def test_hls_url_renewal_requires_authorization_and_preserves_old_expiry(signed_hls_app):
    client, output, prefix, endpoint, _, _, _ = signed_hls_app
    old_token = parse_qs(urlsplit(output["url"]).query)["media_token"][0]
    store = client.app.state.config_store
    old_payload = routes._verify_media_token(config_store=store, token=old_token)
    response = client.get(endpoint)
    assert response.status_code == 200
    renewed = response.json()["outputs"][0]
    assert renewed["url_expires_at_unix"] > old_payload["exp"]
    assert routes._verify_media_token(config_store=store, token=old_token) == old_payload
    client.cookies.clear()
    for name in ("x-remote-user-id", "x-remote-user-name"):
        client.headers.pop(name, None)
    assert client.get(endpoint).status_code == 401
    assert client.get(_backend_url(output["url"], prefix)).status_code == 200


def test_hls_url_issuance_rejects_authenticated_principal_without_permission(signed_hls_app, monkeypatch):
    client, output, prefix, endpoint, _, _, _ = signed_hls_app
    if prefix:
        monkeypatch.setattr(client.app.state.auth, "_ingress_role", "guest")
    else:
        response = client.post("/api/access/users", json={
            "username": "viewer", "display_name": "Viewer", "role": "guest",
            "password": "isolated-viewer-password",
        })
        assert response.status_code == 200, response.text
        response = client.post("/api/auth/login", json={
            "username": "viewer", "password": "isolated-viewer-password",
            "device_label": "laboratory",
        })
        assert response.status_code == 200, response.text
    assert client.get("/api/auth/status").json()["authenticated"] is True
    assert client.get(endpoint).status_code == 403
    assert client.get(_backend_url(output["url"], prefix)).status_code == 200


def test_signed_hls_ignores_untrusted_forwarded_origin(signed_hls_app):
    client, _, prefix, endpoint, _, _, _ = signed_hls_app
    headers = {
        "x-forwarded-host": "forged.invalid:1234",
        "x-forwarded-proto": "http",
        "x-forwarded-prefix": "/forged",
        "x-ingress-path": "/forged",
    }
    if not prefix:
        response = client.get(endpoint, headers=headers)
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["public_base_path"] == "/"
        assert "forged" not in result["media_url_origin"]
        assert result["media_url_origin"].startswith("https://toposync.test")
    else:
        from starlette.requests import Request

        scope = {
            "type": "http", "method": "GET", "scheme": "https",
            "server": ("toposync.test", 443), "client": ("untrusted", 1234),
            "path": "/", "query_string": b"", "root_path": "/mounted",
            "headers": [(name.encode(), value.encode()) for name, value in headers.items()],
            "app": client.app,
        }
        untrusted = Request(scope)
        assert routes._request_public_base_path(untrusted) == "/mounted"
        assert routes._request_public_scheme(untrusted) == "https"
        assert routes._request_public_netloc(untrusted) == "toposync.test"


@pytest.mark.parametrize("signed_hls_app", ["direct"], indirect=True)
def test_agent_playlist_and_derived_segments_expire_with_kit(signed_hls_app):
    from test_agent_access import _issue, _bearer

    client, _, _, endpoint, _, _, requested = signed_hls_app
    kit = _issue(client, mode="operate", images=True)
    limited = _issue(client, mode="operate")
    assert client.get(endpoint, headers=_bearer(limited)).status_code == 403
    response = client.get(endpoint, headers=_bearer(kit))
    assert response.status_code == 200, response.text
    url = response.json()["outputs"][0]["url"]
    assert kit["token"] not in url
    assert client.get(url, headers=_bearer(limited)).status_code == 403
    playlist = client.get(url)
    assert playlist.status_code == 200
    child = urlsplit(url)._replace(path=urlsplit(url).path.replace("index.m3u8", "video/media.m3u8")).geturl()
    assert client.get(child).status_code == 200
    assert client.delete("/api/access/agents/" + kit["id"]).status_code == 200
    before = len(requested)
    assert client.get(url).status_code == 401
    assert client.get(child).status_code == 401
    assert len(requested) == before


@pytest.mark.parametrize("signed_hls_app", ["direct"], indirect=True)
def test_open_agent_media_socket_is_cancelled_on_revocation(signed_hls_app):
    import asyncio
    from types import SimpleNamespace
    from test_agent_access import _issue, _bearer

    client, _, _, endpoint, _, _, _ = signed_hls_app
    kit = _issue(client, mode="read", images=True)
    url = client.get(endpoint, headers=_bearer(kit)).json()["outputs"][0]["url"]
    store = client.app.state.config_store
    token = parse_qs(urlsplit(url).query)["media_token"][0]
    payload = routes._verify_media_token(config_store=store, token=token)
    assert payload["agent_id"] == kit["id"]
    payload["transport"] = "mse"
    signed = routes._sign_media_payload(secret=routes._media_token_secret(store), payload=payload)

    async def scenario():
        closed = []
        cancelled = asyncio.Event()
        started = asyncio.Event()

        async def close(*, code):
            closed.append(code)

        async def upstream(_websocket, _engine_path, validated):
            assert validated == payload
            try:
                started.set()
                await asyncio.Future()
            finally:
                cancelled.set()

        socket = SimpleNamespace(app=client.app, query_params={"media_token": signed}, close=close)
        monitor = asyncio.create_task(routes._watch_media(socket, "laboratory", upstream))
        await asyncio.wait_for(started.wait(), 1)
        assert client.app.state.auth.store.revoke_agent_token(kit["id"])
        await asyncio.wait_for(monitor, 1)
        assert cancelled.is_set() and closed == [1008]

    asyncio.run(scenario())
