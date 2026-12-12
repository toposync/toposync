from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from toposync.runtime.config_store import (
    ConfigStore, Pipeline, PipelineAlreadyExistsError, PipelineValidationError, UserDataPaths,
)


def _create_store(tmp_path: Path) -> ConfigStore:
    data_dir = tmp_path / "data"
    paths = UserDataPaths(
        data_dir=data_dir,
        config_path=data_dir / "config.json",
        files_dir=data_dir / "files",
    )
    return ConfigStore(paths=paths)


def _graph(
    *,
    uid: str = "graph",
    nodes: list[dict] | None = None,
    edges: list[dict] | None = None,
) -> dict:
    converted_nodes = [
        {"uid": str(node.get("uid") or node.get("id")), **node}
        for node in (nodes or [])
    ]
    converted_edges = []
    for index, edge in enumerate(edges or []):
        source = edge.get("from") or {}
        target = edge.get("to") or {}
        converted = {
            "uid": str(
                edge.get("uid")
                or f"{source.get('node', 'source')}.{source.get('port', 'out')}->{target.get('node', 'target')}.{target.get('port', 'in')}"
            ),
            "from": source,
            "to": target,
            "queue": {
                "max_items": int(edge.get("maxsize") or 1),
                "drop_policy": str(edge.get("drop_policy") or "latest_only"),
            },
        }
        converted_edges.append(converted)
    return {
        "schema_version": 2,
        "uid": uid,
        "revision": 1,
        "nodes": converted_nodes,
        "edges": converted_edges,
        "limits": {},
        "layout": {},
        "meta": {},
    }


def _external_append_pipeline(config_path: Path, name: str) -> None:
    raw = json.loads(config_path.read_text(encoding="utf-8"))
    raw.setdefault("pipelines", [])
    raw["pipelines"].append(
        {
            "name": name,
            "enabled": True,
            "processing_server_id": "local",
            "editor_mode": "json",
            "python_source": "",
            "graph": _graph(uid=name),
        }
    )
    config_path.write_text(
        json.dumps(raw, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


@pytest.mark.parametrize("operation", ["create", "replace", "save_config"])
def test_activation_validation_is_atomic_and_allows_disabled_writes(tmp_path, operation):
    async def run():
        store = _create_store(tmp_path)
        draft = Pipeline(name="draft", enabled=False, graph=_graph())
        await store.create_pipeline(draft)
        await store.create_pipeline(draft.model_copy(update={"name": "legacy", "enabled": True}))
        calls = []

        async def reject(pipeline, config):
            calls.append(pipeline.name)
            config.pipelines.clear()
            raise PipelineValidationError("Model is unavailable")

        store.register_pipeline_activation_validator(reject)
        before = store.paths.config_path.read_bytes()
        enabled = draft.model_copy(update={"enabled": True})
        with pytest.raises(PipelineValidationError, match="Model is unavailable"):
            if operation == "create":
                await store.create_pipeline(enabled.model_copy(update={"name": "new"}))
            elif operation == "replace":
                await store.replace_pipeline(draft.name, enabled, expected_pipeline=draft)
            else:
                config = (await store.get_config()).model_copy(update={"pipelines": [enabled]})
                await store.save_config(config)
        assert len(calls) == 1
        assert store.paths.config_path.read_bytes() == before
        assert await store.get_pipeline("draft") == draft
        await store.create_pipeline(draft.model_copy(update={"name": "another"}))
        await store.replace_pipeline("draft", draft)
        await store.save_config(await store.get_config())
        assert len(calls) == 1, "Disabled writes must never invoke activation preflight"

    asyncio.run(run())


@pytest.mark.parametrize("external_edit", [False, True])
def test_activation_validation_preserves_concurrent_changes(tmp_path, external_edit):
    async def run():
        store = _create_store(tmp_path)
        draft = Pipeline(name="draft", enabled=False, graph=_graph())
        await store.create_pipeline(draft)
        entered, finish = asyncio.Event(), asyncio.Event()

        async def validate(_pipeline, _config):
            entered.set()
            await finish.wait()

        store.register_pipeline_activation_validator(validate)
        pending = asyncio.create_task(store.replace_pipeline(
            "draft", draft.model_copy(update={"enabled": True}), expected_pipeline=draft
        ))
        await entered.wait()
        if external_edit:
            _external_append_pipeline(store.paths.config_path, "concurrent")
        else:
            # A second writer must not be blocked by a remote preflight in progress.
            await asyncio.wait_for(store.create_pipeline(
                draft.model_copy(update={"name": "concurrent"})
            ), timeout=1)
        finish.set()
        with pytest.raises(PipelineAlreadyExistsError, match="Configuration changed"):
            await pending
        assert await store.get_pipeline("draft") == draft
        assert await store.get_pipeline("concurrent") is not None

    asyncio.run(run())


def test_config_store_reloads_after_external_config_json_change(tmp_path: Path) -> None:
    store = _create_store(tmp_path)
    asyncio.run(store.create_pipeline(Pipeline(name="p1", graph=_graph(uid="p1"))))

    _external_append_pipeline(store.paths.config_path, "p2")

    pipelines = asyncio.run(store.list_pipelines())
    names = {p.name for p in pipelines}
    assert names == {"p1", "p2"}


def test_config_store_write_does_not_clobber_external_pipeline_changes(tmp_path: Path) -> None:
    store = _create_store(tmp_path)
    asyncio.run(store.create_pipeline(Pipeline(name="p1", graph=_graph(uid="p1"))))

    _external_append_pipeline(store.paths.config_path, "p2")

    asyncio.run(store.patch_extension_settings("ext.test", {"foo": "bar"}))

    saved = json.loads(store.paths.config_path.read_text(encoding="utf-8"))
    names = {item.get("name") for item in saved.get("pipelines") or []}
    assert names == {"p1", "p2"}


def test_config_store_preserves_tracking_graph_without_identity_migration(tmp_path: Path) -> None:
    store = _create_store(tmp_path)
    store.paths.data_dir.mkdir(parents=True, exist_ok=True)
    store.paths.config_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "pipelines": [
                    {
                        "name": "legacy_tracking",
                        "enabled": True,
                        "processing_server_id": "local",
                        "editor_mode": "json",
                        "python_source": "",
                        "graph": _graph(
                            uid="legacy_tracking",
                            nodes=[
                                {"id": "source", "operator": "camera.source", "config": {}},
                                {
                                    "id": "track",
                                    "operator": "vision.track",
                                    "config": {
                                        "emit_mode": "events",
                                        "close_after_seconds": 5,
                                        "default_interval_seconds": 0.25,
                                    },
                                },
                                {
                                    "id": "throttle",
                                    "operator": "core.throttle",
                                    "config": {"key_field": "payload.tracking_id"},
                                },
                                {
                                    "id": "notify",
                                    "operator": "core.notify",
                                    "config": {
                                        "dedupe_key_template": "{{tracking_id}}",
                                        "description": (
                                            "{{payload.category_summary.active_member_count}} active - {{camera_name}}"
                                        ),
                                    },
                                },
                            ],
                            edges=[
                                {"from": {"node": "source", "port": "out"}, "to": {"node": "track", "port": "in"}},
                                {
                                    "from": {"node": "track", "port": "out"},
                                    "to": {"node": "throttle", "port": "in"},
                                    "maxsize": 64,
                                    "drop_policy": "keyed_latest_only",
                                },
                                {"from": {"node": "throttle", "port": "out"}, "to": {"node": "notify", "port": "in"}},
                            ],
                        ),
                    }
                ],
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    config = asyncio.run(store.load())
    graph = config.pipelines[0].graph
    nodes = graph["nodes"]
    edges = graph["edges"]
    nodes_by_id = {node["id"]: node for node in nodes}

    assert nodes_by_id["track"]["config"]["emit_mode"] == "events"
    assert not any(node["operator"] == "vision.event_assembler" for node in nodes)
    assert nodes_by_id["throttle"]["config"]["key_field"] == "payload.tracking_id"
    assert nodes_by_id["notify"]["config"]["dedupe_key_template"] == "{{tracking_id}}"
    assert (
        nodes_by_id["notify"]["config"]["description"]
        == "{{payload.category_summary.active_member_count}} active - {{camera_name}}"
    )
    assert any(edge["from"]["node"] == "track" and edge["to"]["node"] == "throttle" for edge in edges)


def test_config_store_preserves_existing_event_assembler_and_edges(
    tmp_path: Path,
) -> None:
    store = _create_store(tmp_path)
    store.paths.data_dir.mkdir(parents=True, exist_ok=True)
    store.paths.config_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "pipelines": [
                    {
                        "name": "partially_migrated_tracking",
                        "graph": _graph(
                            uid="partially_migrated_tracking",
                            nodes=[
                                {
                                    "id": "track",
                                    "operator": "vision.track",
                                    "config": {"emit_mode": "events"},
                                },
                                {
                                    "id": "event",
                                    "operator": "vision.event_assembler",
                                    "config": {"max_gap_seconds": 5.0},
                                },
                                {"id": "store", "operator": "core.store_images", "config": {}},
                            ],
                            edges=[
                                {"from": {"node": "track", "port": "out"}, "to": {"node": "event", "port": "in"}},
                                {"from": {"node": "event", "port": "out"}, "to": {"node": "store", "port": "in"}},
                            ],
                        ),
                    }
                ],
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    config = asyncio.run(store.load())
    graph = config.pipelines[0].graph
    nodes = graph["nodes"]
    edges = graph["edges"]
    nodes_by_id = {node["id"]: node for node in nodes}

    assert nodes_by_id["track"]["config"]["emit_mode"] == "events"
    assert any(node["operator"] == "vision.event_assembler" for node in nodes)
    assert any(edge["from"]["node"] == "track" and edge["to"]["node"] == "event" for edge in edges)
    assert any(edge["from"]["node"] == "event" and edge["to"]["node"] == "store" for edge in edges)


def test_config_store_does_not_add_group_events_stationary_setting(
    tmp_path: Path,
) -> None:
    store = _create_store(tmp_path)
    store.paths.data_dir.mkdir(parents=True, exist_ok=True)
    store.paths.config_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "pipelines": [
                    {
                        "name": "presence_area_without_stationary_members",
                        "graph": _graph(
                            uid="presence_area_without_stationary_members",
                            nodes=[
                                {"id": "track", "operator": "vision.track", "config": {}},
                                {
                                    "id": "velocity",
                                    "operator": "camera.velocity_estimation",
                                    "config": {"filter_mode": "annotate"},
                                },
                                {
                                    "id": "group",
                                    "operator": "vision.group_events",
                                    "config": {
                                        "mode": "proximity",
                                        "categories": ["person", "dog", "cat"],
                                    },
                                },
                                {"id": "notify", "operator": "core.notify", "config": {}},
                            ],
                            edges=[
                                {"from": {"node": "track", "port": "out"}, "to": {"node": "velocity", "port": "in"}},
                                {"from": {"node": "velocity", "port": "out"}, "to": {"node": "group", "port": "in"}},
                                {"from": {"node": "group", "port": "out"}, "to": {"node": "notify", "port": "in"}},
                            ],
                        ),
                    }
                ],
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    config = asyncio.run(store.load())
    nodes = config.pipelines[0].graph["nodes"]
    nodes_by_id = {node["id"]: node for node in nodes}

    assert "include_stationary_members" not in nodes_by_id["group"]["config"]


def test_config_store_preserves_explicit_group_events_stationary_setting(
    tmp_path: Path,
) -> None:
    store = _create_store(tmp_path)
    store.paths.data_dir.mkdir(parents=True, exist_ok=True)
    store.paths.config_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "pipelines": [
                    {
                        "name": "explicit_stationary_setting",
                        "graph": _graph(
                            uid="explicit_stationary_setting",
                            nodes=[
                                {"id": "velocity", "operator": "camera.velocity_estimation", "config": {}},
                                {
                                    "id": "group",
                                    "operator": "vision.group_events",
                                    "config": {
                                        "mode": "proximity",
                                        "include_stationary_members": False,
                                    },
                                },
                            ],
                            edges=[
                                {"from": {"node": "velocity", "port": "out"}, "to": {"node": "group", "port": "in"}},
                            ],
                        ),
                    }
                ],
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    config = asyncio.run(store.load())
    nodes = config.pipelines[0].graph["nodes"]
    nodes_by_id = {node["id"]: node for node in nodes}

    assert nodes_by_id["group"]["config"]["include_stationary_members"] is False


def test_runtime_consumers_share_resident_snapshot_and_see_committed_writes(tmp_path, monkeypatch):
    async def run():
        store = _create_store(tmp_path)
        initial = await store.get_config()
        probes = 0
        original = store.load

        async def count_probe():
            nonlocal probes
            probes += 1
            return await original()

        monkeypatch.setattr(store, "load", count_probe)
        samples = await asyncio.gather(*(store.get_runtime_snapshot() for _ in range(64)))
        assert all(item is initial for item in samples)
        assert probes == 1
        await store.create_pipeline(Pipeline(name="new", enabled=False, graph=_graph()))
        probes_before = probes
        current = await store.get_runtime_snapshot()
        assert current is not initial and current.pipelines[-1].name == "new" and probes == probes_before
        _external_append_pipeline(store.paths.config_path, "external")
        assert await store.get_runtime_snapshot() is current
        monkeypatch.setattr(store, "_runtime_next_probe", 0)
        assert (await store.get_runtime_snapshot()).pipelines[-1].name == "external"

    asyncio.run(run())
