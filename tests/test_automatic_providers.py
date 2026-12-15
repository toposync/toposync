"""Automatic provider contracts at the service, controller, and HTTP boundaries."""

import asyncio
from functools import partial

from fastapi import FastAPI

from test_auth_local import _create_client, _setup_owner
from test_automatic_managed_lines import wall
from test_automatic_observations import configuration
from toposync.extensions.base import run_extension_shutdown_callbacks
from toposync.runtime import automatic_providers
from toposync.runtime.event_bus import EventBus
from toposync.runtime.services import ServiceRegistry
from toposync_ext_ai.plugin import AiExtension
from toposync_ext_cameras.automatic import register_automatic_planner
from toposync_ext_home_assistant.automatic import (
    register_automatic_capabilities as register_home_assistant,
)
from toposync_ext_vision.automatic import register_automatic_capabilities as register_vision


def test_official_descriptors_retain_their_domain_metadata():
    async def scenario():
        services = ServiceRegistry()
        register_automatic_planner(services)
        register_home_assistant(services)
        register_vision(services)
        app = FastAPI()
        config = configuration()
        config.compositions[0].elements.append(wall())
        try:
            await AiExtension().setup(app, bus=EventBus(), services=services)
            for name in services.list_ids("automatic.catalog."):
                entries = await services.call(name)
                assert entries
                assert (
                    automatic_providers.validate_batch(automatic_providers.catalog, entries)
                    == entries
                )
            for name, schema in (
                ("automatic.targets.cameras", automatic_providers.targets),
                ("automatic.managed.camera_lines", automatic_providers.managed),
            ):
                entries = await services.call(name, configuration=config)
                assert entries
                assert automatic_providers.validate_batch(schema, entries) == entries
        finally:
            await run_extension_shutdown_callbacks(app)

    asyncio.run(scenario())


def capability(**updates):
    return {
        "id": "fixture.activity",
        "extension_id": "fixture",
        "kind": "observation",
        "planner": "fixture.plan",
        "operators": [],
        **updates,
    }


def test_structural_failures_are_reported_by_service_and_recover_without_configuration_edits(
    tmp_path, legacy_automatic, monkeypatch
):
    with _create_client(tmp_path, monkeypatch) as client:
        _setup_owner(client)
        services = client.app.state.automatic.services
        field = {"type": "multiple", "name": "categories", "title": {"en": "Categories"}}
        option = {"value": "item", "title": {"en": "Item"}}
        failures = {
            "automatic.catalog.reserved": [capability(), capability(id="core.record")],
            "automatic.catalog.duplicate": [capability(), capability()],
            "automatic.catalog.blank": [capability(extension_id="  ")],
            "automatic.catalog.choice": [
                capability(fields=[{**field, "choices": [{**option, "value": {}}]}])
            ],
            "automatic.catalog.field": [
                capability(resource_fields=[{**field, "type": "unsupported"}])
            ],
            "automatic.catalog.default": [
                capability(fields=[{**field, "choices": [option], "default": {}}])
            ],
            "automatic.catalog.extra": [capability(extra={"bad": float("nan")})],
            "automatic.catalog.encoding": [capability(title={"en": "\ud801"})],
            "automatic.catalog.panel": [
                capability(configuration_panels=[{"operator": [], "field": "private"}])
            ],
            "automatic.managed.fixture": [
                {"id": "managed_thing", "summary": {"notice_filter": []}}
            ],
            "automatic.targets.fixture": [
                {"id": "target", "name": "Target", "scope": {}, "sources": []}
            ],
        }
        for identifier, batch in failures.items():
            services.register(identifier, lambda batch=batch, **_: batch)

        snapshot = client.get("/api/automatic").json()
        assert snapshot["provider_error_reasons"] == {
            name: "invalid_descriptor" for name in failures
        }
        assert [item["id"] for item in snapshot["catalog"]] == ["core.record"]
        assert snapshot["catalog"][0]["available"]
        assert snapshot["targets"] == [] and snapshot["managed"] == []
        for batch in failures.values():
            batch.clear()
        failures["automatic.managed.fixture"].append({"id": "managed_thing", "name": "Recovered"})
        failures["automatic.targets.fixture"].append(
            {
                "id": "target",
                "name": "Target",
                "scope": {"camera_ids": ["front"]},
                "sources": [],
            }
        )
        assert client.get("/api/automatic").json()["provider_errors"] == sorted(failures)
        recovered = client.post("/api/automatic/providers/retry").json()
        assert recovered["provider_errors"] == []
        assert recovered["configuration"] == snapshot["configuration"]
        assert recovered["managed"][0]["id"] == "managed_thing"
        assert recovered["targets"][0]["id"] == "target"
        assert recovered["targets"][0]["scope"]["kind"] == "camera"
        assert recovered["targets"][0]["scope"]["excluded_camera_ids"] == []


def test_catalog_tracks_service_operator_and_configuration_revisions(tmp_path, legacy_automatic, monkeypatch):
    with _create_client(tmp_path, monkeypatch) as client:
        _setup_owner(client)
        controller = client.app.state.automatic
        name = "automatic.catalog.fixture"
        controller.services.register(name, lambda: [capability(id="")])
        assert client.get("/api/automatic").json()["provider_errors"] == [name]
        calls = []

        def catalog():
            calls.append("read")
            return [capability(operators=["test.registered_later"])]

        controller.services.register(name, catalog)

        def entry():
            snapshot = client.get("/api/automatic").json()
            assert snapshot["provider_errors"] == []
            return next(item for item in snapshot["catalog"] if item["id"] == "fixture.activity")

        assert entry()["missing_operators"] == ["test.registered_later"]
        client.portal.call(client.app.state.pipelines_orchestrator._reconcile)
        assert not entry()["available"] and len(calls) == 1
        controller.operators.register_operator(
            operator_id="test.registered_later",
            inputs=[],
            outputs=[],
            runtime_factory=lambda *_: None,
        )
        assert entry()["available"] and len(calls) == 2
        config = client.portal.call(controller.store.get_config)
        client.portal.call(
            partial(controller.store.rename_composition, config.compositions[0].id, name="Changed")
        )
        assert entry()["available"] and len(calls) == 3
