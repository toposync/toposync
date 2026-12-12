import time
from types import SimpleNamespace

from test_auth_local import _create_client, _setup_owner
from test_camera_pipeline_presets import _ExtensionEntryPoint
from toposync.runtime.config_store import Composition
from toposync_ext_cameras import passage_review
from toposync_ext_cameras.line_barriers import resolve_barriers
from toposync_ext_cameras.passage_profile import PassageProfileStore


def test_geometry_review_and_test_passage_are_scoped_and_require_current_geometry(
    tmp_path, monkeypatch
):
    extension = _ExtensionEntryPoint("toposync_ext_cameras.plugin:CamerasExtension")
    with _create_client(tmp_path, monkeypatch, entry_points=[extension]) as client:
        _setup_owner(client)
        composition = client.get("/api/composition").json()
        wall = {
            "id": "wall",
            "type": "com.toposync.structural.wall",
            "name": "Front wall",
            "props": {
                "a": {"x": 1, "z": 1},
                "b": {"x": 7, "z": 9},
                "drawing_tolerance_m": 0.1,
                "openings": [
                    {"id": "gate", "name": "Side gate", "kind": "door", "center_m": 4, "width_m": 2}
                ],
            },
        }
        composition["elements"] = [
            wall,
            {
                "id": "camera",
                "type": "com.toposync.cameras.camera",
                "props": {
                    "camera_id": "front",
                    "panorama_mapping": {
                        "status": "ready",
                        "source_id": "main",
                        "job_id": "fixed",
                        "revision": 2,
                    },
                },
            },
        ]
        assert client.put("/api/composition", json=composition).is_success
        barrier = resolve_barriers(Composition.model_validate(composition), ["wall"])[0][0]
        store = PassageProfileStore(tmp_path / "data")
        scope = dict(
            composition_id=composition["id"],
            camera_id="front",
            source_id="main",
            view_id="fixed",
            barrier_id="wall",
            geometry_revision=barrier.revision,
            mapping_revision="2",
        )
        start = int(time.time()) - 20
        for i in range(6):
            timestamp = start - (1 + i // 2) * 86400 + i
            store.decide(
                {
                    **scope,
                    "occurred_at": timestamp,
                    "occurrence_id": f"private-{i}",
                    "category": "person",
                    "policy": "ambiguous",
                    "near_opening_id": "gate",
                    "distance_along_segment_m": 3.1,
                    "uncertainty_m": 0.2,
                },
                "UTC",
                56,
            )
        store.decide(
            {
                **scope,
                "occurred_at": start - 10,
                "category": "person",
                "policy": "restricted",
                "occurrence_id": "isolated-private",
                "location_bin": "0:2",
            },
            "UTC",
            56,
        )
        params = dict(composition_id=scope["composition_id"], camera_id="front")
        base = "/api/cameras/passage-profile"
        suggestion = client.get(base, params=params).json()["geometry_suggestions"][0]
        params.update({k: suggestion[k] for k in ("barrier_id", "scope_id", "opening_id")})
        response = client.get(base + "/review", params=params)
        assert response.is_success, response.text
        result = response.json()
        assert result["barrier_name"] == "Front wall" and result["opening_name"] == "Side gate"
        assert result["length_m"] == 10 and result["start_m"] == 3 and result["end_m"] == 5
        assert result["bins"] == [
            {"start_m": 2.5, "end_m": 3.5, "kind": "ambiguous", "passages": 6}
        ]
        assert (
            result["can_test"]
            and "private" not in response.text
            and "occurred_at" not in response.text
        )
        for wrong in (
            {"scope_id": "0" * 64},
            {"opening_id": "other"},
            {"camera_id": "other"},
            {"composition_id": "other"},
        ):
            assert client.get(base + "/review", params={**params, **wrong}).status_code == 404
        clock = [start]
        monkeypatch.setattr(passage_review, "time", SimpleNamespace(time=lambda: clock[0]))
        token = client.post(base + "/review/test", params=params).json()["token"]
        checked = {"token": token}
        assert (
            client.post(
                base + "/review/test/finish", params={**params, "opening_id": "other"}, json=checked
            ).status_code
            == 404
        )
        store.record_exposure(
            {
                **scope,
                "categories": ["person"],
                "start_at": start,
                "end_at": start + 5,
                "qualified": True,
                "location_bins": ["*"],
            },
            "UTC",
            56,
        )
        store.decide(
            {
                **scope,
                "occurred_at": start + 2,
                "occurrence_id": "private-test",
                "category": "person",
                "policy": "permitted",
                "location_bin": "opening:gate",
            },
            "UTC",
            56,
        )
        clock[0] += 5
        compared = client.post(base + "/review/test/finish", params=params, json=checked)
        assert compared.json() == {"result": "in_opening"}
        assert (
            client.post(base + "/review/test/finish", params=params, json=checked).json()
            == compared.json()
        )
        user = client.post(
            "/api/access/users",
            json={
                "username": "member",
                "display_name": "Member",
                "role": "member",
                "password": "password123",
            },
        ).json()
        grant_url = f"/api/access/users/{user['id']}/grants"
        for action, resource, include in [
            ("core:compositions:read", "core:global", ["*"]),
            ("core:camera:read", "core:camera", ["front"]),
            ("core:extension:use", "core:extension", ["com.toposync.cameras"]),
        ]:
            assert client.post(
                grant_url,
                json={
                    "action": action,
                    "resource_type": resource,
                    "include": include,
                    "exclude": [],
                },
            ).is_success
        assert client.post(
            grant_url,
            json={
                "action": "core:camera:configure",
                "resource_type": "core:camera",
                "include": [],
                "exclude": ["*"],
            },
        ).is_success
        assert client.post(
            "/api/auth/login",
            json={"username": "member", "password": "password123", "device_label": "test"},
        ).is_success
        assert client.get(base + "/review", params=params).json()["can_test"] is False
        assert client.post(base + "/review/test", params=params).status_code == 403
        denied = client.get(base + "/review", params={**params, "camera_id": "private-camera"})
        assert denied.status_code == 403 and "Side gate" not in denied.text
        assert client.post(
            "/api/auth/login",
            json={"username": "owner", "password": "password123", "device_label": "test"},
        ).is_success
        wall["props"]["openings"][0]["center_m"] = 3
        assert client.put("/api/composition", json=composition).is_success
        assert client.get(base + "/review", params=params).status_code == 404
