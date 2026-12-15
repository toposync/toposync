from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, FastAPI, routing
from fastapi.routing import APIRoute, APIWebSocketRoute
from fastapi.testclient import TestClient
import pytest

from test_agent_access import _bearer, _issue
from test_auth_local import _create_client, _setup_owner
from test_extension_manager_compatibility import _FakeEntryPoint
from toposync.extensions import ExtensionManifest
from toposync.runtime.auth import AGENT_ACTION, AGENT_RESOURCE


class CatalogExtension:
    def manifest(self):
        return ExtensionManifest(
            id="com.example.catalog", version="1.0.0", name="Example", api_prefixes=["/api/example"]
        )

    async def setup(self, app: FastAPI, **kwargs):
        @app.get(
            "/api/example/summary",
            summary="Example summary",
            openapi_extra={"x-toposync-agent": "read"},
        )
        async def summary(n: int = 1):
            return {"count": n}

        @app.get("/api/example/picture", openapi_extra={"x-toposync-agent": "images"})
        async def picture():
            return "picture"

        @app.get("/api/example/unclassified")
        async def unclassified():
            return "hidden"

        @app.get("/api/outside-prefix", openapi_extra={"x-toposync-agent": "read"})
        async def outside():
            return "out of scope"

        @app.post("/api/example/summary", openapi_extra={"x-toposync-agent": "read"})
        async def invalid_method():
            return "must not execute"

        @app.get("/api/example/unknown", openapi_extra={"x-toposync-agent": "unknown"})
        async def invalid_classification():
            return "invalid"

        @app.websocket("/api/example/feed")
        async def feed(websocket):
            pass


@pytest.fixture
def catalog_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    extension = _FakeEntryPoint("catalog", CatalogExtension)
    with _create_client(tmp_path, monkeypatch, entry_points=[extension]) as client:
        _setup_owner(client)
        yield client


def test_inventory_matches_installed_routes_and_has_no_page_overlap(catalog_client):
    client = catalog_client
    # FastAPI's own OpenAPI output is an independent inventory of documented
    # operations, including routers that are no longer flattened into app.routes.
    expected = {
        (method.upper(), path)
        for path, operations in client.get("/openapi.json").json()["paths"].items()
        for method in operations
        if method in {"get", "put", "post", "delete", "options", "head", "patch", "trace"}
    }
    contexts = getattr(routing, "iter_route_contexts", iter)
    for route in contexts(client.app.routes):
        original = getattr(route, "original_route", route)
        if isinstance(original, APIRoute) and not route.include_in_schema:
            expected.update((method, route.path_format) for method in route.methods)
        elif isinstance(original, APIWebSocketRoute):
            expected.add(("WEBSOCKET", route.path_format))
    offset = 0
    items = []
    while offset is not None:
        page = client.get("/api/catalog", params={"offset": offset, "limit": 17}).json()
        assert page["total"] == len(expected)
        items.extend(page["items"])
        offset = page["next_offset"]
        if offset is not None:
            assert offset == len(items) <= len(expected)
    assert len(items) == len(expected) == len({item["id"] for item in items})
    assert {(item["method"], item["path"]) for item in items} == expected
    assert client.get("/api/catalog?limit=101").status_code == 422
    assert client.get("/api/catalog?offset=-1").status_code == 422
    pending = client.get("/api/catalog?access=pending&extension=com.example.catalog").json()
    assert pending["total"] == 4
    assert all(item["access"] == "pending" for item in pending["items"])
    websocket = next(item for item in items if item["method"] == "WEBSOCKET")
    assert client.get(websocket["detail_path"]).json()["schema"] is None


def test_discovery_and_invocation_share_the_same_permissions(catalog_client):
    client = catalog_client
    basic = _bearer(_issue(client))
    images = _bearer(_issue(client, images=True))
    query = "/api/catalog?extension=com.example.catalog&method=get"
    first = client.get(query, headers=basic)
    assert "no-store" in first.headers["cache-control"]
    assert first.json()["total"] == 1
    assert first.json()["next_offset"] is None
    (item,) = first.json()["items"]
    assert item["path"] == "/api/example/summary"
    assert client.get("/api/catalog?q=EXAMPLE+SUMMARY", headers=basic).json()["items"] == [item]
    assert client.get("/api/catalog", params={"q": item["id"]}, headers=basic).json()["items"] == [
        item
    ]
    detail = client.get(item["detail_path"], headers=basic).json()["schema"]
    assert set(detail["paths"]) == {item["path"]}
    assert set(detail["paths"][item["path"]]) == {"get"}
    assert detail["paths"][item["path"]]["get"]["parameters"][0]["name"] == "n"
    assert detail["components"]["securitySchemes"]["agent"]["scheme"] == "bearer"
    assert client.get(item["path"], headers=basic).json() == {"count": 1}
    assert client.post(item["path"], headers=basic).status_code == 403
    (picture,) = client.get(query + "&access=images", headers=images).json()["items"]
    assert client.get(picture["path"], headers=images).status_code == 200
    assert client.get(picture["detail_path"], headers=basic).status_code == 404
    assert client.get(picture["path"], headers=basic).status_code == 403
    for route in (
        "/api/example/unclassified",
        "/api/example/unknown",
        "/api/outside-prefix",
        "/files/example",
        "/extensions/example/foo",
        "/api/auth/status",
    ):
        assert client.get(route, headers=images).status_code == 403


def test_partial_setup_never_enables_a_route(tmp_path, monkeypatch):
    class Broken(CatalogExtension):
        async def setup(self, app, **kwargs):
            await super().setup(app, **kwargs)
            raise RuntimeError("Simulated startup failure")

    with _create_client(
        tmp_path, monkeypatch, entry_points=[_FakeEntryPoint("broken", Broken)]
    ) as client:
        _setup_owner(client)
        headers = _bearer(_issue(client))
        assert (
            client.get("/api/catalog?extension=com.example.catalog", headers=headers).json()[
                "total"
            ]
            == 0
        )
        assert client.get("/api/example/summary", headers=headers).status_code == 403


def test_new_extension_needs_a_new_grant_and_existing_kits_keep_their_scope(tmp_path, monkeypatch):
    with _create_client(tmp_path, monkeypatch) as client:
        _setup_owner(client)
        before_install = _bearer(_issue(client, images=True))

    extension = _FakeEntryPoint("catalog", CatalogExtension)
    credentials = {"username": "owner", "password": "password123"}
    with _create_client(tmp_path, monkeypatch, entry_points=[extension]) as client:
        assert client.post("/api/auth/login", json=credentials).status_code == 200
        basic = _bearer(_issue(client))
        query = "/api/catalog?extension=com.example.catalog"
        assert client.get(query, headers=before_install).json()["items"] == []
        assert client.get("/api/example/summary", headers=before_install).status_code == 403
        (summary,) = client.get(query, headers=basic).json()["items"]
        assert client.get(summary["detail_path"], headers=before_install).status_code == 404

    class Updated(CatalogExtension):
        async def setup(self, app: FastAPI, **kwargs):
            await super().setup(app, **kwargs)

            @app.get("/api/example/version", openapi_extra={"x-toposync-agent": "read"})
            async def version():
                return {"version": 2}

    updated = _FakeEntryPoint("catalog", Updated)
    with _create_client(tmp_path, monkeypatch, entry_points=[updated]) as client:
        assert client.get("/api/example/version", headers=before_install).status_code == 403
        assert client.get("/api/example/version", headers=basic).json() == {"version": 2}
        assert client.get("/api/example/picture", headers=basic).status_code == 403
        assert client.get(query, headers=basic).json()["total"] == 2


def test_empty_scope_list_is_not_a_wildcard(catalog_client):
    kit = _issue(catalog_client, images=True)
    store = catalog_client.app.state.auth.store
    user_id = store.get_service_token_session(kit["token"]).user.id
    store.upsert_grant(
        user_id=user_id,
        action=AGENT_ACTION,
        resource_type=AGENT_RESOURCE,
        include=[],
        exclude=[],
        include_agent=True,
    )
    for path in ("/api/catalog", "/api/example/picture"):
        assert catalog_client.get(path, headers=_bearer(kit)).status_code == 403


@pytest.mark.parametrize("reverse", [False, True])
def test_overlapping_prefixes_and_contradictory_ownership_are_pending(
    tmp_path, monkeypatch, reverse
):
    class Other:
        package = "other_test_extension"

        def manifest(self):
            return ExtensionManifest(
                id="com.example.other",
                name="Other",
                version="1.0.0",
                api_prefixes=["/api/example/picture", "/api/other"],
            )

        async def setup(self, app, **kwargs):
            async def mismatch():
                return "wrong owner"

            mismatch.__module__ = self.package
            app.get("/api/example/mismatch", openapi_extra={"x-toposync-agent": "read"})(mismatch)

    entries = [_FakeEntryPoint("example", CatalogExtension), _FakeEntryPoint("other", Other)]
    with _create_client(
        tmp_path, monkeypatch, entry_points=entries[::-1] if reverse else entries
    ) as client:
        _setup_owner(client)
        headers = _bearer(_issue(client, images=True))
        assert client.get("/api/example/summary", headers=headers).status_code == 200
        for path in ("/api/example/picture", "/api/example/mismatch"):
            query = {"q": path}
            (entry,) = client.get("/api/catalog", params=query).json()["items"]
            assert entry["access"] == "pending"
            assert client.get("/api/catalog", params=query, headers=headers).json()["total"] == 0
            assert client.get(entry["detail_path"], headers=headers).status_code == 404
            assert client.get(path, headers=headers).status_code == 403


def test_catalog_and_full_documentation_require_authentication(catalog_client):
    client = catalog_client
    kit = _bearer(_issue(client))
    paths = ("/openapi.json", "/docs", "/redoc", "/docs/oauth2-redirect")
    for path in paths:
        assert client.get(path).status_code == 200
        assert client.get(path, headers=kit).status_code == 403
    client.cookies.clear()
    for path in (*paths, "/api/catalog", "/api/catalog/not-an-operation"):
        assert client.get(path).status_code == 401
    assert client.get("/api/catalog", headers=kit).status_code == 200
    assert client.get("/api/catalog", params={"token": kit["Authorization"]}).status_code == 401


def test_proxy_prefix_is_not_part_of_authorization_paths(tmp_path, monkeypatch):
    app = _create_client(tmp_path, monkeypatch).app
    with TestClient(app, root_path="/toposync") as client:
        _setup_owner(client)
        headers = _bearer(_issue(client, base_url="https://example.com/toposync"))
        client.cookies.clear()
        for path in ("/openapi.json", "/docs", "/api/catalog", "/api/access/agents"):
            assert client.get("/toposync" + path).status_code == 401
        result = client.get("/toposync/api/catalog?q=composition", headers=headers)
        assert result.status_code == 200
        (item,) = result.json()["items"]
        assert client.get("/toposync" + item["detail_path"], headers=headers).status_code == 200


def test_nested_router_preserves_effective_prefix_schema_and_first_match(tmp_path, monkeypatch):
    class Nested(CatalogExtension):
        async def setup(self, app, **kwargs):
            leaf = APIRouter()

            @leaf.get("/hidden")
            async def hidden():
                return "private"

            @leaf.get("/{name}", openapi_extra={"x-toposync-agent": "read"})
            async def get_one(name: str):
                return {"name": name}

            @leaf.websocket("/updates")
            async def updates(websocket):
                pass

            branch = APIRouter(prefix="/api/example")
            branch.include_router(leaf, prefix="/one")
            branch.include_router(leaf, prefix="/two", include_in_schema=False)
            app.include_router(branch)

    entry = _FakeEntryPoint("nested", Nested)
    app = _create_client(tmp_path, monkeypatch, entry_points=[entry]).app
    with TestClient(app, root_path="/site") as client:
        _setup_owner(client)
        kit = _bearer(_issue(client))
        query = "/site/api/catalog?extension=com.example.catalog"
        inventory = client.get(query).json()
        assert inventory["total"] == 6
        assert sum(item["method"] == "WEBSOCKET" for item in inventory["items"]) == 2
        (item,) = client.get(query, headers=kit).json()["items"]
        assert item["path"] == "/api/example/one/{name}"
        detail = client.get("/site" + item["detail_path"], headers=kit).json()
        assert list(detail["schema"]["paths"]) == [item["path"]]
        prefix = "/site/api/example/"
        assert client.get(prefix + "one/item", headers=kit).json() == {"name": "item"}
        assert client.get(prefix + "one/hidden", headers=kit).status_code == 403
        assert client.get(prefix + "two/item", headers=kit).status_code == 403


def test_official_routes_have_explicit_kit_policy(tmp_path, monkeypatch):
    from importlib.metadata import entry_points

    extensions = [
        entry for entry in entry_points(group="toposync.extensions")
        if entry.module.startswith("toposync_ext_") and
        (Path(__file__).parents[1] / "extensions" / entry.module.split(".")[0].removeprefix("toposync_ext_")).is_dir()
    ]
    with _create_client(tmp_path, monkeypatch, entry_points=extensions) as client:
        _setup_owner(client)
        catalog = list(client.app.state.api_catalog.values())
        missing = [(op.method, op.route.path) for op in catalog if not op.policy]
        assert missing == []
        for options in ({"mode": "full"}, {"mode": "operate", "images": True}, {"mode": "read"}):
            kit = _issue(client, **options)
            visible = set()
            offset = 0
            while offset is not None:
                page = client.get(f"/api/catalog?limit=100&offset={offset}", headers=_bearer(kit)).json()
                visible.update(item["id"] for item in page["items"])
                offset = page["next_offset"]
            assert visible == {op.identifier for op in catalog if set(op.required) <= set(kit["scopes"])}
