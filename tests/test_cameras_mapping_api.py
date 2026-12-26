from __future__ import annotations

from importlib.metadata import EntryPoint
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from toposync.app import create_app
from toposync.runtime.config_store import (
    AppConfig,
    AppSettings,
    Composition,
    CompositionElement,
    Pipeline,
    Vector3,
)
from toposync.runtime.pipelines import OperatorRegistry, PipelineGraphCompiler
from toposync.runtime.pipelines.recommendations import PipelineAlert, analyze_compiled_pipeline
import toposync.extensions.manager as ext_manager_mod
from toposync_ext_cameras.pipelines.operators import register_camera_pipeline_operators


def _create_client_with_cameras(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("TOPOSYNC_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("TOPOSYNC_NO_FRONTEND", "1")
    monkeypatch.setenv("TOPOSYNC_AUTH_MODE", "bypass")

    def _eps(_group: str):
        return [
            EntryPoint(
                name="cameras",
                value="toposync_ext_cameras.plugin:CamerasExtension",
                group="toposync.extensions",
            ),
        ]

    monkeypatch.setattr(ext_manager_mod, "_iter_entry_points", _eps)
    return TestClient(create_app())


def _valid_control_points() -> list[dict[str, object]]:
    return [
        {"id": "A", "image": {"x": 0.0, "y": 0.0}, "world": {"x": 0.0, "z": 0.0}},
        {"id": "B", "image": {"x": 1.0, "y": 0.0}, "world": {"x": 10.0, "z": 0.0}},
        {"id": "C", "image": {"x": 1.0, "y": 1.0}, "world": {"x": 10.0, "z": 10.0}},
        {"id": "D", "image": {"x": 0.0, "y": 1.0}, "world": {"x": 0.0, "z": 10.0}},
    ]


def _valid_calibrated_views() -> list[dict[str, object]]:
    return [
        {
            "id": "main",
            "label": "Vista principal",
            "pose_reference": None,
            "stream_scope": {"compatible_roles": ["main", "sub"], "compatible_source_ids": []},
            "projection_model": {
                "type": "image_quad_on_world",
                "image_region": {
                    "top_left": {"x": 0.0, "y": 0.0},
                    "bottom_right": {"x": 1.0, "y": 1.0},
                },
                "world_quad": {
                    "top_left": {"x": 0.0, "z": 0.0},
                    "top_right": {"x": 10.0, "z": 0.0},
                    "bottom_right": {"x": 10.0, "z": 10.0},
                    "bottom_left": {"x": 0.0, "z": 10.0},
                },
                "refinement": None,
            },
            "projection_quality": {"status": "ready", "estimated": False, "note": None},
        }
    ]


def _valid_ray_ground_view() -> dict[str, object]:
    points = [(0.1, 0.1), (0.9, 0.1), (0.9, 0.9), (0.1, 0.9), (0.5, 0.1), (0.5, 0.9)]
    return {
        "id": "wide",
        "label": "Wide",
        "stream_scope": {
            "physical_view_id": "wide",
            "compatible_source_ids": ["wide_main"],
            "compatible_roles": ["main"],
        },
        "projection_model": {
            "type": "camera_ray_ground_v2",
            "source_geometry": {"width": 1920, "height": 1080},
            "lens": {"type": "identity_rectilinear_v1"},
            "correspondences": [
                {
                    "id": f"p{index}",
                    "role": "fit",
                    "image": {"x": u, "y": v},
                    "world": {"x": u * 10.0, "z": v * 10.0},
                }
                for index, (u, v) in enumerate(points, start=1)
            ]
            + [
                {"id": "c1", "role": "check", "image": {"x": 0.3, "y": 0.3}, "world": {"x": 3.0, "z": 3.0}},
                {"id": "c2", "role": "check", "image": {"x": 0.7, "y": 0.7}, "world": {"x": 7.0, "z": 7.0}},
            ],
        },
        "projection_quality": {"status": "incomplete", "estimated": False},
    }


def _camera_composition(
    *,
    camera_id: str = "cam1",
    composition_id: str = "yard",
    control_points: list[dict[str, object]] | None = None,
    calibrated_views: list[dict[str, object]] | None = None,
) -> Composition:
    return Composition(
        id=composition_id,
        name=composition_id.title(),
        elements=[
            CompositionElement(
                id=f"{camera_id}-element",
                type="com.toposync.cameras.camera",
                name=f"Camera {camera_id}",
                position=Vector3(),
                rotation=Vector3(),
                props={
                    "camera_id": camera_id,
                    **(
                        {"calibrated_views": calibrated_views}
                        if calibrated_views is not None
                        else {
                            "control_point_sets": [
                                {
                                    "id": "main",
                                    "label": "Main",
                                    "control_points": control_points
                                    if control_points is not None
                                    else _valid_control_points(),
                                }
                            ]
                        }
                    ),
                },
            )
        ],
    )


def _camera_mapping_alerts(
    *,
    mapping_config: dict[str, object] | None = None,
    compositions: list[Composition] | None = None,
) -> list[PipelineAlert]:
    registry = OperatorRegistry()
    register_camera_pipeline_operators(registry)
    pipeline = Pipeline(
        name="mapping_diagnostics",
        graph={
            "schema_version": 2,
            "uid": "graph_mapping_diagnostics",
            "revision": 1,
            "nodes": [
                {
                    "uid": "node_source",
                    "id": "source",
                    "operator": "camera.source",
                    "config": {"camera_id": "cam1"},
                },
                {
                    "uid": "node_map",
                    "id": "map",
                    "operator": "camera.camera_mapping",
                    "config": dict(mapping_config or {}),
                },
            ],
            "edges": [
                {
                    "uid": "edge_source_map",
                    "from": {"node": "source", "port": "out"},
                    "to": {"node": "map", "port": "in"},
                    "traffic": {"modality": "video.frame", "semantic_class": "frame"},
                    "queue": {"max_items": 1, "drop_policy": "latest_only"},
                }
            ],
        },
    )
    compiled = PipelineGraphCompiler(registry).compile_pipeline(pipeline)
    return analyze_compiled_pipeline(
        pipeline=compiled,
        registry=registry,
        context={"compositions": [item.model_dump(mode="json") for item in (compositions or [])]},
    )


def _camera_mapping_alert_codes(alerts: list[PipelineAlert]) -> set[str]:
    return {alert.code for alert in alerts if alert.code.startswith("camera_mapping_")}


def test_projection_map_accepts_calibrated_view_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _create_client_with_cameras(tmp_path, monkeypatch) as client:
        res = client.post(
            "/api/cameras/projection/map",
            json={
                "calibrated_view": _valid_calibrated_views()[0],
                "query": {"kind": "image", "x": 0.5, "y": 0.5},
            },
        )

        assert res.status_code == 200, res.text
        body = res.json()
        assert body["world"]["x"] == pytest.approx(5.0, abs=1e-6)
        assert body["world"]["z"] == pytest.approx(5.0, abs=1e-6)
        assert body["quality"]["number_of_points"] == 4


def test_projection_solve_accepts_only_the_bounded_ground_plane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _create_client_with_cameras(tmp_path, monkeypatch) as client:
        ready = client.post(
            "/api/cameras/projection/solve",
            json={"calibrated_view": _valid_ray_ground_view()},
        )
        incomplete = _valid_ray_ground_view()
        projection = incomplete["projection_model"]
        assert isinstance(projection, dict)
        projection["correspondences"] = projection["correspondences"][:-1]
        rejected = client.post(
            "/api/cameras/projection/solve",
            json={"calibrated_view": incomplete},
        )

    assert ready.status_code == 200, ready.text
    assert ready.json()["accepted"] is True
    assert len(ready.json()["valid_image_polygon"]) >= 3
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["accepted"] is False


def test_projection_solve_accepts_only_quarter_turn_presentation_rotation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _create_client_with_cameras(tmp_path, monkeypatch) as client:
        rotated = _valid_ray_ground_view()
        rotated["editor_view_rotation_degrees"] = 90
        accepted = client.post(
            "/api/cameras/projection/solve",
            json={"calibrated_view": rotated},
        )
        rotated["editor_view_rotation_degrees"] = 45
        rejected = client.post(
            "/api/cameras/projection/solve",
            json={"calibrated_view": rotated},
        )

    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["accepted"] is True
    assert rejected.status_code == 422, rejected.text


def test_projection_map_applies_calibrated_view_refinement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    view = _valid_calibrated_views()[0]
    projection_model = view["projection_model"]
    assert isinstance(projection_model, dict)
    projection_model["refinement"] = {
        "model": "local_rbf_v1",
        "points": [
            {
                "id": "center",
                "image": {"x": 0.5, "y": 0.5},
                "world": {"x": 7.0, "z": 3.0},
            }
        ],
    }

    with _create_client_with_cameras(tmp_path, monkeypatch) as client:
        center_res = client.post(
            "/api/cameras/projection/map",
            json={"calibrated_view": view, "query": {"kind": "image", "x": 0.5, "y": 0.5}},
        )
        corner_res = client.post(
            "/api/cameras/projection/map",
            json={"calibrated_view": view, "query": {"kind": "image", "x": 0.0, "y": 0.0}},
        )

    assert center_res.status_code == 200, center_res.text
    assert corner_res.status_code == 200, corner_res.text
    assert center_res.json()["world"]["x"] == pytest.approx(7.0, abs=1e-6)
    assert center_res.json()["world"]["z"] == pytest.approx(3.0, abs=1e-6)
    assert corner_res.json()["world"]["x"] == pytest.approx(0.0, abs=1e-6)
    assert corner_res.json()["world"]["z"] == pytest.approx(0.0, abs=1e-6)


def test_camera_mapping_diagnostics_reports_camera_without_composition() -> None:
    alerts = _camera_mapping_alerts(compositions=[])

    assert "camera_mapping_camera_not_in_composition" in _camera_mapping_alert_codes(alerts)
    assert any(
        alert.severity == "error" and alert.node_id == "map"
        for alert in alerts
        if alert.code == "camera_mapping_camera_not_in_composition"
    )


def test_camera_mapping_diagnostics_reports_missing_control_points() -> None:
    alerts = _camera_mapping_alerts(
        compositions=[_camera_composition(control_points=_valid_control_points()[:3])]
    )

    assert _camera_mapping_alert_codes(alerts) == {"camera_mapping_control_points_missing"}


def test_camera_mapping_diagnostics_accepts_calibrated_composition() -> None:
    alerts = _camera_mapping_alerts(
        compositions=[_camera_composition(calibrated_views=_valid_calibrated_views())]
    )

    assert _camera_mapping_alert_codes(alerts) == set()


def test_camera_mapping_diagnostics_inline_calibrated_views_skip_composition_check() -> None:
    alerts = _camera_mapping_alerts(
        mapping_config={"calibrated_views": _valid_calibrated_views()}, compositions=[]
    )

    assert _camera_mapping_alert_codes(alerts) == set()


def test_camera_mapping_diagnostics_reports_unknown_composition_id() -> None:
    alerts = _camera_mapping_alerts(
        mapping_config={"composition_id": "missing"},
        compositions=[_camera_composition(composition_id="yard")],
    )

    assert _camera_mapping_alert_codes(alerts) == {"camera_mapping_composition_missing"}


def test_camera_mapping_diagnostics_reports_camera_missing_from_selected_composition() -> None:
    alerts = _camera_mapping_alerts(
        mapping_config={"composition_id": "front"},
        compositions=[
            _camera_composition(camera_id="cam2", composition_id="front"),
            _camera_composition(camera_id="cam1", composition_id="yard"),
        ],
    )

    assert _camera_mapping_alert_codes(alerts) == {"camera_mapping_camera_not_in_composition"}


def test_camera_mapping_diagnostics_inline_control_points_skip_composition_check() -> None:
    alerts = _camera_mapping_alerts(
        mapping_config={
            "control_point_sets": [
                {
                    "id": "inline",
                    "label": "Inline",
                    "control_points": _valid_control_points(),
                }
            ]
        },
        compositions=[],
    )

    assert _camera_mapping_alert_codes(alerts) == set()


def test_pipeline_compile_returns_camera_mapping_diagnostic_from_compositions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _create_client_with_cameras(tmp_path, monkeypatch) as client:
        config_store = client.app.state.config_store
        client.portal.call(
            config_store.save_config,
            AppConfig(
                compositions=[Composition(id="ground", name="Ground", elements=[])],
                active_composition_id="ground",
            ),
        )
        pipeline = Pipeline(
            name="mapping_diagnostics",
            graph={
                "schema_version": 2,
                "uid": "graph_mapping_diagnostics_api",
                "revision": 1,
                "nodes": [
                    {
                        "uid": "node_source",
                        "id": "source",
                        "operator": "camera.source",
                        "config": {"camera_id": "cam1"},
                    },
                    {
                        "uid": "node_map",
                        "id": "map",
                        "operator": "camera.camera_mapping",
                        "config": {},
                    },
                ],
                "edges": [
                    {
                        "uid": "edge_source_map",
                        "from": {"node": "source", "port": "out"},
                        "to": {"node": "map", "port": "in"},
                        "traffic": {"modality": "video.frame", "semantic_class": "frame"},
                        "queue": {"max_items": 1, "drop_policy": "latest_only"},
                    }
                ],
            },
        )

        res = client.post(
            "/api/pipelines/compile", json={"pipeline": pipeline.model_dump(mode="json")}
        )

        assert res.status_code == 200, res.text
        alerts = res.json()["alerts"]
        assert any(
            item["severity"] == "error"
            and item["code"] == "camera_mapping_camera_not_in_composition"
            and item["node_id"] == "map"
            for item in alerts
        )


def test_camera_contexts_reports_control_point_sets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _create_client_with_cameras(tmp_path, monkeypatch) as client:
        config_store = client.app.state.config_store
        client.portal.call(
            config_store.save_config,
            AppConfig(
                settings=AppSettings(
                    extensions={
                        "com.toposync.cameras": {
                            "cameras": [
                                {
                                    "id": "cam1",
                                    "name": "Camera 1",
                                    "connection_type": "rtsp",
                                    "rtsp_url": "rtsp://example.local/stream",
                                    "username": "",
                                    "password": "",
                                    "fps": 5,
                                }
                            ]
                        }
                    }
                ),
                compositions=[
                    Composition(
                        id="yard",
                        name="Yard",
                        elements=[
                            CompositionElement(
                                id="cam-element",
                                type="com.toposync.cameras.camera",
                                name="Camera 1",
                                position=Vector3(),
                                rotation=Vector3(),
                                props={
                                    "camera_id": "cam1",
                                    "control_point_sets": [
                                        {
                                            "id": "main",
                                            "label": "Vista principal",
                                            "control_points": [
                                                {
                                                    "id": "A",
                                                    "image": {"x": 0.0, "y": 0.0},
                                                    "world": {"x": 0.0, "z": 0.0},
                                                },
                                                {
                                                    "id": "B",
                                                    "image": {"x": 1.0, "y": 0.0},
                                                    "world": {"x": 10.0, "z": 0.0},
                                                },
                                                {
                                                    "id": "C",
                                                    "image": {"x": 1.0, "y": 1.0},
                                                    "world": {"x": 10.0, "z": 10.0},
                                                },
                                                {
                                                    "id": "D",
                                                    "image": {"x": 0.0, "y": 1.0},
                                                    "world": {"x": 0.0, "z": 10.0},
                                                },
                                            ],
                                        },
                                        {
                                            "id": "door",
                                            "label": "Porta",
                                            "pose_reference": {
                                                "pan": 0.1,
                                                "tilt": -0.2,
                                                "zoom": 0.3,
                                            },
                                            "control_points": [
                                                {
                                                    "id": "A",
                                                    "image": {"x": 0.1, "y": 0.1},
                                                    "world": {"x": 1.0, "z": 1.0},
                                                },
                                                {
                                                    "id": "B",
                                                    "image": {"x": 0.2, "y": 0.2},
                                                    "world": {"x": 2.0, "z": 2.0},
                                                },
                                                {
                                                    "id": "C",
                                                    "image": {"x": 0.3, "y": 0.3},
                                                    "world": {"x": 3.0, "z": 3.0},
                                                },
                                            ],
                                        },
                                    ],
                                },
                            ),
                            CompositionElement(
                                id="area-1",
                                type="com.toposync.structural.area",
                                name="Gate",
                                position=Vector3(),
                                rotation=Vector3(),
                                props={
                                    "vertices": [
                                        {"x": 0.0, "z": 0.0},
                                        {"x": 2.0, "z": 0.0},
                                        {"x": 1.0, "z": 2.0},
                                    ]
                                },
                            ),
                        ],
                    )
                ],
                active_composition_id="yard",
            ),
        )

        res = client.get("/api/cameras/cameras/cam1/contexts")
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["camera_id"] == "cam1"
        assert len(body["compositions"]) == 1
        composition = body["compositions"][0]
        assert composition["id"] == "yard"
        assert composition["camera_elements"][0]["control_points_pairs"] == 0
        assert composition["camera_elements"][0]["has_mapping"] is False
        assert composition["camera_elements"][0]["mapping"]["mapping"] == "review_required"
        assert composition["areas"][0]["id"] == "area-1"
        assert composition["areas"][0]["name"] == "Gate"
        assert composition["areas"][0]["vertices_count"] == 3
        assert composition["areas"][0]["vertices"] == [
            {"x": 0.0, "z": 0.0},
            {"x": 2.0, "z": 0.0},
            {"x": 1.0, "z": 2.0},
        ]


def test_camera_ptz_routes_forward_to_services(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _create_client_with_cameras(tmp_path, monkeypatch) as client:
        services = client.app.state.services

        async def list_presets(*, camera_id: str, camera_source_id: str | None = None):
            assert camera_id == "cam1"
            assert camera_source_id is None
            return [{"token": "home", "name": "Home", "pan": 0.1, "tilt": -0.2, "zoom": 0.3}]

        async def set_preset(
            *,
            camera_id: str,
            preset_name: str = "",
            camera_source_id: str | None = None,
            idempotency_key: str = "",
            automatic_idempotency_key: bool = False,
        ):
            assert camera_id == "cam1"
            assert camera_source_id == "source-main"
            assert preset_name == "Temporary restore"
            assert idempotency_key == "create-temporary-42"
            assert automatic_idempotency_key is False
            return {"token": "temporary-42", "name": preset_name}

        async def remove_preset(
            *, camera_id: str, preset_token: str, camera_source_id: str | None = None, expected_preset_name: str | None = None
        ):
            assert camera_id == "cam1"
            assert camera_source_id == "source-main"
            assert preset_token == "temporary-42"
            return {"ok": True}

        async def goto_preset(*, camera_id: str, preset_token: str, camera_source_id: str | None = None):
            assert camera_id == "cam1"
            assert camera_source_id is None
            assert preset_token == "home"
            return {"ok": True}

        status_calls = []
        snapshot_refreshes = []

        async def get_status(*, camera_id: str, camera_source_id: str | None = None):
            status_calls.append(camera_id)
            assert camera_id == "cam1"
            assert camera_source_id is None
            return {
                "pan": 0.1,
                "tilt": -0.2,
                "zoom": 0.3,
                "move_status": "IDLE",
                "error": "",
                "utc_time": "2026-01-01T00:00:00Z",
                "preset_token": "home",
                "preset_name": "Home",
            }

        async def acquire(**kwargs):
            assert kwargs["camera_id"] == "cam1"
            assert kwargs["camera_source_id"] is None
            assert kwargs["owner_kind"] == "manual"
            return {"lease_id": "manual-lease", "fence": 7}

        submitted: list[dict[str, object]] = []

        async def submit(**kwargs):
            assert kwargs["lease_id"] == "manual-lease"
            assert kwargs["fence"] == 7
            command = dict(kwargs["command"])
            submitted.append(command)
            receipt = {
                "ok": True,
                "command_kind": command["kind"],
                "command_elapsed_seconds": 0.12,
                "motion_epoch": 9,
                "stale_after_execution": False,
            }
            if command["kind"] == "continuous_move":
                receipt.update(
                    {
                        "transport_elapsed_seconds": 0.07,
                        "pulse_remaining_seconds": 0.73,
                        "device_timeout_s": 1.0,
                    }
                )
            return receipt

        async def control_snapshot(**kwargs):
            assert kwargs["camera_id"] == "cam1"
            snapshot_refreshes.append(kwargs["refresh_physical"])
            if kwargs["source_id"] == "source-main":
                assert kwargs["refresh_physical"] is True
                assert kwargs["include_readiness"] is False
                return {"state": "idle", "move_status": "MOVING", "motion_state": "moving", "motion_epoch": 10}
            assert kwargs["source_id"] is None
            return {
                "state": "manual_override",
                "move_status": "IDLE",
                "motion_state": "stable",
                "motion_epoch": 9,
                "last_command": {"kind": "continuous_move", "command_id": "must-not-be-exposed"},
                "geometry_safe": True,
                "active_lease": {"owner_id": "must-not-be-exposed"},
            }

        def assert_submitted_commands() -> None:
            assert submitted[0] == {"kind": "goto_preset", "preset_token": "home"}
            absolute = submitted[1]
            assert absolute["kind"] == "absolute_move"
            assert absolute["pan"] == pytest.approx(0.1)
            assert absolute["tilt"] == pytest.approx(-0.2)
            assert absolute["zoom"] == pytest.approx(0.3)
            move = submitted[2]
            assert move["kind"] == "continuous_move"
            assert move["pan"] == pytest.approx(0.5)
            assert move["tilt"] == pytest.approx(-0.5)
            assert move["zoom"] == pytest.approx(0.25)
            assert move["timeout_s"] == pytest.approx(0.8)
            assert submitted[3] == {"kind": "stop", "pan_tilt": True, "zoom": False}

        services.register("cameras.ptz.list_presets", list_presets)
        services.register("cameras.ptz.set_preset", set_preset)
        services.register("cameras.ptz.remove_preset", remove_preset)
        services.register("cameras.ptz.goto_preset", goto_preset)
        services.register("cameras.ptz.get_status", get_status)
        services.register("cameras.control.acquire", acquire)
        services.register("cameras.control.submit", submit)
        services.register("cameras.control.snapshot", control_snapshot)

        presets = client.get("/api/cameras/cameras/cam1/ptz/presets")
        assert presets.status_code == 200, presets.text
        assert presets.json()["presets"][0]["token"] == "home"

        auth_actions: list[str] = []
        original_authorize = client.app.state.auth.authorize

        def recording_authorize(**kwargs):
            auth_actions.append(str(kwargs.get("action") or ""))
            return original_authorize(**kwargs)

        monkeypatch.setattr(client.app.state.auth, "authorize", recording_authorize)

        created = client.post(
            "/api/cameras/cameras/cam1/ptz/presets",
            json={"source_id": "source-main", "name": "Temporary restore"},
            headers={"Idempotency-Key": "create-temporary-42"},
        )
        assert created.status_code == 200, created.text
        assert created.json() == {
            "token": "temporary-42",
            "name": "Temporary restore",
            "pan": None,
            "tilt": None,
            "zoom": None,
        }
        assert "core:settings:write" in auth_actions

        auth_actions.clear()
        removed = client.delete(
            "/api/cameras/cameras/cam1/ptz/presets/temporary-42",
            params={"source_id": "source-main"},
        )
        assert removed.status_code == 200, removed.text
        assert removed.json() == {"ok": True}
        assert "core:settings:write" in auth_actions

        goto = client.post("/api/cameras/cameras/cam1/ptz/goto-preset", json={"preset_token": "home"})
        assert goto.status_code == 200, goto.text
        assert goto.json()["ok"] is True

        status = client.get("/api/cameras/cameras/cam1/ptz/status")
        assert status.status_code == 200, status.text
        assert status.json()["status"]["move_status"] == "IDLE"
        assert status.json()["status"]["preset_token"] == "home"
        assert status.json()["status"]["preset_name"] == "Home"
        assert status.json().get("control") is None

        diagnostic_status = client.get(
            "/api/cameras/cameras/cam1/ptz/status?include_control=true"
        )
        assert diagnostic_status.status_code == 200, diagnostic_status.text
        assert diagnostic_status.json()["control"] == {
            "state": "manual_override",
            "move_status": "IDLE",
            "motion_state": "stable",
            "motion_epoch": 9,
            "last_command_kind": "continuous_move",
            "geometry_safe": True,
        }

        physical_reads_before = len(status_calls)
        control_status = client.get("/api/cameras/cameras/cam1/ptz/control-status")
        assert len(status_calls) == physical_reads_before
        assert snapshot_refreshes == [True, False]
        assert control_status.status_code == 200, control_status.text
        assert control_status.json() == {
            "camera_id": "cam1",
            "camera_source_id": None,
            "control": {
                "state": "manual_override",
                "move_status": "IDLE",
                "motion_state": "stable",
                "motion_epoch": 9,
                "last_command_kind": "continuous_move",
                "geometry_safe": True,
            },
        }

        refreshed = client.get(
            "/api/cameras/cameras/cam1/ptz/control-status",
            params={"source_id": "source-main", "refresh_physical": "true"},
        )
        assert refreshed.status_code == 200, refreshed.text
        assert refreshed.json()["camera_source_id"] == "source-main"
        assert refreshed.json()["control"]["move_status"] == "MOVING"
        assert refreshed.json()["control"]["motion_epoch"] == 10
        assert snapshot_refreshes == [True, False, True]
        assert len(status_calls) == physical_reads_before

        absolute_move_res = client.post(
            "/api/cameras/cameras/cam1/ptz/absolute-move",
            json={"pan": 0.1, "tilt": -0.2, "zoom": 0.3},
        )
        assert absolute_move_res.status_code == 200, absolute_move_res.text
        assert absolute_move_res.json()["ok"] is True

        move_res = client.post(
            "/api/cameras/cameras/cam1/ptz/move",
            json={"pan": 0.5, "tilt": -0.5, "zoom": 0.25, "timeout_s": 0.8},
        )
        assert move_res.status_code == 200, move_res.text
        assert move_res.json()["ok"] is True
        assert move_res.json()["telemetry"] == {
            "command_kind": "continuous_move",
            "command_elapsed_seconds": 0.12,
            "transport_elapsed_seconds": 0.07,
            "pulse_remaining_seconds": 0.73,
            "device_timeout_seconds": 1.0,
            "motion_epoch": 9,
            "stale_after_execution": False,
        }

        stop_res = client.post(
            "/api/cameras/cameras/cam1/ptz/stop", json={"pan_tilt": True, "zoom": False}
        )
        assert stop_res.status_code == 200, stop_res.text
        assert stop_res.json()["ok"] is True
        assert_submitted_commands()


@pytest.mark.parametrize(
    "acquire_error",
    [
        "PTZ device 'cam1' is faulted; use emergency_stop",
        "Camera is disabled",
    ],
)
def test_camera_ptz_stop_uses_authorized_emergency_stop_after_acquire_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    acquire_error: str,
) -> None:
    from toposync_ext_cameras.ptz_controller import PtzControlError

    with _create_client_with_cameras(tmp_path, monkeypatch) as client:
        services = client.app.state.services

        async def acquire(**_kwargs):
            raise PtzControlError(acquire_error)

        emergency_calls: list[dict[str, object]] = []

        async def emergency_stop(**kwargs):
            emergency_calls.append(dict(kwargs))
            return {"ok": True}

        services.register("cameras.control.acquire", acquire)
        services.register("cameras.control.emergency_stop", emergency_stop)

        response = client.post(
            "/api/cameras/cameras/cam1/ptz/stop",
            json={"pan_tilt": True, "zoom": True},
        )

    assert response.status_code == 200, response.text
    assert emergency_calls == [{"camera_id": "cam1", "camera_source_id": None}]


def test_camera_ptz_manual_error_does_not_expose_transport_credentials(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from toposync_ext_cameras.ptz_controller import PtzControlError

    with _create_client_with_cameras(tmp_path, monkeypatch) as client:

        async def failing_acquire(**_kwargs):
            raise PtzControlError(
                "ONVIF transport failed for http://camera/onvif as admin:super-secret"
            )

        client.app.state.services.register("cameras.control.acquire", failing_acquire)
        response = client.post(
            "/api/cameras/cameras/cam1/ptz/goto-preset",
            json={"preset_token": "home"},
        )

    assert response.status_code == 503
    assert response.json()["detail"] == (
        "camera_ptz_unavailable: Camera PTZ command could not be completed."
    )
    assert "super-secret" not in response.text
    assert "http://camera" not in response.text


def test_camera_ptz_status_does_not_expose_onvif_transport_credentials(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from toposync_ext_cameras.onvif import OnvifClient, OnvifError

    async def failing_status(
        _self: OnvifClient,
        _ptz_xaddr: str,
        *,
        profile_token: str,
    ) -> object:
        assert profile_token == "profile-zoom"
        raise OnvifError("ONVIF transport failed for http://camera/onvif as admin:super-secret")

    monkeypatch.setattr(OnvifClient, "get_ptz_status", failing_status)
    with _create_client_with_cameras(tmp_path, monkeypatch) as client:
        configured = client.patch(
            "/api/settings/extensions/com.toposync.cameras",
            json={
                "schema_version": 4,
                "devices": [
                    {
                        "id": "cam1",
                        "enabled": True,
                        "control": {"type": "onvif"},
                        "onvif": {
                            "xaddr": "http://camera/onvif/device_service",
                            "ptz_xaddr": "http://camera/onvif/ptz",
                            "media_xaddr": "http://camera/onvif/media",
                        },
                        "sources": [
                            {
                                "id": "zoom",
                                "kind": "video",
                                "enabled": True,
                                "is_default": True,
                                "origin": {
                                    "type": "onvif_profile",
                                    "profile_token": "profile-zoom",
                                    "has_ptz": True,
                                },
                            }
                        ],
                    }
                ],
            },
        )
        assert configured.status_code == 200, configured.text
        response = client.get("/api/cameras/cameras/cam1/ptz/status?source_id=zoom")

    assert response.status_code == 502
    assert response.json()["detail"] == (
        "camera_ptz_transport_unavailable: Camera ONVIF PTZ transport is unavailable."
    )
    assert "super-secret" not in response.text
    assert "http://camera" not in response.text
