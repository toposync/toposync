"""Exercise camera attention with real host sessions and simulated optics."""

from contextlib import contextmanager
from copy import deepcopy
from importlib.metadata import EntryPoint
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from test_agent_access import _bearer, _issue
from test_auth_local import _create_client, _setup_owner
import test_camera_attention_routes as attention
from test_camera_attention_routes import BASE, JOB_ID, TRIALS, trial

rig, zoom = attention.rig, attention.zoom


@contextmanager
def _application(tmp_path, monkeypatch, rig):
    cameras = EntryPoint(name="cameras", value="toposync_ext_cameras.plugin:CamerasExtension",
                         group="toposync.extensions")
    with _create_client(tmp_path, monkeypatch, entry_points=[cameras]) as client:
        state = client.app.state
        state.camera_source_panorama._context = AsyncMock(return_value=({}, {}, {"id": "wide", "enabled": True}))
        rig.attach(state.camera_panorama)
        yield client


@pytest.fixture
def host(tmp_path, monkeypatch, rig):
    with _application(tmp_path, monkeypatch, rig) as client:
        _setup_owner(client)
        yield client


def _member(client, username, camera, *, control):
    response = client.post("/api/access/users", json={
        "username": username, "display_name": username, "role": "member", "password": "password123",
    })
    assert response.status_code == 200
    user_id = response.json()["id"]
    grants = [("core:camera:read", "core:camera", [camera])]
    if control:
        grants.extend([
            ("core:camera:control", "core:camera", [camera]),
            ("core:compositions:write", "core:global", []),
        ])
    for action, resource, include in grants:
        response = client.post(f"/api/access/users/{user_id}/grants", json={
            "action": action, "resource_type": resource, "include": include, "exclude": [],
        })
        assert response.status_code == 200
    return user_id


def _login(client, username):
    client.cookies.clear()
    response = client.post("/api/auth/login", json={
        "username": username, "password": "password123", "device_label": "pytest",
    })
    assert response.status_code == 200


def _operations(body, route):
    receipt = f"{TRIALS}/{body['idempotency_key']}"
    approval = {"revision": route["revision"], "coverage_confirmed": True}
    return [
        ("GET", BASE, None),
        ("GET", receipt, None),
        ("POST", TRIALS, body),
        ("POST", f"{receipt}/stop", {"revision": body["revision"]}),
        ("POST", f"{BASE}/{route['id']}/approve", approval),
    ]


def test_attention_operations_are_internal_even_for_full_agent_kits(host, rig):
    operations = [op for op in host.app.state.api_catalog.values() if "/attention-routes" in op.route.path]
    assert len(operations) == 5
    assert all(op.policy == ("internal",) for op in operations)
    kits = [_issue(host, mode=mode, images=True) for mode in ("read", "operate", "full")]
    host.cookies.clear()
    for method, path, body in _operations(trial(), {"id": "d" * 32, "revision": 1}):
        assert host.request(method, path, json=body).status_code == 401
        for kit in kits:
            response = host.request(method, path, json=body, headers=_bearer(kit))
            assert response.status_code == 403
            assert response.json()["detail"]["requires"] == ["internal"]
    rig.service.camera_factory.assert_not_called()


def test_scoped_operator_can_test_stop_and_approve_but_cannot_retarget_a_receipt(host, rig):
    _member(host, "operator", "camera", control=True)
    _login(host, "operator")
    assert host.get(BASE).status_code == 200
    for _ in range(10):
        body = trial()
        response = host.post(TRIALS, json=body)
        assert response.status_code == 200, response.text
        route = response.json()
        assert route["trials"][-1]["status"] == "passed"
    receipt = f"{TRIALS}/{body['idempotency_key']}"
    assert host.get(receipt).json() == route
    assert host.get(receipt.replace(JOB_ID, "d" * 32)).status_code == 404
    assert host.post(TRIALS, json=body).json() == route
    changed = deepcopy(body)
    changed["region"][0]["x"] = 2.25
    assert host.post(TRIALS, json=changed).status_code == 409
    assert host.post(f"{receipt}/stop", json={"revision": body["revision"]}).status_code == 200
    approve = f"{BASE}/{route['id']}/approve"
    confirmation = {"coverage_confirmed": True, "revision": route["revision"]}
    assert host.post(approve, json={**confirmation, "revision": 1}).status_code == 409
    assert host.post(approve, json=confirmation).json()["status"] == "approved"
    assert rig.commands == ["private-door", "private-guard"] * 10


def test_readers_and_other_camera_operators_cannot_reuse_trial_access(host, rig):
    _member(host, "reader", "camera", control=False)
    _member(host, "outside", "other", control=True)
    body = trial()
    response = host.post(TRIALS, json=body)
    assert response.status_code == 200, response.text
    route = response.json()
    image = route["trials"][-1]["stages"][1]["image_url"]
    assert host.get(image).status_code == 200
    saved = deepcopy(rig.job)
    for username in ("reader", "outside"):
        _login(host, username)
        for method, path, payload in _operations(body, route):
            denied = host.request(method, path, json=payload)
            assert denied.status_code == 403
            assert "image_url" not in denied.text and route["id"] not in denied.text
        assert host.get(image).status_code == 403
    for path in (image, BASE, f"{TRIALS}/{body['idempotency_key']}"):
        assert host.get(path.replace("/camera/", "/other/")).status_code == 404
    assert rig.commands == ["private-door", "private-guard"]
    assert rig.job == saved


def _enable_zoom(rig, zoom):
    rig.service.zoom_sources = AsyncMock(return_value=[
        {"id": zoom.source["id"], "name": zoom.source["name"], "_identity": "optics", **zoom.source["video"]},
    ])


@pytest.mark.parametrize("zoom_source_id", [None, "telephoto"])
def test_control_revoked_after_home_photo_prevents_departure(host, rig, zoom, zoom_source_id):
    user_id = _member(host, "operator", "camera", control=True)
    _login(host, "operator")
    _enable_zoom(rig, zoom)
    save = rig.service.save_check_image
    revoked = False

    async def revoke_after_home(*args, **kwargs):
        nonlocal revoked
        url = await save(*args, **kwargs)
        if not revoked:
            assert not rig.commands
            host.app.state.auth.store.delete_grant(
                user_id=user_id, action="core:camera:control", resource_type="core:camera")
            revoked = True
        return url

    rig.service.save_check_image = revoke_after_home
    body = trial(zoom_source_id=zoom_source_id)
    response = host.post(TRIALS, json=body)
    assert revoked
    assert response.status_code == 403 and "image_url" not in response.text
    assert rig.commands == []
    assert host.get(f"{TRIALS}/{body['idempotency_key']}").status_code == 403


def test_authorized_stop_survives_restart_without_allowing_replay(tmp_path, monkeypatch, rig):
    body = trial()
    with _application(tmp_path, monkeypatch, rig) as client:
        _setup_owner(client)
        _member(client, "operator", "camera", control=True)
        _login(client, "operator")
        response = client.post(f"{TRIALS}/{body['idempotency_key']}/stop", json={"revision": body["revision"]})
        assert response.status_code == 200
    with _application(tmp_path, monkeypatch, rig) as restarted:
        _login(restarted, "operator")
        assert restarted.post(TRIALS, json=body).status_code == 409
        rig.service.camera_factory.assert_not_called()
        assert restarted.post(TRIALS, json=trial()).status_code == 200
        assert rig.commands == ["private-door", "private-guard"]


def test_attention_images_stay_private_after_revocation_including_legacy_references(host, rig, zoom):
    _enable_zoom(rig, zoom)
    user_id = _member(host, "operator", "camera", control=True)
    kit = _issue(host, mode="full", images=True)
    _login(host, "operator")
    prefix = host.app.root_path = "/house/toposync"
    response = host.post(prefix + TRIALS, json=trial(zoom_source_id="telephoto"))
    assert response.status_code == 200
    route = response.json()
    stage = rig.job["_attention_routes"][route["id"]]["trials"][-1]["stages"][1]
    assert stage["zoom"]["status"] == "captured"
    directory = rig.service.root / JOB_ID

    def check_image():
        name = f"check-{uuid4().hex}.jpg"
        (directory / name).write_bytes((directory / stage["image_url"].split("/")[-1]).read_bytes())
        return rig.service._image_url(rig.job, name)

    ordinary = check_image()
    stage["zoom"]["candidate_image_url"] = check_image()
    private = [stage["image_url"], stage["zoom"]["image_url"], stage["zoom"]["candidate_image_url"]]
    assert all(host.get(prefix + url).status_code == 200 for url in private)
    host.app.state.auth.store.delete_grant(
        user_id=user_id, action="core:camera:control", resource_type="core:camera")
    assert host.get(prefix + ordinary).status_code == 200
    for url in private:
        assert host.get(prefix + url).status_code == 403
    host.cookies.clear()
    for url in private:
        assert host.get(prefix + url, headers=_bearer(kit)).status_code == 403
