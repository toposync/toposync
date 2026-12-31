from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.datastructures import Headers

from toposync.app import create_app
from toposync.extensions import manager
from toposync.runtime import static_assets


SCRIPT = b"console.log('toposync');\n" * 1024
GZIP = {"Accept-Encoding": "gzip", "X-Ingress-Path": "/api/hassio_ingress/test123"}


@pytest.fixture
def browser(tmp_path, monkeypatch):
    frontend = tmp_path / "dist"
    frontend.mkdir()
    (frontend / "index.html").write_text('<html><head><script src="main.js"></script></head></html>')
    (frontend / "main.js").write_bytes(SCRIPT)
    (frontend / "style.css").write_bytes(b".card { display: block }\n" * 128)
    (frontend / "small.js").write_bytes(b"var x=0;")
    (frontend / "image.png").write_bytes(SCRIPT)
    monkeypatch.setenv("TOPOSYNC_AUTH_MODE", "bypass")
    monkeypatch.setenv("TOPOSYNC_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("TOPOSYNC_FRONTEND_DIR", str(frontend))
    monkeypatch.delenv("TOPOSYNC_NO_FRONTEND", raising=False)
    monkeypatch.setattr(manager, "_iter_entry_points", lambda group: [])
    with TestClient(create_app()) as client:
        yield client


def test_gzip_get_head_revalidation_and_ranges(browser):
    compressed = browser.get("/main.js", headers=GZIP)
    assert compressed.status_code == 200 and compressed.content == SCRIPT
    assert int(compressed.headers["content-length"]) < len(SCRIPT)
    assert compressed.headers["content-encoding"] == "gzip"
    assert compressed.headers["cache-control"] == "no-cache"
    assert "accept-encoding" in compressed.headers["vary"].lower()
    head = browser.head("/main.js", headers=GZIP)
    assert head.status_code == 200 and not head.content
    for name in ("etag", "content-encoding", "content-type", "content-length", "last-modified"):
        assert head.headers[name] == compressed.headers[name]
    conditional = {"If-None-Match": compressed.headers["etag"]}
    cached = browser.get("/main.js", headers={**GZIP, **conditional})
    assert cached.status_code == 304 and not cached.content
    assert cached.headers["etag"] == compressed.headers["etag"]
    assert "accept-encoding" in cached.headers["vary"].lower()
    plain = browser.get("/main.js", headers={"Accept-Encoding": "identity", **conditional})
    assert plain.status_code == 200 and plain.content == SCRIPT
    assert plain.headers["etag"] != compressed.headers["etag"]
    assert "content-encoding" not in plain.headers
    assert browser.get("/main.js", headers={**GZIP, "If-None-Match": plain.headers["etag"]}).status_code == 200
    partial = browser.get("/main.js", headers={**GZIP, "Range": "bytes=12-24"})
    assert partial.status_code == 206 and partial.content == SCRIPT[12:25]
    assert "content-encoding" not in partial.headers
    assert partial.headers["etag"] == plain.headers["etag"]
    assert browser.get("/style.css", headers=GZIP).headers["content-encoding"] == "gzip"


def test_only_static_assets_are_eligible(browser):
    for endpoint in ["/", "/api/health", "/small.js", "/image.png"]:
        response = browser.get(endpoint, headers=GZIP)
        assert response.status_code == 200
        assert "content-encoding" not in response.headers
    assert "/api/hassio_ingress/test123/main.js" in browser.get("/", headers=GZIP).text


@pytest.mark.parametrize(("accept", "expected"), [
    ("gzip, deflate, br", True), ("GZip; q=0.7", True), ("*", True),
    ("identity", False), ("br", False), ("*;q=1,gzip;q=0", False),
    ("gzip;q=0.00", False), ("gzip;q=bad", False), ("gzip;q=0.8,identity;q=1", False),
])
def test_negotiation(accept, expected):
    headers = Headers({"Accept-Encoding": accept})
    assert static_assets._accepts_gzip(headers) is expected


def test_extension_scripts_respond_only_while_authorized(browser, monkeypatch):
    blob = SCRIPT + b"//extension"

    async def read_asset(path):
        return blob if path == "remoteEntry.js" else None

    ext = SimpleNamespace(read_static_asset=read_asset)
    monkeypatch.setattr(browser.app.state.extensions, "get", lambda _: ext)
    uri = "/extensions/com.test.other/remoteEntry.js"
    response = browser.get(uri, headers=GZIP)
    assert response.status_code == 200 and response.content == blob
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["content-encoding"] == "gzip"
    assert "accept-encoding" in response.headers["vary"].lower()
    plain = browser.get(uri, headers={"Accept-Encoding": "gzip;q=0"})
    assert plain.content == blob and "content-encoding" not in plain.headers
    blob = SCRIPT + b"//updated"
    assert browser.get(uri, headers=GZIP).content == blob
    def deny(**kwargs):
        assert kwargs["action"] == "core:extension:use"
        assert kwargs["resource_selector"] == "com.test.other"
        raise HTTPException(status_code=403)

    with monkeypatch.context() as restricted:
        restricted.setattr(browser.app.state.auth, "authorize", deny)
        denied = browser.get(uri, headers=GZIP)
        assert denied.status_code == 403
        assert "content-encoding" not in denied.headers
    ext = None
    assert browser.get(uri, headers=GZIP).status_code == 404


def test_cache_reuses_encoded_bytes_and_expires_changed_assets(browser, monkeypatch):
    original = static_assets.gzip.compress
    calls = []

    def compress(data, **options):
        calls.append(len(data))
        return original(data, **options)

    monkeypatch.setattr(static_assets, "_cache", static_assets.OrderedDict())
    monkeypatch.setattr(static_assets, "_cache_size", 0)
    monkeypatch.setattr(static_assets.gzip, "compress", compress)
    monkeypatch.setattr(static_assets, "_CACHE_LIMIT", len(original(SCRIPT, compresslevel=5, mtime=0)) + 1)
    for _ in range(3):
        assert browser.get("/main.js", headers=GZIP).content == SCRIPT
    assert calls == [len(SCRIPT)]
    updated = SCRIPT.replace(b"toposync", b"replaced")
    (Path(browser.app.state.frontend_dir) / "main.js").write_bytes(updated)
    assert browser.get("/main.js", headers=GZIP).content == updated
    assert calls == [len(SCRIPT), len(SCRIPT)]
    assert len(static_assets._cache) == 1
