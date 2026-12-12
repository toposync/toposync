from test_auth_local import _create_client, _setup_owner
from test_camera_pipeline_presets import _ExtensionEntryPoint


def test_catalog_scopes_labels_and_requires_composition_read(tmp_path, monkeypatch):
    extension = _ExtensionEntryPoint("toposync_ext_cameras.plugin:CamerasExtension")
    with _create_client(tmp_path, monkeypatch, entry_points=[extension]) as client:
        _setup_owner(client)
        composition = client.get("/api/composition").json()
        composition["elements"] = [
            {
                "id": "wall", "type": "com.toposync.structural.wall", "name": "Side wall",
                "props": {
                    "a": {"x": 0, "z": 0}, "b": {"x": 8, "z": 0}, "crossing_automatic": False,
                    "openings": [{"id": "gate", "kind": "door", "name": "Delivery gate",
                                  "center_m": 3, "width_m": 1}],
                },
            },
            {"id": "broken", "type": "com.toposync.structural.boundary", "name": "Unfinished"},
            {"id": "other", "type": "com.toposync.structural.area", "name": "Private area"},
        ]
        saved = client.put("/api/composition", json=composition)
        assert saved.status_code == 200, saved.text
        url = "/api/cameras/passage-barriers"
        params = {"composition_id": composition["id"]}
        response = client.get(url, params=params)
        assert response.status_code == 200, response.text
        assert response.json() == {"elements": [
            {"id": "wall", "name": "Side wall", "type": "com.toposync.structural.wall",
             "automatic": False, "available": True, "openings": [{"id": "gate", "name": "Delivery gate"}]},
            {"id": "broken", "name": "Unfinished", "type": "com.toposync.structural.boundary",
             "automatic": True, "available": False, "openings": []},
        ]}
        assert client.get(url, params={"composition_id": "absent"}).status_code == 404
        user = client.post("/api/access/users", json={
            "username": "limited", "display_name": "Limited", "role": "member", "password": "password123",
        }).json()
        grant = {"action": "core:compositions:read", "resource_type": "core:global",
                 "include": [], "exclude": ["*"]}
        response = client.post(f"/api/access/users/{user['id']}/grants", json=grant)
        assert response.status_code == 200, response.text
        assert client.post("/api/auth/login", json={
            "username": "limited", "password": "password123", "device_label": "test",
        }).status_code == 200
        denied = client.get(url, params=params)
        assert denied.status_code == 403
        assert "Side wall" not in denied.text
