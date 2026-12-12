from __future__ import annotations

import asyncio
import logging

from fastapi import FastAPI
import pytest

from toposync.extensions.manifest import ExtensionManifest
from toposync.extensions.manager import ExtensionManager
import toposync.extensions.manager as ext_manager_mod
from toposync.runtime.event_bus import EventBus
from toposync.runtime.services import ServiceRegistry


class _FakeEntryPoint:
    def __init__(self, name: str, plugin_type: type) -> None:
        self.name = name
        self.value = f"tests:{plugin_type.__name__}"
        self._plugin_type = plugin_type

    def load(self):
        return self._plugin_type


def _make_plugin(manifest_payload: dict[str, object], setup_calls: list[str]) -> type:
    class _Plugin:
        def manifest(self) -> ExtensionManifest:
            return ExtensionManifest.model_validate(manifest_payload)

        async def setup(self, app, *, bus, services) -> None:  # noqa: ANN001, ARG002
            setup_calls.append(str(manifest_payload["id"]))

    _Plugin.__name__ = f"Plugin_{str(manifest_payload['id']).split('.')[-1]}"
    return _Plugin


def _load_manager(
    *,
    entry_points: list[_FakeEntryPoint],
    monkeypatch: pytest.MonkeyPatch,
    core_version: str = "0.3.0",
    disabled_extension_ids: set[str] | None = None,
) -> ExtensionManager:
    monkeypatch.setattr(ext_manager_mod, "_iter_entry_points", lambda _group: entry_points)
    monkeypatch.setattr(ext_manager_mod, "_current_core_version", lambda: core_version)
    manager = ExtensionManager(
        group="toposync.extensions",
        disabled_extension_ids=disabled_extension_ids,
    )
    asyncio.run(manager.load(app=FastAPI(), bus=EventBus(), services=ServiceRegistry()))
    return manager


def test_extension_manager_skips_incompatible_core_version(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    setup_calls: list[str] = []
    incompatible_plugin = _make_plugin(
        {
            "id": "com.test.future",
            "name": "Future",
            "version": "0.1.0",
            "requires_core_version": ">=0.4",
        },
        setup_calls,
    )

    caplog.set_level(logging.WARNING, logger="toposync.extensions")
    manager = _load_manager(
        entry_points=[_FakeEntryPoint("future", incompatible_plugin)],
        monkeypatch=monkeypatch,
    )

    assert manager.public_extensions() == []
    assert setup_calls == []
    assert "requires Toposync core version" in caplog.text


@pytest.mark.parametrize('compatible', [False, True])
@pytest.mark.parametrize('fail', [False, True])
def test_disabled_extension_runs_only_compatible_retention_hook(monkeypatch, compatible, fail):
    setup_calls, retention_calls = [], []
    plugin = _make_plugin({'id': 'com.test.retained', 'name': 'Retained', 'version': '0.1.0',
        'requires_core_version': '>=0.1' if compatible else '>=999'}, setup_calls)
    async def maintain(self, app):
        retention_calls.append('retention')
        if fail:
            raise RuntimeError('synthetic retention failure')
    plugin.setup_retention = maintain
    manager = _load_manager(entry_points=[_FakeEntryPoint('retained', plugin)], monkeypatch=monkeypatch,
        disabled_extension_ids={'com.test.retained'})
    assert setup_calls == [] and manager.public_extensions() == [] and manager.auth_routes() == []
    assert retention_calls == (['retention'] if compatible else [])
    assert any(item['code'] == 'retention_setup_failed' for item in manager.public_diagnostics()) is (compatible and fail)


def test_extension_manager_skips_when_required_extension_is_missing(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    setup_calls: list[str] = []
    dependent_plugin = _make_plugin(
        {
            "id": "com.test.dependent",
            "name": "Dependent",
            "version": "0.1.0",
            "requires_extensions": ["com.test.base"],
        },
        setup_calls,
    )

    caplog.set_level(logging.WARNING, logger="toposync.extensions")
    manager = _load_manager(
        entry_points=[_FakeEntryPoint("dependent", dependent_plugin)],
        monkeypatch=monkeypatch,
    )

    assert manager.get("com.test.dependent") is None
    assert setup_calls == []
    assert "requires extension 'com.test.base'" in caplog.text


def test_extension_manager_skips_dependents_of_rejected_extensions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup_calls: list[str] = []
    base_plugin = _make_plugin(
        {
            "id": "com.test.base",
            "name": "Base",
            "version": "0.1.0",
            "requires_core_version": ">=0.4",
        },
        setup_calls,
    )
    dependent_plugin = _make_plugin(
        {
            "id": "com.test.dependent",
            "name": "Dependent",
            "version": "0.1.0",
            "requires_extensions": ["com.test.base"],
        },
        setup_calls,
    )
    ok_plugin = _make_plugin(
        {
            "id": "com.test.ok",
            "name": "OK",
            "version": "0.1.0",
        },
        setup_calls,
    )

    manager = _load_manager(
        entry_points=[
            _FakeEntryPoint("base", base_plugin),
            _FakeEntryPoint("dependent", dependent_plugin),
            _FakeEntryPoint("ok", ok_plugin),
        ],
        monkeypatch=monkeypatch,
    )

    assert [item["id"] for item in manager.public_extensions()] == ["com.test.ok"]
    assert setup_calls == ["com.test.ok"]


def test_extension_manager_skips_dependents_of_disabled_extensions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup_calls: list[str] = []
    base_plugin = _make_plugin(
        {
            "id": "com.test.base",
            "name": "Base",
            "version": "0.1.0",
        },
        setup_calls,
    )
    dependent_plugin = _make_plugin(
        {
            "id": "com.test.dependent",
            "name": "Dependent",
            "version": "0.1.0",
            "requires_extensions": ["com.test.base"],
        },
        setup_calls,
    )

    manager = _load_manager(
        entry_points=[
            _FakeEntryPoint("base", base_plugin),
            _FakeEntryPoint("dependent", dependent_plugin),
        ],
        monkeypatch=monkeypatch,
        disabled_extension_ids={"com.test.base"},
    )

    assert manager.public_extensions() == []
    assert setup_calls == []


def test_extension_manager_validates_required_extension_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup_calls: list[str] = []
    base_plugin = _make_plugin(
        {
            "id": "com.test.base",
            "name": "Base",
            "version": "0.1.0",
        },
        setup_calls,
    )
    dependent_plugin = _make_plugin(
        {
            "id": "com.test.dependent",
            "name": "Dependent",
            "version": "0.1.0",
            "requires_extensions": ["com.test.base>=0.2"],
        },
        setup_calls,
    )

    manager = _load_manager(
        entry_points=[
            _FakeEntryPoint("base", base_plugin),
            _FakeEntryPoint("dependent", dependent_plugin),
        ],
        monkeypatch=monkeypatch,
    )

    assert [item["id"] for item in manager.public_extensions()] == ["com.test.base"]
    assert setup_calls == ["com.test.base"]


def test_extension_manager_sets_up_dependencies_before_dependents(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup_calls: list[str] = []
    base_plugin = _make_plugin(
        {
            "id": "com.test.base",
            "name": "Base",
            "version": "0.1.0",
        },
        setup_calls,
    )
    dependent_plugin = _make_plugin(
        {
            "id": "com.test.dependent",
            "name": "Dependent",
            "version": "0.1.0",
            "requires_extensions": ["com.test.base"],
        },
        setup_calls,
    )

    _load_manager(
        entry_points=[
            _FakeEntryPoint("dependent", dependent_plugin),
            _FakeEntryPoint("base", base_plugin),
        ],
        monkeypatch=monkeypatch,
    )

    assert setup_calls == ["com.test.base", "com.test.dependent"]


def test_extension_manager_skips_setup_when_required_extension_setup_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup_calls: list[str] = []

    class _FailingBase:
        def manifest(self) -> ExtensionManifest:
            return ExtensionManifest.model_validate(
                {"id": "com.test.base", "name": "Base", "version": "0.1.0"}
            )

        async def setup(self, app, *, bus, services) -> None:  # noqa: ANN001, ARG002
            setup_calls.append("com.test.base")
            raise RuntimeError("setup failed")

    dependent_plugin = _make_plugin(
        {
            "id": "com.test.dependent",
            "name": "Dependent",
            "version": "0.1.0",
            "requires_extensions": ["com.test.base"],
        },
        setup_calls,
    )
    manager = _load_manager(
        entry_points=[
            _FakeEntryPoint("dependent", dependent_plugin),
            _FakeEntryPoint("base", _FailingBase),
        ],
        monkeypatch=monkeypatch,
    )

    assert setup_calls == ["com.test.base"]
    assert manager.public_extensions() == []
    assert manager.get("com.test.base") is manager.get("com.test.dependent") is None
    assert any(
        item["extension_id"] == "com.test.dependent"
        and item["code"] == "required_extension_setup_failed"
        for item in manager.public_diagnostics()
    )


def test_extension_manager_reports_setup_dependency_cycles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup_calls: list[str] = []
    first = _make_plugin(
        {
            "id": "com.test.first",
            "name": "First",
            "version": "0.1.0",
            "requires_extensions": ["com.test.second"],
        },
        setup_calls,
    )
    second = _make_plugin(
        {
            "id": "com.test.second",
            "name": "Second",
            "version": "0.1.0",
            "requires_extensions": ["com.test.first"],
        },
        setup_calls,
    )
    manager = _load_manager(
        entry_points=[
            _FakeEntryPoint("first", first),
            _FakeEntryPoint("second", second),
        ],
        monkeypatch=monkeypatch,
    )

    assert setup_calls == []
    assert manager.public_extensions() == []
    assert manager.get("com.test.first") is manager.get("com.test.second") is None
    cycle_diagnostics = [
        item for item in manager.public_diagnostics() if item["code"] == "setup_dependency_cycle"
    ]
    assert {item["extension_id"] for item in cycle_diagnostics} == {
        "com.test.first",
        "com.test.second",
    }


def test_extension_manager_registers_manifest_api_prefixes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup_calls: list[str] = []
    plugin = _make_plugin(
        {
            "id": "com.test.api",
            "name": "API",
            "version": "0.1.0",
            "api_prefixes": ["/api/test-api"],
        },
        setup_calls,
    )

    manager = _load_manager(
        entry_points=[_FakeEntryPoint("api", plugin)],
        monkeypatch=monkeypatch,
    )

    assert setup_calls == ["com.test.api"]
    routes = manager.auth_routes()
    assert len(routes) == 1
    assert routes[0].extension_id == "com.test.api"
    assert routes[0].prefix == "/api/test-api"
    assert routes[0].action == "core:extension:use"


def test_extension_manager_validates_settings_authorization_requirements(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup_calls: list[str] = []
    plugin = _make_plugin(
        {
            "id": "com.test.settings-auth",
            "name": "Settings auth",
            "version": "0.1.0",
        },
        setup_calls,
    )

    def requirements(self, *, current_settings, proposed_settings):  # noqa: ANN001, ANN202
        assert current_settings == {"devices": []}
        assert proposed_settings == {"devices": [{"id": "one"}]}
        return [
            {
                "action": "example:device:configure",
                "resource_type": "example:device",
                "resource_selector": "one",
            },
            {
                "action": "example:device:configure",
                "resource_type": "example:device",
                "resource_selector": "one",
            },
        ]

    plugin.settings_authorization_requirements = requirements
    manager = _load_manager(
        entry_points=[_FakeEntryPoint("settings-auth", plugin)],
        monkeypatch=monkeypatch,
    )

    result = manager.settings_authorization_requirements(
        "com.test.settings-auth",
        current_settings={"devices": []},
        proposed_settings={"devices": [{"id": "one"}]},
    )

    assert len(result) == 1
    assert result[0].action == "example:device:configure"
    assert result[0].resource_type == "example:device"
    assert result[0].resource_selector == "one"


def test_extension_manager_keeps_settings_authorization_for_disabled_extensions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup_calls: list[str] = []
    plugin = _make_plugin(
        {
            "id": "com.test.settings-auth-disabled",
            "name": "Disabled settings auth",
            "version": "0.1.0",
        },
        setup_calls,
    )

    def requirements(self, *, current_settings, proposed_settings):  # noqa: ANN001, ANN202
        assert current_settings == {"devices": []}
        assert proposed_settings == {"devices": [{"id": "one"}]}
        return [
            {
                "action": "example:device:configure",
                "resource_type": "example:device",
                "resource_selector": "one",
            }
        ]

    plugin.settings_authorization_requirements = requirements
    manager = _load_manager(
        entry_points=[_FakeEntryPoint("settings-auth-disabled", plugin)],
        monkeypatch=monkeypatch,
        disabled_extension_ids={"com.test.settings-auth-disabled"},
    )

    assert manager.get("com.test.settings-auth-disabled") is None
    assert setup_calls == []
    result = manager.settings_authorization_requirements(
        "com.test.settings-auth-disabled",
        current_settings={"devices": []},
        proposed_settings={"devices": [{"id": "one"}]},
    )
    assert len(result) == 1
    assert result[0].resource_selector == "one"


def test_extension_manager_rejects_async_or_malformed_settings_authorization_hooks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup_calls: list[str] = []
    asynchronous_plugin = _make_plugin(
        {
            "id": "com.test.settings-auth-async",
            "name": "Settings auth async",
            "version": "0.1.0",
        },
        setup_calls,
    )

    async def asynchronous_requirements(
        self,
        *,
        current_settings,
        proposed_settings,  # noqa: ANN001
    ):  # noqa: ANN202
        return []

    asynchronous_plugin.settings_authorization_requirements = asynchronous_requirements
    manager = _load_manager(
        entry_points=[_FakeEntryPoint("settings-auth-async", asynchronous_plugin)],
        monkeypatch=monkeypatch,
    )
    with pytest.raises(RuntimeError, match="must be synchronous"):
        manager.settings_authorization_requirements(
            "com.test.settings-auth-async",
            current_settings={},
            proposed_settings={"changed": True},
        )

    malformed_plugin = _make_plugin(
        {
            "id": "com.test.settings-auth-malformed",
            "name": "Settings auth malformed",
            "version": "0.1.0",
        },
        setup_calls,
    )

    def malformed_requirements(
        self,
        *,
        current_settings,
        proposed_settings,  # noqa: ANN001
    ):  # noqa: ANN202
        return [{"action": "example:device:configure"}]

    malformed_plugin.settings_authorization_requirements = malformed_requirements
    manager = _load_manager(
        entry_points=[_FakeEntryPoint("settings-auth-malformed", malformed_plugin)],
        monkeypatch=monkeypatch,
    )
    with pytest.raises(RuntimeError, match="incomplete requirement"):
        manager.settings_authorization_requirements(
            "com.test.settings-auth-malformed",
            current_settings={},
            proposed_settings={"changed": True},
        )


def test_extension_manager_reports_missing_frontend_remote_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup_calls: list[str] = []
    plugin = _make_plugin(
        {
            "id": "com.test.frontend",
            "name": "Frontend",
            "version": "0.1.0",
            "frontend": {
                "kind": "module-federation",
                "remote_entry": "remoteEntry.js",
                "scope": "test_frontend",
                "module": "./activate",
            },
        },
        setup_calls,
    )

    manager = _load_manager(
        entry_points=[_FakeEntryPoint("frontend", plugin)],
        monkeypatch=monkeypatch,
    )

    diagnostics = manager.public_diagnostics()
    assert any(
        item["extension_id"] == "com.test.frontend" and item["code"] == "frontend_static_missing"
        for item in diagnostics
    )


def test_extension_manager_reports_incompatible_extensions_in_diagnostics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup_calls: list[str] = []
    plugin = _make_plugin(
        {
            "id": "com.test.future",
            "name": "Future",
            "version": "0.1.0",
            "requires_core_version": ">=0.4",
        },
        setup_calls,
    )

    manager = _load_manager(
        entry_points=[_FakeEntryPoint("future", plugin)],
        monkeypatch=monkeypatch,
    )

    diagnostics = manager.public_diagnostics()
    assert any(
        item["extension_id"] == "com.test.future" and item["code"] == "incompatible_extension"
        for item in diagnostics
    )


def test_failed_setup_never_publishes_resources_or_rolls_back_its_peer(monkeypatch, tmp_path):
    from fastapi import APIRouter
    from fastapi.testclient import TestClient

    from toposync.extensions import register_extension_shutdown_callback, run_extension_shutdown_callbacks
    from toposync.runtime.config_store import ConfigStore, UserDataPaths
    from toposync.runtime.pipelines import OperatorRegistry

    app, bus, services = FastAPI(), EventBus(), ServiceRegistry()
    store = ConfigStore(paths=UserDataPaths(tmp_path, tmp_path / "config.json", tmp_path / "files"))
    registry = OperatorRegistry()
    app.state.config_store = store
    app.state.pipeline_operator_registry = registry
    services.register("pipelines.register_operator", registry.register_operator)
    services.register("existing", lambda: "original")
    closed, events, calls = [], [], []
    entered, release = asyncio.Event(), asyncio.Event()
    both_registered = asyncio.Barrier(2)
    (tmp_path / "remote.js").write_text("ok")

    def fixture(label):
        class Plugin:
            def manifest(self):
                return ExtensionManifest(
                    id=f"com.test.{label}", name=label, version="1", api_prefixes=[f"/api/{label}"],
                    private_settings=label == "broken",
                )

            def static_root(self):
                return tmp_path

            async def setup(self, app, *, bus, services):
                router = APIRouter()

                @router.get(f"/api/{label}")
                async def read():
                    return {"value": getattr(app.state, label), "later": app.state.later}

                app.include_router(router)
                setattr(app.state, label, label)
                register_extension_shutdown_callback(app, lambda: closed.append(label))
                bus.on("tick", lambda *args: events.append(label))
                bus.set_default_handler(label, lambda _: label)
                services.register(f"{label}.get", lambda: label)
                await services.call("pipelines.register_operator", operator_id=f"{label}.op")
                store.register_extension_settings_patch_filter(label, lambda *args: {"owner": label})
                assert await services.call(f"{label}.get") == label
                assert registry.get(f"{label}.op")
                await both_registered.wait()
                entered.set()
                await release.wait()
                if label == "broken":
                    raise RuntimeError("private fault marker")

        return Plugin

    child = _make_plugin(
        {"id": "com.test.child", "name": "Child", "version": "1", "requires_extensions": ["com.test.broken"]},
        calls,
    )
    entries = [
        _FakeEntryPoint("broken", fixture("broken")),
        _FakeEntryPoint("healthy", fixture("healthy")),
        _FakeEntryPoint("child", child),
    ]
    monkeypatch.setattr(ext_manager_mod, "_iter_entry_points", lambda _: entries)
    manager = ExtensionManager(group="test")

    async def run():
        load = asyncio.create_task(manager.load(app=app, bus=bus, services=services))
        await asyncio.wait_for(entered.wait(), 3)
        try:
            assert manager.public_extensions() == []
            assert manager.get("com.test.broken") is None
            assert services.list_ids() == ["existing", "pipelines.register_operator"]
            assert not registry.list_operators()
            assert not hasattr(app.state, "healthy")
            assert not any(r.path.startswith("/api/") for r in app.routes)
            await bus.emit("tick", None)
            assert not events
        finally:
            release.set()
            await asyncio.wait_for(load, 3)

        assert closed == ["broken"]
        assert calls == []
        assert [item["id"] for item in manager.public_extensions()] == ["com.test.healthy"]
        assert [route.prefix for route in manager.auth_routes()] == ["/api/healthy"]
        assert manager.settings_are_private("com.test.broken")
        assert manager.get("com.test.broken") is manager.get("com.test.child") is None
        assert manager.is_ready("com.test.healthy")
        assert manager.shareable_extension_ids() == {"com.test.healthy"}
        assert await manager.get("com.test.healthy").read_static_asset("remote.js") == b"ok"
        assert not hasattr(app.state, "broken")
        assert await services.call("existing") == "original"
        assert services.list_ids() == ["existing", "healthy.get", "pipelines.register_operator"]
        assert registry.get("broken.op") is None and registry.get("healthy.op")
        assert (await bus.emit("broken", None)).result is None
        assert (await bus.emit("healthy", None)).result == "healthy"
        await bus.emit("tick", None)
        assert events == ["healthy"]
        assert await store.patch_extension_settings("broken", {"x": 1}) == {"x": 1}
        assert await store.patch_extension_settings("healthy", {"x": 1}) == {"owner": "healthy"}
        assert "private fault marker" not in str(manager.public_diagnostics())
        app.state.later = "after registration"
        with TestClient(app) as client:
            assert client.get("/api/broken").status_code == 404
            assert client.get("/api/healthy").json() == {"value": "healthy", "later": "after registration"}
        await run_extension_shutdown_callbacks(app)
        await run_extension_shutdown_callbacks(app)
        assert closed == ["broken", "healthy"]

    asyncio.run(run())


def test_service_collision_keeps_original_binding_and_discards_other_registrations(monkeypatch):
    app, bus, services = FastAPI(), EventBus(), ServiceRegistry()
    services.register("original", lambda: 7)
    plugin = _make_plugin({"id": "com.test.collision", "name": "Collision", "version": "1"}, [])

    async def setup(self, app, *, bus, services):
        services.register("staged", lambda: 0)
        services.register("original", lambda: 8)

    plugin.setup = setup
    entries = [_FakeEntryPoint("collision", plugin)]
    monkeypatch.setattr(ext_manager_mod, "_iter_entry_points", lambda _: entries)
    manager = ExtensionManager(group="test")
    asyncio.run(manager.load(app=app, bus=bus, services=services))
    assert asyncio.run(services.call("original")) == 7
    assert services.list_ids() == ["original"]
    assert not manager.is_ready("com.test.collision")
    assert any(d["code"] == "setup_failed" for d in manager.public_diagnostics())


@pytest.mark.parametrize("failure", ["event", "handlers", "routes", "state", "late_callback"])
def test_invalid_setup_does_not_publish_or_stop_another_owner(monkeypatch, failure):
    from toposync.extensions import register_extension_shutdown_callback
    from toposync.extensions.base import run_extension_shutdown_callbacks

    app, bus, services = FastAPI(), EventBus(), ServiceRegistry()
    fired, closed = [], []
    app.state.shared = "original"
    register_extension_shutdown_callback(app, lambda: closed.append("original"))
    bus.on("tick", lambda *args: fired.append("original"))
    plugin = _make_plugin({"id": "com.test.invalid", "name": "Invalid", "version": "1"}, [])

    async def setup(self, app, *, bus, services):
        app.get("/new")(lambda: "unpublished")
        register_extension_shutdown_callback(app, lambda: closed.append("invalid"))
        services.register("staged", lambda: None)
        app.state.staged = True
        if failure == "event":
            bus.on("tick", lambda *args: fired.append("invalid"), priority="invalid")
        elif failure == "handlers":
            app.add_exception_handler(RuntimeError, lambda *args: None)
        elif failure == "routes":
            app.get("/docs")(lambda: None)
        elif failure == "state":
            app.state.shared = "changed"
        elif failure == "late_callback":
            register_extension_shutdown_callback(app, None)

    plugin.setup = setup
    monkeypatch.setattr(ext_manager_mod, "_iter_entry_points", lambda _: [_FakeEntryPoint("invalid", plugin)])

    async def run():
        manager = ExtensionManager(group="test")
        await manager.load(app=app, bus=bus, services=services)
        await manager.load(app=app, bus=bus, services=services)
        assert closed == ["invalid"]
        assert manager.public_extensions() == []
        assert services.list_ids() == []
        assert not hasattr(app.state, "staged") and app.state.shared == "original"
        assert not any(r.path == "/new" for r in app.routes)
        assert RuntimeError not in app.exception_handlers
        await bus.emit("tick", None)
        assert fired == ["original"]
        await run_extension_shutdown_callbacks(app)
        assert closed == ["invalid", "original"]

    asyncio.run(run())


def test_discovery_survives_malformed_manifest_and_unreadable_assets(monkeypatch):
    class Invalid:
        def manifest(self):
            return None

    class BrokenPath:
        def joinpath(self, path):
            raise OSError("private error")

    calls = []
    plugin = _make_plugin({
        "id": "com.test.assets", "name": "Assets", "version": "1",
        "frontend": {"remote_entry": "remote.js", "scope": "test", "module": "./activate"},
    }, calls)
    plugin.static_root = lambda self: BrokenPath()
    healthy = _make_plugin({"id": "com.test.good", "name": "Good", "version": "1"}, calls)
    manager = _load_manager(
        entry_points=[_FakeEntryPoint("bad", Invalid), _FakeEntryPoint("assets", plugin),
                      _FakeEntryPoint("good", healthy)],
        monkeypatch=monkeypatch,
    )
    assert sorted(calls) == ["com.test.assets", "com.test.good"]
    assert {d["code"] for d in manager.public_diagnostics()} == {"manifest_read_failed", "static_root_failed"}
    assert "private error" not in str(manager.public_diagnostics())
    assert asyncio.run(manager.get("com.test.assets").read_static_asset("remote.js")) is None
    assert manager.is_ready("com.test.good")


def test_failed_or_cancelled_setup_cannot_register_from_an_inherited_task():
    from toposync.extensions import register_extension_shutdown_callback
    from toposync.extensions.setup import extension_setup

    async def run():
        app, services = FastAPI(), ServiceRegistry()
        closed = []
        ready, release = asyncio.Event(), asyncio.Event()

        async def late():
            await release.wait()
            services.register("late", lambda: None)

        async def setup():
            async with extension_setup(app, "owner") as scoped:
                register_extension_shutdown_callback(scoped, lambda: closed.append("owner"))
                services.register("early", lambda: None)
                tasks.append(asyncio.create_task(late()))
                ready.set()
                await release.wait()

        tasks = []
        task = asyncio.create_task(setup())
        await asyncio.wait_for(ready.wait(), 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        release.set()
        with pytest.raises(RuntimeError, match="closed"):
            await tasks[0]
        assert closed == ["owner"]
        assert not services.list_ids()

    asyncio.run(run())
