"""Crop/draft commits survive interrupted responses without replaying effects."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from types import MethodType, SimpleNamespace

from fastapi import HTTPException
from fastapi.testclient import TestClient
import pytest

from test_camera_navigation_points import binding, draft
from test_camera_panorama_points_api import ARTIFACT, BASE, CROP, environment as points_environment
from toposync_ext_cameras.navigation_points import NavigationPointError, NavigationPointStore
from toposync_ext_cameras.panorama_point_configuration import (
    ApplyPointConfiguration,
    public_application,
    register_panorama_point_configuration_routes,
    require_applied_configuration,
)
from toposync_ext_cameras.source_panorama import SourcePanoramaService, SavePanoramaCrop


NEW_CROP = {"u_start": .1, "u_width": .6, "v_start": .1, "v_height": .8}


def store_environment(tmp_path):
    store = NavigationPointStore(tmp_path)
    state = store.save_draft("camera", "main", expected_revision=0, binding=binding(), points=[], crop=NEW_CROP)
    pointer = {"revision": 4, "active": {"artifact_id": ARTIFACT, "crop_revision": 2, "crop": CROP}}
    arguments = dict(expected_revision=state["revision"], expected_crop_revision=2,
                     idempotency_key="apply-one", binding=binding(), pointer=pointer)
    return store, pointer, arguments


def applied_pointer(pointer):
    result = deepcopy(pointer)
    result["active"].update(crop=NEW_CROP, crop_revision=3)
    result["revision"] += 1
    return result


def test_configuration_freezes_draft_and_same_key_returns_history_without_new_revision(tmp_path):
    store, pointer, arguments = store_environment(tmp_path)
    intent = store.begin_configuration("camera", "main", **arguments)
    assert intent["status"] == "applying" and intent["crop"] == NEW_CROP and intent["draft_revision"] == 1
    revision = store.snapshot("camera")["revision"]
    assert store.begin_configuration("camera", "main", **arguments) == intent
    assert store.snapshot("camera")["revision"] == revision
    with pytest.raises(NavigationPointError, match="point_idempotency_conflict"):
        store.begin_configuration("camera", "main", **{**arguments, "expected_crop_revision": 3})
    completed = store.reconcile_configuration("camera", intent["id"], pointer=applied_pointer(pointer), binding=binding())
    assert completed["status"] == "applied" and completed["receipt"]["reference"]["crop_revision"] == 3
    current = store.snapshot("camera")
    assert require_applied_configuration(current, "main", binding(), applied_pointer(pointer))["id"] == intent["id"]
    store.save_draft("camera", "main", expected_revision=current["revision"], binding=binding(), points=[], crop=CROP)
    assert store.begin_configuration("camera", "main", **arguments) == completed
    with pytest.raises(NavigationPointError, match="point_configuration_not_applied"):
        require_applied_configuration(store.snapshot("camera"), "main", binding(), applied_pointer(pointer))


@pytest.mark.parametrize("gate", ["admission", "worker"])
@pytest.mark.parametrize("change", ["promote", "crop", "previous", "draft", "job_revision"])
def test_applied_candidate_survives_promotion_without_accepting_changed_configuration(tmp_path, gate, change):
    from toposync_ext_cameras.panorama_point_jobs import PanoramaPointJobs

    store, pointer, arguments = store_environment(tmp_path)
    pointer["candidate"] = pointer.pop("active")
    intent = store.begin_configuration("camera", "main", **arguments)
    applied = deepcopy(pointer)
    applied["candidate"].update(crop=NEW_CROP, crop_revision=3)
    applied["revision"] += 1
    store.reconcile_configuration("camera", intent["id"], pointer=applied, binding=binding())
    promoted = {"revision": applied["revision"] + 1, "active": applied["candidate"]}
    if change == "crop":
        promoted["active"] = {**promoted["active"], "crop_revision": 4}
    elif change == "previous":
        promoted["previous"] = promoted.pop("active")
    elif change == "draft":
        store.save_draft("camera", "main", expected_revision=store.snapshot("camera")["revision"],
                         binding=binding(), points=[], crop=CROP)

    async def context(*args):
        return None, {}, {"id": "main"}

    sources = SimpleNamespace(_context=context, _pointer=lambda source: promoted)
    panorama = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(camera_source_panorama=sources)),
                               _source_artifact=lambda *args, **kwargs: (binding(), {}))
    worker = PanoramaPointJobs(SimpleNamespace(store=store, panorama=panorama,
                                               point_binding=lambda *args: binding()))
    job = {"camera_id": "camera", "source_id": "main", "kind": "prepare",
           "binding": binding(), "draft_revision": 2 if change == "job_revision" else 1}

    def check():
        return (require_applied_configuration(store.snapshot("camera"), "main", binding(), promoted)
                if gate == "admission" else asyncio.run(worker._binding(job)))

    if (change == "promote" or change == "job_revision" and gate == "admission"
            or change == "draft" and gate == "worker"):
        assert check()
    else:
        with pytest.raises(NavigationPointError, match="point_configuration_not_applied"):
            check()


@pytest.mark.parametrize("state", ["applying", "uncertain"])
def test_pending_configuration_blocks_draft_and_preparation(tmp_path, state):
    store, _, arguments = store_environment(tmp_path)
    intent = store.begin_configuration("camera", "main", **arguments)
    if state == "uncertain":
        store.configuration_uncertain("camera", intent["id"])
    revision = store.snapshot("camera")["revision"]
    with pytest.raises(NavigationPointError, match="point_configuration_busy"):
        store.save_draft("camera", "main", expected_revision=revision, binding=binding(), points=[], crop=CROP)
    with pytest.raises(NavigationPointError, match="point_configuration_busy"):
        store.create_job("camera", "main", expected_revision=revision, idempotency_key="job-one",
                         kind="prepare", binding=binding(), point_ids=["b" * 32])
    with pytest.raises(NavigationPointError, match="point_configuration_busy"):
        store.begin_configuration("camera", "main", **{**arguments, "expected_revision": revision,
                                                         "idempotency_key": "apply-two"})


def test_recovery_marks_uncertainty_without_effect_and_observation_is_idempotent(tmp_path):
    store, pointer, arguments = store_environment(tmp_path)
    intent = store.begin_configuration("camera", "main", **arguments)
    reopened = NavigationPointStore(tmp_path)
    assert reopened.snapshot("camera")["applications"][intent["id"]]["status"] == "applying"
    assert reopened.recover_configurations()[0]["status"] == "uncertain"
    revision = reopened.snapshot("camera")["revision"]
    assert reopened.recover_configurations() == []
    observed = reopened.reconcile_configuration("camera", intent["id"], pointer=pointer)
    assert observed["status"] == "uncertain" and reopened.snapshot("camera")["revision"] == revision
    assert reopened.reconcile_configuration("camera", intent["id"], pointer=applied_pointer(pointer))["status"] == "applied"


@pytest.mark.parametrize("change", ["selection", "different_crop", "newer_revision", "geometry"])
def test_readback_conflicts_never_rewrite_or_claim_foreign_reference(tmp_path, change):
    store, pointer, arguments = store_environment(tmp_path)
    intent = store.begin_configuration("camera", "main", **arguments)
    observed, context = applied_pointer(pointer), binding()
    if change == "selection":
        observed["candidate"] = observed.pop("active")
    elif change == "different_crop":
        observed["active"]["crop"] = CROP
    elif change == "newer_revision":
        observed["active"]["crop_revision"] += 1
    else:
        context = binding(geometry={"model_digest": "changed"})
    before = deepcopy(observed)
    result = store.reconcile_configuration("camera", intent["id"], pointer=observed, binding=context)
    assert result["status"] == "conflict" and result["receipt"] is None and observed == before


def test_same_process_instances_admit_only_one_competing_configuration(tmp_path):
    store, _, arguments = store_environment(tmp_path)
    def create(index):
        try:
            return NavigationPointStore(tmp_path).begin_configuration(
                "camera", "main", **{**arguments, "idempotency_key": f"apply-{index}"})
        except NavigationPointError as error:
            return error.code
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(create, range(2)))
    assert sum(isinstance(result, dict) for result in results) == 1
    assert len(store.snapshot("camera")["applications"]) == 1


def environment(tmp_path):
    app, points, source, camera, directory, _ = points_environment(tmp_path)
    sources = app.state.camera_source_panorama
    sources._pointer = SourcePanoramaService._pointer
    artifact = points.panorama._read(directory / "artifact.json")
    artifact["crop"] = CROP
    points.panorama._atomic(directory / "artifact.json", artifact)
    sources._artifact = lambda artifact_id: deepcopy(artifact)
    sources._public_artifact = MethodType(SourcePanoramaService._public_artifact, sources)
    writes = []

    async def update_pointer(camera_id, source_id, expected, replacement):
        if sources._pointer(source) != expected:
            raise HTTPException(409, {"code": "panorama_revision_conflict"})
        writes.append(deepcopy(replacement))
        source["metadata"]["panorama"] = deepcopy(replacement)

    sources._update_pointer = update_pointer
    sources.save_crop = MethodType(SourcePanoramaService.save_crop, sources)
    configuration = getattr(app.state, "camera_point_configuration", None)
    if configuration is None:
        configuration = register_panorama_point_configuration_routes(app, points)
    point = draft(persistence="absolute")
    points.store.save_draft("camera", "main", expected_revision=0,
                           binding=points.point_binding(source, points.panorama._source_artifact(
                               camera, source, ARTIFACT, 1, require_active=False)[0]), points=[point], crop=NEW_CROP)
    body = {"artifact_id": ARTIFACT, "revision": 1, "expected_revision": 1,
            "expected_crop_revision": 1, "idempotency_key": "apply-one"}
    return app, points, configuration, sources, source, writes, body


def test_apply_confirms_crop_and_draft_without_any_motion_or_inventory(tmp_path):
    app, points, _, _, source, writes, body = environment(tmp_path)
    with TestClient(app) as client:
        first = client.post(BASE + "/apply", json=body, headers={"x-deny": "core:camera:control"})
        assert first.status_code == 200, first.json()
        response = first.json()
        assert response["application"]["status"] == "applied" and response["application"]["applied_crop_revision"] == 2
        assert response["application"]["idempotency_key"] == body["idempotency_key"]
        assert response["artifact"]["crop"] == NEW_CROP and response["catalog"]["draft"]["revision"] == 1
        assert points.store.snapshot("camera")["jobs"] == {}
        revision = points.store.snapshot("camera")["revision"]
        assert client.post(BASE + "/apply", json=body).json() == response
        assert points.store.snapshot("camera")["revision"] == revision
        assert source["metadata"]["panorama"]["active"]["crop_revision"] == 2 and len(writes) == 1
        app.state.camera_onvif_capabilities.inspect.assert_not_awaited()


def test_apply_empty_draft_changes_only_crop(tmp_path):
    app, points, _, _, _, writes, body = environment(tmp_path)
    current = points.store.snapshot("camera")
    points.store.save_draft("camera", "main", expected_revision=current["revision"],
                           binding=current["drafts"]["main"]["binding"], points=[], crop=NEW_CROP)
    with TestClient(app) as client:
        response = client.post(BASE + "/apply", json={**body, "expected_revision": 2})
        assert response.status_code == 200, response.json()
        assert response.json()["catalog"]["draft"]["points"] == [] and len(writes) == 1


@pytest.mark.parametrize("failure", ["before_write", "after_write", "readback"])
def test_failed_response_reconciles_before_retry_and_never_replays_committed_crop(tmp_path, failure):
    app, points, configuration, sources, source, writes, body = environment(tmp_path)
    original_save, original_context = sources.save_crop, sources._context

    async def failed_context(*args):
        raise OSError("private endpoint must not leak")

    async def fail(*args, **kwargs):
        if failure != "before_write":
            await original_save(*args, **kwargs)
        if failure == "readback":
            sources._context = failed_context
        raise RuntimeError("secret must not leak")

    sources.save_crop = fail
    with TestClient(app) as client:
        response = client.post(BASE + "/apply", json=body)
        if failure == "after_write":
            assert response.status_code == 200, response.json()
        else:
            assert response.status_code == 503 and "secret" not in response.text and "private endpoint" not in response.text
            application = next(iter(points.store.snapshot("camera")["applications"].values()))
            assert application["status"] == "uncertain"
        sources.save_crop, sources._context = original_save, original_context
        configuration.store.recover_configurations()
        repeated = client.post(BASE + "/apply", json=body)
        assert repeated.status_code == 200, repeated.json()
        assert len(writes) == 1 and source["metadata"]["panorama"]["active"]["crop_revision"] == 2


def test_lost_receipt_recovers_without_crop_write_on_catalog_reconciliation(tmp_path, monkeypatch):
    app, points, configuration, sources, source, writes, body = environment(tmp_path)
    original = points.store._write
    def fail_receipt(state):
        if any(application["status"] == "applied" for application in state.get("applications", {}).values()):
            raise OSError("disk unavailable")
        original(state)
    monkeypatch.setattr(points.store, "_write", fail_receipt)
    with TestClient(app) as client:
        assert client.post(BASE + "/apply", json=body).status_code == 503
        assert len(writes) == 1 and source["metadata"]["panorama"]["active"]["crop_revision"] == 2
        monkeypatch.setattr(points.store, "_write", original)
        asyncio.run(configuration.reconcile_source(None, "camera", "main"))
        assert next(iter(points.store.snapshot("camera")["applications"].values()))["status"] == "applied"
        assert client.post(BASE + "/apply", json=body).status_code == 200 and len(writes) == 1


def test_intent_write_failure_prevents_crop_effect(tmp_path, monkeypatch):
    app, points, _, _, _, writes, body = environment(tmp_path)
    def fail(state):
        raise OSError("disk full")
    monkeypatch.setattr(points.store, "_write", fail)
    with TestClient(app) as client:
        assert client.post(BASE + "/apply", json=body).status_code == 503
        assert writes == [] and points.store.snapshot("camera").get("applications", {}) == {}


def test_candidate_promotion_between_observation_and_save_conflicts_without_mutation(tmp_path):
    app, points, _, sources, source, writes, body = environment(tmp_path)
    original_save = sources.save_crop
    async def promote(*args, **kwargs):
        pointer = source["metadata"]["panorama"]
        pointer["candidate"] = pointer.pop("active")
        return await original_save(*args, **kwargs)
    sources.save_crop = promote
    with TestClient(app) as client:
        response = client.post(BASE + "/apply", json=body)
        assert response.status_code == 409 and response.json()["detail"]["code"] == "point_configuration_conflict"
        assert not writes and source["metadata"]["panorama"]["candidate"]["crop"] == CROP
        assert next(iter(points.store.snapshot("camera")["applications"].values()))["status"] == "conflict"


def test_historical_retry_never_overwrites_newer_draft_or_effective_crop(tmp_path):
    app, points, _, _, source, writes, body = environment(tmp_path)
    with TestClient(app) as client:
        assert client.post(BASE + "/apply", json=body).status_code == 200
        state = points.store.snapshot("camera")
        points.store.save_draft("camera", "main", expected_revision=state["revision"],
                               binding=state["drafts"]["main"]["binding"], points=[], crop=CROP)
        response = client.post(BASE + "/apply", json=body)
        assert response.status_code == 409 and response.json()["detail"]["code"] == "point_configuration_superseded"
        assert len(writes) == 1 and source["metadata"]["panorama"]["active"]["crop"] == NEW_CROP


@pytest.mark.parametrize("permission", ["core:camera:read", "core:settings:write"])
def test_apply_authorization_precedes_intent(tmp_path, permission):
    app, points, _, _, _, writes, body = environment(tmp_path)
    with TestClient(app) as client:
        assert client.post(BASE + "/apply", json=body, headers={"x-deny": permission}).status_code == 403
        assert not writes and not points.store.snapshot("camera").get("applications", {})


def test_source_crop_cas_rejects_changed_pointer_even_when_crop_revision_matches(tmp_path):
    _, _, _, sources, source, writes, _ = environment(tmp_path)
    baseline = sources._pointer(source)
    source["metadata"]["panorama"]["candidate"] = source["metadata"]["panorama"].pop("active")
    with pytest.raises(HTTPException) as failure:
        asyncio.run(sources.save_crop(SimpleNamespace(headers={}), "camera", "main",
                    SavePanoramaCrop(artifact_id=ARTIFACT, expected_revision=1, crop=NEW_CROP), expected_pointer=baseline))
    assert failure.value.status_code == 409 and writes == []


def test_cancelled_apply_retains_retry_body_and_never_automatically_moves_or_writes(tmp_path):
    app, points, configuration, sources, _, writes, body = environment(tmp_path)
    original = sources.save_crop
    async def interrupted():
        entered = asyncio.Event()
        async def pending(*args, **kwargs):
            entered.set()
            await asyncio.Future()
        sources.save_crop = pending
        task = asyncio.create_task(configuration.apply(
            SimpleNamespace(headers={}), "camera", "main", ApplyPointConfiguration(**body)))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(interrupted())
    state = points.store.snapshot("camera")
    assert not writes and state["jobs"] == {}
    application = public_application(state, "main")
    assert application["status"] == "uncertain" and application["retry_request"] == body
    sources.save_crop = original
    with TestClient(app) as client:
        assert client.post(BASE + "/apply", json=application["retry_request"]).status_code == 200
        assert len(writes) == 1


def test_concurrent_duplicate_apply_runs_single_crop_write(tmp_path):
    _, _, configuration, sources, _, writes, body = environment(tmp_path)
    original = sources.save_crop
    async def delayed(*args, **kwargs):
        await asyncio.sleep(0)
        return await original(*args, **kwargs)
    sources.save_crop = delayed
    async def submit():
        return await asyncio.gather(*(configuration.apply(
            SimpleNamespace(headers={}), "camera", "main", ApplyPointConfiguration(**body)) for _ in range(2)))
    responses = asyncio.run(submit())
    assert responses[0] == responses[1] and len(writes) == 1
