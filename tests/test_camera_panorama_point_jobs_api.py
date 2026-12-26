"""Job HTTP contracts with real durable state and no physical worker dispatch."""

from copy import deepcopy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from fastapi import HTTPException
from fastapi.testclient import TestClient
import pytest

from test_camera_panorama_points_api import ARTIFACT, BASE, POINT, QUERY, draft, environment
from toposync_ext_cameras.navigation_points import NavigationPointError
from toposync_ext_cameras.source_panorama import SourcePanoramaService


@pytest.fixture
def job_environment(tmp_path):
    app, service, source, camera, directory, requirements = environment(tmp_path)

    def authorize(request, camera_id, *, control=False, write=False):
        actions = ["core:camera:read"]
        if control:
            actions.append("core:camera:control")
        if write:
            actions.append("core:settings:write")
        requirements.extend(actions)
        if request.headers.get("x-deny") in actions:
            raise HTTPException(403, "Denied")

    sources = app.state.camera_source_panorama
    sources._authorize = authorize
    sources._pointer = SourcePanoramaService._pointer
    sources.camera_busy = Mock(return_value=False)
    service.worker.schedule = Mock()
    service.panorama.camera_factory = Mock(side_effect=AssertionError("HTTP tests must not open a camera"))
    return SimpleNamespace(app=app, service=service, source=source, camera=camera, sources=sources,
                           directory=directory, requirements=requirements)


def start_request(state, *, kind="recognize", point_ids=None, **changes):
    return {"artifact_id": ARTIFACT, "revision": 1, "expected_revision": state["revision"],
            "idempotency_key": "request-one", "kind": kind,
            "point_ids": point_ids or list(state["points"]), **changes}


def recognition_request(client, env):
    response = client.get(BASE, params={**QUERY, "refresh": True})
    assert response.status_code == 200, response.json()
    return start_request(env.service.store.snapshot("camera"))


def start_recognition(client, env):
    body = recognition_request(client, env)
    response = client.post(BASE + "/jobs", json=body)
    assert response.status_code == 200, response.json()
    return body, response.json()["job"]


@pytest.mark.parametrize("created", [False, True])
def test_stop_request_fences_delayed_creation_and_replays(job_environment, created):
    env = job_environment
    with TestClient(env.app) as client:
        body = recognition_request(client, env)
        if created:
            assert client.post(BASE + "/jobs", json=body).status_code == 200
        env.service.worker.schedule.reset_mock()
        stopped = client.post(BASE + "/jobs/stop-request", json={"idempotency_key": body["idempotency_key"]})
        assert stopped.status_code == 200, stopped.json()
        assert stopped.json()["cancelled"] is True
        assert bool(stopped.json()["job"]) == created
        if created:
            assert stopped.json()["job"]["status"] == "stopping"
        before = env.service.store.snapshot("camera")
        assert client.post(BASE + "/jobs/stop-request", json={"idempotency_key": body["idempotency_key"]}).json() == stopped.json()
        assert env.service.store.snapshot("camera") == before
        result = client.post(BASE + "/jobs", json=body)
        if created:
            assert result.json()["job"]["status"] == "stopping"
        else:
            assert result.status_code == 409 and result.json()["detail"]["code"] == "point_interrupted"
            env.service.worker.schedule.assert_not_called()
        env.service.panorama.camera_factory.assert_not_called()


@pytest.mark.parametrize("denied", ["core:camera:read", "core:camera:control", "core:settings:write"])
def test_stop_request_requires_control_and_write_before_persisting(job_environment, denied):
    env = job_environment
    before = env.service.store.snapshot("camera")
    with TestClient(env.app) as client:
        response = client.post(BASE + "/jobs/stop-request", json={"idempotency_key": "unknown"}, headers={"x-deny": denied})
    assert response.status_code == 403
    assert env.service.store.snapshot("camera") == before


def apply_saved_draft(env):
    """Model a confirmed configuration write through the real journal/readback."""
    state = env.service.store.snapshot("camera")
    saved = state["drafts"]["main"]
    pointer = env.sources._pointer(env.source)
    application = env.service.store.begin_configuration("camera", "main", expected_revision=state["revision"],
        expected_crop_revision=pointer["active"]["crop_revision"], idempotency_key="apply-" + str(state["revision"]),
        binding=saved["binding"], pointer=pointer)
    pointer["active"].update(crop=deepcopy(saved["crop"]), crop_revision=pointer["active"]["crop_revision"] + 1)
    env.source["metadata"]["panorama"] = pointer
    completed = env.service.store.reconcile_configuration("camera", application["id"],
        pointer=env.sources._pointer(env.source), binding=saved["binding"])
    assert completed["status"] == "applied"
    return env.service.store.snapshot("camera")


def action_request(client, action, job_id, body, *, headers=None, base=BASE):
    if action == "start":
        return client.post(base + "/jobs", json=body, headers=headers)
    if action == "get":
        return client.get(base + "/jobs/" + job_id, headers=headers)
    payload = {"expected_revision": body["revision"]} if action == "resume" else {}
    return client.post(base + "/jobs/" + job_id + "/" + action, json=payload, headers=headers)


@pytest.mark.parametrize("action,denied", [("get", "core:camera:read")] + [
    (action, permission) for action in ("start", "stop", "resume")
    for permission in ("core:camera:read", "core:camera:control", "core:settings:write")])
def test_authorization_precedes_job_reads_mutations_and_worker_calls(job_environment, action, denied):
    env = job_environment
    with TestClient(env.app) as client:
        if action == "start":
            body, job_id = recognition_request(client, env), "unused"
        else:
            _, body = start_recognition(client, env)
            job_id = body["id"]
        env.service.worker.schedule.reset_mock()
        env.service.worker.stop = AsyncMock()
        env.service.worker.resume = AsyncMock()
        env.requirements.clear()
        before = env.service.store.snapshot("camera")
        inspection_count = env.app.state.camera_onvif_capabilities.inspect.await_count
        response = action_request(client, action, job_id, body, headers={"x-deny": denied})
        assert response.status_code == 403
        assert denied in env.requirements
        assert env.service.store.snapshot("camera") == before
        assert env.app.state.camera_onvif_capabilities.inspect.await_count == inspection_count
        env.service.worker.schedule.assert_not_called()
        env.service.worker.stop.assert_not_awaited()
        env.service.worker.resume.assert_not_awaited()
        env.service.panorama.camera_factory.assert_not_called()


@pytest.mark.parametrize("denied", ["core:camera:control", "core:settings:write"])
def test_job_status_needs_read_permission_only(job_environment, denied):
    env = job_environment
    with TestClient(env.app) as client:
        _, job = start_recognition(client, env)
        env.requirements.clear()
        before = env.service.store.snapshot("camera")
        response = client.get(BASE + "/jobs/" + job["id"], headers={"x-deny": denied})
        assert response.status_code == 200, response.json()
        assert env.requirements == ["core:camera:read"]
        assert response.json()["job"]["id"] == job["id"]
        assert env.service.store.snapshot("camera") == before


def test_start_replay_uses_same_frozen_job_without_new_state_or_hardware(job_environment):
    env = job_environment
    with TestClient(env.app) as client:
        body, job = start_recognition(client, env)
        before = env.service.store.snapshot("camera")
        env.sources.camera_busy.return_value = True
        repeated = client.post(BASE + "/jobs", json=body)
        assert repeated.status_code == 200, repeated.json()
        assert repeated.json()["job"] == job
        assert env.service.store.snapshot("camera") == before
        assert len(before["jobs"]) == 1
        assert {call.args[0]["id"] for call in env.service.worker.schedule.call_args_list} == {job["id"]}
        conflicting = client.post(BASE + "/jobs", json={**body, "point_ids": body["point_ids"][:1]})
        assert conflicting.status_code == 409
        assert conflicting.json()["detail"]["code"] == "point_idempotency_conflict"
        assert env.service.store.snapshot("camera") == before
        env.service.panorama.camera_factory.assert_not_called()


@pytest.mark.parametrize("action", ["get", "stop", "resume"])
def test_existing_job_cannot_be_read_or_controlled_through_another_existing_source(job_environment, action):
    env = job_environment
    original_context = env.sources._context

    async def context(camera_id, source_id, request):
        if camera_id == "camera" and source_id == "other":
            return {}, env.camera, {**env.source, "id": "other"}
        return await original_context(camera_id, source_id, request)

    env.sources._context = context
    with TestClient(env.app) as client:
        _, job = start_recognition(client, env)
        env.service.worker.stop = AsyncMock()
        env.service.worker.resume = AsyncMock()
        before = env.service.store.snapshot("camera")
        response = action_request(client, action, job["id"], job, base=BASE.replace("/main/", "/other/"))
        assert response.status_code == 409, response.json()
        assert response.json()["detail"]["code"] == "point_job_unavailable"
        assert env.service.store.snapshot("camera") == before
        env.service.worker.stop.assert_not_awaited()
        env.service.worker.resume.assert_not_awaited()


@pytest.mark.parametrize("case", ["source", "camera", "artifact", "geometry"])
def test_job_creation_rejects_foreign_source_artifact_or_changed_geometry(job_environment, case):
    env = job_environment
    with TestClient(env.app) as client:
        body = recognition_request(client, env)
        url = BASE + "/jobs"
        if case == "source":
            url = url.replace("/main/", "/other/")
        elif case == "camera":
            url = url.replace("/camera/", "/other-camera/")
        elif case == "artifact":
            artifact = env.service.panorama._read(env.directory / "artifact.json")
            artifact["source_id"] = "other"
            env.service.panorama._atomic(env.directory / "artifact.json", artifact)
        else:
            env.source["origin"]["profile_token"] = "changed-profile"
        before = env.service.store.snapshot("camera")
        response = client.post(url, json=body)
        assert response.status_code in {404, 409}, response.json()
        assert env.service.store.snapshot("camera") == before
        env.service.worker.schedule.assert_not_called()
        env.service.panorama.camera_factory.assert_not_called()


def test_prepare_requires_applied_crop_and_schedules_only_after_authoritative_readback(job_environment):
    env = job_environment
    with TestClient(env.app) as client:
        saved = client.put(BASE, json=draft())
        assert saved.status_code == 200
        before = env.service.store.snapshot("camera")
        rejected = client.post(BASE + "/jobs", json=start_request(before, kind="prepare", point_ids=[POINT]))
        assert rejected.status_code == 409
        assert rejected.json()["detail"]["code"] == "point_configuration_not_applied"
        assert env.service.store.snapshot("camera") == before
        env.service.worker.schedule.assert_not_called()
        applied = apply_saved_draft(env)
        env.requirements.clear()
        accepted = client.post(BASE + "/jobs", json=start_request(applied, kind="prepare", point_ids=[POINT]))
        assert accepted.status_code == 200, accepted.json()
        assert accepted.json()["job"]["status"] == "queued"
        assert {"core:camera:read", "core:camera:control", "core:settings:write"} <= set(env.requirements)
        env.service.worker.schedule.assert_called_once()
        env.app.state.camera_onvif_capabilities.inspect.assert_not_awaited()
        env.service.panorama.camera_factory.assert_not_called()


@pytest.mark.parametrize("superseded", ["pointer", "draft"])
def test_old_application_cannot_authorize_new_draft_or_changed_effective_crop(job_environment, superseded):
    env = job_environment
    with TestClient(env.app) as client:
        assert client.put(BASE, json=draft()).status_code == 200
        applied = apply_saved_draft(env)
        if superseded == "pointer":
            env.source["metadata"]["panorama"]["active"]["crop_revision"] += 1
        else:
            changed = client.put(BASE, json=draft(expected_revision=applied["revision"], points=[
                {"id": POINT, "name": "Outro nome", "persistence": "preset", "u": .25, "v": .5}]))
            assert changed.status_code == 200, changed.json()
        before = env.service.store.snapshot("camera")
        response = client.post(BASE + "/jobs", json=start_request(before, kind="prepare", point_ids=[POINT]))
        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "point_configuration_not_applied"
        assert env.service.store.snapshot("camera") == before
        env.service.worker.schedule.assert_not_called()


def test_crop_excluding_an_existing_draft_point_blocks_its_preparation(job_environment):
    env = job_environment
    with TestClient(env.app) as client:
        saved = client.put(BASE, json=draft()).json()
        changed = client.put(BASE, json=draft(expected_revision=saved["revision"],
            crop={"u_start": .6, "u_width": .2, "v_start": 0, "v_height": 1}))
        assert changed.status_code == 200, changed.json()
        applied = apply_saved_draft(env)
        response = client.post(BASE + "/jobs", json=start_request(applied, kind="prepare", point_ids=[POINT]))
        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "point_outside_useful_area"
        assert env.service.store.snapshot("camera")["jobs"] == {}
        env.service.worker.schedule.assert_not_called()


@pytest.mark.parametrize("busy_source", ["another_operation", "point_job"])
def test_busy_camera_rejects_new_jobs_without_replacing_existing_work(job_environment, busy_source):
    env = job_environment
    with TestClient(env.app) as client:
        if busy_source == "another_operation":
            body = recognition_request(client, env)
            env.sources.camera_busy.return_value = True
        else:
            start_recognition(client, env)
            body = start_request(env.service.store.snapshot("camera"), idempotency_key="request-two")
        before = env.service.store.snapshot("camera")
        env.service.worker.schedule.reset_mock()
        response = client.post(BASE + "/jobs", json=body)
        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "point_preparation_busy"
        assert env.service.store.snapshot("camera") == before
        env.service.worker.schedule.assert_not_called()


def test_stop_requires_control_and_write_but_no_revision_or_physical_session(job_environment):
    env = job_environment
    with TestClient(env.app) as client:
        _, job = start_recognition(client, env)
        env.requirements.clear()
        response = client.post(BASE + "/jobs/" + job["id"] + "/stop", json={})
        assert response.status_code == 200, response.json()
        assert response.json()["job"]["status"] == "stopping"
        assert response.json()["job"]["physical_state"] == "unknown"
        before = env.service.store.snapshot("camera")
        repeated = client.post(BASE + "/jobs/" + job["id"] + "/stop", json={})
        assert repeated.json() == response.json()
        assert env.service.store.snapshot("camera") == before
        assert job["id"] in env.service.worker.cancelled
        assert set(env.requirements) == {"core:camera:read", "core:camera:control", "core:settings:write"}
        env.service.panorama.camera_factory.assert_not_called()


def test_resume_passes_frozen_revision_and_selected_points_to_worker_after_authorization(job_environment):
    env = job_environment
    with TestClient(env.app) as client:
        _, job = start_recognition(client, env)
        stored = env.service.store.snapshot("camera")["jobs"][job["id"]]
        env.service.worker.resume = AsyncMock(return_value=stored)
        env.requirements.clear()
        body = {"expected_revision": job["revision"], "point_ids": [job["items"][0]["point_id"]]}
        response = client.post(BASE + "/jobs/" + job["id"] + "/resume", json=body)
        assert response.status_code == 200, response.json()
        arguments = env.service.worker.resume.await_args.args
        assert arguments[:2] == ("camera", job["id"])
        assert arguments[2].model_dump() == body
        assert set(env.requirements) == {"core:camera:read", "core:camera:control", "core:settings:write"}
        env.service.panorama.camera_factory.assert_not_called()
        env.service.worker.resume.side_effect = NavigationPointError("point_job_revision_conflict")
        conflict = client.post(BASE + "/jobs/" + job["id"] + "/resume", json=body)
        assert conflict.status_code == 409
        assert conflict.json()["detail"]["code"] == "point_job_revision_conflict"


def test_job_public_projection_hides_device_tokens_destinations_and_recovery_journal(job_environment):
    env = job_environment
    with TestClient(env.app) as client:
        _, job = start_recognition(client, env)
        store = env.service.store
        running = store.update_job("camera", job["id"], expected_revision=job["revision"],
            status="running", phase="locating", physical_state="stopped")
        store.save_recovery("camera", job["id"], expected_revision=running["revision"], record={
            "owner_id": "private-owner", "reference": {"path": "/private/original-proof.png"},
            "destination": {"kind": "absolute", "role": "original", "pan": .1, "tilt": .2, "zoom": None,
                "space": "private-position-space", "binding": {"profile_token": "profile", "node_token": "private-node"}}})
        before = store.snapshot("camera")
        direct = client.get(BASE + "/jobs/" + job["id"])
        assert direct.status_code == 200
        catalog = client.get(BASE, params=QUERY)
        assert catalog.status_code == 200
        projections = [direct.json()["job"], catalog.json()["jobs"][0]]
        forbidden = {"request", "binding", "destination", "creation", "input", "resource",
                     "preset_token", "profile_token", "node_token", "reference", "checkpoint", "recovery_history"}

        def assert_public(value):
            if isinstance(value, dict):
                assert not forbidden.intersection(value)
                if "pending" in value:
                    assert type(value["pending"]) is int  # Public item counts, never a creation intent.
                for child in value.values():
                    assert_public(child)
            elif isinstance(value, list):
                for child in value:
                    assert_public(child)

        for projection in projections:
            assert_public(projection)
            assert projection["artifact_id"] == before["jobs"][job["id"]]["binding"]["artifact_id"]
            assert projection["artifact_revision"] == before["jobs"][job["id"]]["binding"]["artifact_revision"]
            serialized = json.dumps(projection)
            assert "private-owner" not in serialized and "private-position-space" not in serialized
            assert "/private/original-proof.png" not in serialized
            assert projection["recovery"]["state"] == "prepared"
        assert projections[0] == projections[1]
        assert store.snapshot("camera") == before


def test_resume_binding_keeps_frozen_application_when_only_a_new_draft_was_saved(job_environment):
    import asyncio
    env = job_environment
    with TestClient(env.app) as client:
        assert client.put(BASE, json=draft()).status_code == 200
        applied = apply_saved_draft(env)
        response = client.post(BASE + "/jobs", json=start_request(applied, kind="prepare", point_ids=[POINT]))
        job = env.service.get_job("camera", response.json()["job"]["id"])
        job = env.service.store.update_job("camera", job["id"], expected_revision=job["revision"],
            status="running", phase="preparing", physical_state="stopped")
        job = env.service.store.update_item("camera", job["id"], POINT, expected_revision=job["revision"],
            status="failed", phase="failed")
        job = env.service.store.update_job("camera", job["id"], expected_revision=job["revision"],
            status="partial", phase="complete", physical_state="stopped")
        state = env.service.store.snapshot("camera")
        changed = draft(expected_revision=state["revision"])
        changed["points"][0]["name"] = "New local draft"
        assert client.put(BASE, json=changed).status_code == 200
    env.sources._context = AsyncMock(return_value=({}, env.camera, env.source))
    asyncio.run(env.service.worker._binding(job))
    env.source["metadata"]["panorama"]["active"]["crop_revision"] += 1
    with pytest.raises(NavigationPointError, match="point_configuration_not_applied"):
        asyncio.run(env.service.worker._binding(job))
    env.service.panorama.camera_factory.assert_not_called()


@pytest.mark.parametrize("status", ["unknown", "contradictory"])
def test_automatic_recognition_does_not_call_unknown_inventory_empty(job_environment, status):
    import asyncio
    env = job_environment
    catalog = env.app.state.camera_onvif_capabilities.inspect.return_value
    catalog["ptz_nodes"][0].update(status=status, presets=None)
    binding, _ = env.service.panorama._source_artifact(env.camera, env.source, ARTIFACT, 1, require_active=False)
    with pytest.raises(NavigationPointError, match="point_inventory_unavailable"):
        asyncio.run(env.service.start_recognition("camera", env.source, binding, idempotency_key="automatic"))
    assert env.service.store.snapshot("camera")["jobs"] == {}
    env.service.worker.schedule.assert_not_called()


def test_recognition_departure_is_part_of_the_idempotent_request(job_environment):
    env = job_environment
    with TestClient(env.app) as client:
        body = recognition_request(client, env)
        body["validation_departure"] = "negative_pan"
        response = client.post(BASE + "/jobs", json=body)
        assert response.status_code == 200, response.json()
        job_id = response.json()["job"]["id"]
        assert env.service.get_job("camera", job_id)["request"]["validation_departure"] == "negative_pan"
        assert client.post(BASE + "/jobs", json=body).json()["job"]["id"] == job_id
        body["validation_departure"] = "positive_pan"
        assert client.post(BASE + "/jobs", json=body).status_code == 409
