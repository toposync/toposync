"""Offline migration uses real destination operators and entirely synthetic inventories."""

import copy
import json
import stat

import pytest

from scripts.migrate_camera_operators import (
    FRIGATE,
    HOME_ASSISTANT,
    MigrationError,
    build_registry,
    main,
    migrate,
)
from toposync.runtime.pipelines.python_dsl import compile_python_source_to_graph
from toposync.runtime.pipelines.templates import build_pipeline_graph_v2


@pytest.fixture(scope="module")
def registry():
    return build_registry()


def _pipeline(gate="frigate.motion_gate", *, enabled=True):
    camera = {"camera_id": "alpha", "source_id": "video"}
    steps = [
        ("gate", gate, camera.copy() if gate == "frigate.motion_gate" else {"camera_id": "alpha"}),
        ("camera", "camera.source", camera),
        ("detect", "vision.detect", {"emit_mode": "annotate"}),
        ("size", "frigate.filter_size", {"min_long_px": 50, "min_short_px": 12}),
        ("track", "vision.track", {}),
        ("activity", "vision.activity_evidence", {}),
        ("reference", "frigate.recording_reference", {}),
        ("record", "core.record_occurrence", {}),
    ]
    graph = build_pipeline_graph_v2(
        graph_uid="example",
        nodes=[{"id": key, "operator": name, "config": config} for key, name, config in steps],
        edges=[
            {
                "from": {"node": a[0], "port": "out"},
                "to": {"node": b[0], "port": "gate" if a[0] == "gate" else "in"},
            }
            for a, b in zip(steps, steps[1:])
        ],
        layout={"positions": {"gate": [40, 10]}},
    )
    return {"graph": graph, "name": "example", "enabled": enabled}


def _settings():
    return {
        "extensions": {
            FRIGATE: {
                "connections": [{"id": "local", "mqtt_host": "broker.invalid"}],
                "bindings": [
                    {
                        "camera_id": "alpha",
                        "source_id": "video",
                        "connection_id": "local",
                        "frigate_camera_id": "channel",
                    }
                ],
            },
            HOME_ASSISTANT: {"servers": [{"id": "hub", "apiKey": "private-example"}]},
            "com.toposync.cameras": {
                "devices": [
                    {
                        "id": "alpha",
                        "sources": [{"id": "video", "kind": "video", "is_default": True}],
                    }
                ]
            },
        }
    }


def _inventory():
    return {
        "camera_event_bindings": [
            {
                "id": "binding",
                "camera_id": "alpha",
                "source_id": "video",
                "server_id": "hub",
                "sensors": [
                    {"kind": kind, "entity_id": f"binary_sensor.{kind}"}
                    for kind in ("motion", "person", "pet")
                ],
            }
        ]
    }


def test_original_motion_filter_and_recording_are_migrated_once(registry):
    original = {"settings": _settings(), "pipelines": [_pipeline(enabled=False)]}
    before = copy.deepcopy(original)
    updated, count = migrate(original, {"motion_profile": "original"}, registry=registry)
    assert original == before
    assert count == 3
    [converted] = updated["pipelines"]
    nodes = converted["graph"]["nodes"]
    assert nodes[0]["operator"] == "camera.event_gate"
    assert nodes[0]["config"] == {
        "provider_id": FRIGATE,
        "camera_id": "alpha",
        "source_id": "video",
        "signals": ["motion"],
        "binding_id": "",
        "fail_open": True,
        "hold_seconds": 0,
        "poll_interval_ms": 250,
        "match": "any",
    }
    assert nodes[3]["operator"] == "vision.filter_size"
    assert nodes[3]["config"] == {"min_long_px": 50, "min_short_px": 12}
    assert nodes[6]["operator"] == "camera.recording_reference"
    assert nodes[6]["config"] == {"provider_id": FRIGATE, "binding_id": ""}
    assert nodes[7]["operator"] == "core.record_occurrence"
    assert converted["enabled"] is False
    assert converted["graph"]["layout"] == before["pipelines"][0]["graph"]["layout"]
    assert converted["graph"]["edges"] == before["pipelines"][0]["graph"]["edges"]
    assert updated["settings"] == original["settings"]
    assert migrate(updated, registry=registry) == (updated, 0)


@pytest.mark.parametrize("mode", ["bootstrap", "recording", "intensity"])
def test_residential_motion_keeps_segment_policy_on_binding_only(registry, mode):
    pytest.importorskip("toposync_ext_frigate.segments")
    source = {"settings": _settings(), "pipelines": [_pipeline()]}
    policy = {"mode": mode, "poll_seconds": 4, "max_age_seconds": 25}
    if mode == "intensity":
        policy.update(intensity_per_second=3.5, pulse_seconds=8, minimum_interval_seconds=18)
    settings = {
        "motion_profile": "residential",
        "segment_policies": [
            {"camera_id": "alpha", "source_id": "video", "segment_policy": policy}
        ],
    }
    updated, count = migrate(source, settings, registry=registry)
    assert count == 3
    gate = updated["pipelines"][0]["graph"]["nodes"][0]["config"]
    assert gate["fail_open"] is False and "segment_policy" not in gate
    [binding] = updated["settings"]["extensions"][FRIGATE]["bindings"]
    assert policy.items() <= binding["segment_policy"].items()
    assert migrate(updated, settings, registry=registry) == (updated, 0)


@pytest.mark.parametrize(
    ("name", "signals", "hold"),
    [
        ("frigate.tapo_motion_gate", ["motion"], 5),
        ("frigate.tapo_subject_gate", ["person", "pet"], 3),
    ],
)
def test_binary_sensor_references_are_private_and_bound_to_video(registry, name, signals, hold):
    source = {"settings": _settings(), "pipelines": [_pipeline(name)]}
    del source["pipelines"][0]["graph"]["nodes"][1]["config"]["source_id"]
    updated, _ = migrate(source, _inventory(), registry=registry)
    gate, camera = updated["pipelines"][0]["graph"]["nodes"][:2]
    assert camera["config"]["source_id"] == gate["config"]["source_id"] == "video"
    assert gate["config"]["hold_seconds"] == hold
    assert gate["config"]["signals"] == signals
    assert gate["config"]["provider_id"] == HOME_ASSISTANT
    assert gate["config"]["binding_id"] == "binding"
    assert not gate["config"]["fail_open"]
    assert gate["config"]["poll_interval_ms"] == 1000
    assert "binary_sensor." not in json.dumps(updated["pipelines"])
    [binding] = updated["settings"]["extensions"][HOME_ASSISTANT]["camera_event_bindings"]
    assert binding["active_max_age_seconds"] == 300
    assert binding["server_id"] == "hub"


def test_ambiguous_missing_or_conflicting_bindings_fail_without_partial_changes(registry):
    approved = _inventory()
    for inventory in ({}, {"motion_profile": "residential"}):
        with pytest.raises(MigrationError, match=r"pipelines\[0\].*nodes\[0\]"):
            migrate(_pipeline(), inventory, registry=registry)
    source = {"settings": _settings(), "pipelines": [_pipeline("frigate.tapo_subject_gate")]}
    for invalid in (
        {},
        {
            "camera_event_bindings": [
                *approved["camera_event_bindings"],
                dict(approved["camera_event_bindings"][0], id="another"),
            ]
        },
    ):
        with pytest.raises(MigrationError, match="sensores"):
            migrate(source, invalid, registry=registry)
    original = copy.deepcopy(source)
    source["pipelines"][0]["graph"]["nodes"][1]["config"]["camera_id"] = "other"
    with pytest.raises(MigrationError, match="divergente"):
        migrate(source, approved, registry=registry)
    current = original["settings"]["extensions"][HOME_ASSISTANT]
    current["camera_event_bindings"] = [
        dict(approved["camera_event_bindings"][0], source_id="other")
    ]
    with pytest.raises(MigrationError, match="já utilizado"):
        migrate(original, approved, registry=registry)


def test_unsupported_or_managed_nodes_fail_with_location(registry):
    inventory = {"motion_profile": "original"}
    for change, failure in (
        (lambda graph: graph.update(meta={"automatic": {"intent_id": "derived"}}), "intenção"),
        (
            lambda graph: graph["nodes"][1]["config"].update(rule="payload.frigate.motion"),
            "expressão",
        ),
        (lambda graph: graph["nodes"][3]["config"].update(min_long_px=False), "inválido"),
        (lambda graph: graph["nodes"][3].update(operator="frigate.unknown"), "desconhecido"),
        (lambda graph: graph["nodes"][4].update(operator="missing.transform"), "compilação"),
    ):
        pipeline = _pipeline()
        change(pipeline["graph"])
        with pytest.raises(MigrationError, match=failure):
            migrate([pipeline], inventory, registry=registry)


def _python_pipeline(registry):
    source = (
        "# medição em píxeis\n"
        'PIPELINE = (camera.source(_id="camera", camera_id="alpha", source_id="video")\n'
        '    | vision.detect(_id="detect", emit_mode="annotate")\n'
        '    | op("vision.filter_size", _id="size", min_long_px=60)\n'
        '    | vision.track(_id="track"))\n'
    )
    graph = compile_python_source_to_graph(
        python_source=source, pipeline_name="demo", registry=registry
    )
    next(n for n in graph["nodes"] if n["id"] == "size")["operator"] = "frigate.filter_size"
    return {
        "name": "demo",
        "graph": graph,
        "editor_mode": "python",
        "python_source": source.replace("vision.filter_size", "frigate.filter_size"),
    }


def test_static_python_is_recompiled_and_dynamic_code_never_runs(registry, monkeypatch):
    pipeline = _python_pipeline(registry)
    updated, count = migrate(pipeline, registry=registry)
    assert count == 1
    assert "vision.filter_size(" in updated["python_source"]
    assert updated["python_source"].startswith("# medição")
    assert updated["graph"]["edges"] == pipeline["graph"]["edges"]
    assert migrate(updated, registry=registry) == (updated, 0)
    import scripts.camera_migration.python_source as dsl

    monkeypatch.setattr(
        dsl, "compile_python_source_to_graph", lambda **kwargs: pytest.fail("executed")
    )
    for statement in ("import os", "PIPELINE = op(variable)", "while True: pass"):
        blocked = {**pipeline, "python_source": statement + "\n" + pipeline["python_source"]}
        with pytest.raises(MigrationError, match="linha 1"):
            migrate(blocked, registry=registry)


def test_cli_is_private_dry_by_default_and_never_overwrites(tmp_path, capsys):
    source = tmp_path / "input.json"
    target = tmp_path / "candidate.json"
    inventory = tmp_path / "inventory.json"
    source.write_text(json.dumps({"settings": _settings(), "pipelines": [_pipeline()]}))
    inventory.write_text(json.dumps({"motion_profile": "original"}))
    original = source.read_bytes()
    args = [str(source), "--inventory", str(inventory)]
    assert main(args) == 0 and not target.exists()
    assert main([*args, "--output", str(target)]) == 0
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert (
        json.loads(target.read_text())["pipelines"][0]["graph"]["nodes"][0]["operator"]
        == "camera.event_gate"
    )
    assert main([*args, "--output", str(source)]) == 1
    assert source.read_bytes() == original
    assert "private-example" not in str(capsys.readouterr())


def test_template_preserves_direct_protocol_and_canonicalizes_converted_nodes(registry):
    graph = _pipeline("camera.onvif_state_gate")["graph"]
    direct = graph["nodes"][0]
    direct["config"].update(fail_open=False, hold_seconds=5, poll_interval_ms=250)
    size = graph["nodes"][3]
    size["operator_id"] = size.pop("operator")
    candidate, count = migrate(graph, registry=registry)
    assert count == 2
    assert candidate["nodes"][0] == direct
    assert candidate["nodes"][3]["operator"] == "vision.filter_size"
    assert "operator_id" not in candidate["nodes"][3]


def test_incompatible_signal_expression_and_remote_execution_are_blocked(registry):
    source = _pipeline("frigate.tapo_motion_gate")
    source["graph"]["nodes"][2]["config"]["expression"] = "metadata.onvif_gate_open"
    with pytest.raises(MigrationError, match="expressão"):
        migrate(source, _inventory(), registry=registry)
    source = _pipeline()
    source["processing_server_id"] = "remote"
    with pytest.raises(MigrationError, match="local"):
        migrate(source, {"motion_profile": "original"}, registry=registry)


def test_static_python_preserves_explicit_gate_port_and_queue(registry):
    gate = 'camera.event_gate(_id="control", camera_id="alpha", source_id="video")'
    source = (
        f'PIPELINE = {gate} | camera.source(_id="camera", camera_id="alpha", source_id="video", '
        '_input_port="gate", _maxsize=3)\n'
    )
    graph = compile_python_source_to_graph(
        python_source=source, pipeline_name="demo", registry=registry
    )
    control = next(node for node in graph["nodes"] if node["id"] == "control")
    control["operator"] = "frigate.motion_gate"
    control["config"] = {"camera_id": "alpha", "source_id": "video"}
    pipeline = {
        "name": "demo",
        "graph": graph,
        "editor_mode": "python",
        "python_source": source.replace("camera.event_gate", "frigate.motion_gate"),
    }
    result, count = migrate(pipeline, {"motion_profile": "original"}, registry=registry)
    assert count == 1
    assert graph["edges"] == result["graph"]["edges"]
    assert "camera.event_gate(" in result["python_source"]
    assert "fail_open=True" in result["python_source"]
    assert migrate(result, registry=registry) == (result, 0)
    graph["edges"][0]["queue"]["max_items"] = 1
    with pytest.raises(MigrationError, match="difere"):
        migrate(pipeline, {"motion_profile": "original"}, registry=registry)


def test_cli_refuses_duplicate_keys_or_partial_writes(tmp_path, capsys):
    source = tmp_path / "input.json"
    target = tmp_path / "output.json"
    source.write_text('{"pipelines":[],"pipelines":[]}')
    assert main([str(source), "--output", str(target)]) == 1
    assert "duplicada" in capsys.readouterr().err
    assert not target.exists()
