"""Durable point contracts; these tests do not certify camera movement."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
import os
import threading
import time
import uuid

import pytest
from pydantic import ValidationError

from toposync_ext_cameras.navigation_points import (
    NavigationPointError,
    NavigationPointStore,
    PointDraft,
)


def binding(**changes):
    return {"artifact_id": "a" * 32, "artifact_revision": 1,
            "geometry": {"model_digest": "geometry-1"},
            "source_identity": {"source_id": "main", "lens": "wide", "node_token": "node-1",
                                "profile_token": "profile-1"}, **changes}


def draft(identifier=None, **changes):
    return {"id": identifier or uuid.uuid4().hex, "name": None, "persistence": "preset",
            "u": .25, "v": .5, "ray": [0, 0, 1], **changes}


def node(presets=None, **changes):
    return {"node_token": "node-1", "profile_tokens": ["profile-1"],
            "configuration_tokens": ["configuration-1"], "status": "consulted",
            "presets": presets if presets is not None else [{"token": "1", "name": "Existing"}],
            "maximum_count": 8, **changes}


def setup_job(tmp_path, *, persistence="preset", count=1):
    store = NavigationPointStore(tmp_path)
    points = [draft(persistence=persistence) for _ in range(count)]
    state = store.save_draft("camera", "main", expected_revision=0, binding=binding(), points=points)
    job = store.create_job("camera", "main", expected_revision=state["revision"], idempotency_key="request-1",
                           kind="prepare", binding=binding(), point_ids=[point["id"] for point in points])
    job = store.update_job("camera", job["id"], expected_revision=job["revision"], status="running",
                           phase="centralizing", physical_state="stopped", current_point_id=points[0]["id"])
    job = store.update_item("camera", job["id"], points[0]["id"], expected_revision=job["revision"],
                            status="running", phase="centralizing")
    return store, points, job


def pending(point_id):
    return {"kind": "pending_preset", "preset_name": "Pano " + point_id,
            "owner_id": "point-" + point_id, "binding": {"configuration_signature": "opaque"},
            "idempotency_key": "create-" + point_id, "preserve_zoom": True}


def evidence(**changes):
    return {"state": "observed", "physical_state": "stopped", "departure_observed": True,
            "return_observed": True, "native_measurement": {"center_error_pixels": 24.0},
            "measurement": {"center_error_pixels": 2.0}, **changes}


def position(point):
    return {key: point[key] for key in ("u", "v", "ray")}


def create_and_reconcile(store, point, job):
    intent = pending(point["id"])
    result = store.begin_creation("camera", job["id"], point["id"], expected_revision=job["revision"],
                                  pending=intent, node_token="node-1", baseline_presets=[{"token": "1", "name": "Existing"}])
    assert result["dispatch_allowed"] is True
    presets = [{"token": "1", "name": "Existing"}, {"token": "2", "name": intent["preset_name"]}]
    resolved = store.reconcile_creation("camera", job["id"], point["id"], presets=presets, receipt_token="2")
    assert resolved["status"] == "resolved"
    return {**intent, "kind": "preset", "preset_token": "2"}, presets


def test_snapshot_mutation_is_isolated_from_persisted_state_and_other_readers(tmp_path):
    store, points, _ = setup_job(tmp_path)
    before = store.snapshot("camera")
    changed = store.snapshot("camera")
    changed["points"][points[0]["id"]]["bindings"].clear()
    changed["jobs"].clear()
    assert store.snapshot("camera") == before
    assert NavigationPointStore(tmp_path).snapshot("camera") == before


def test_inventory_is_one_resource_per_node_not_profile_or_name(tmp_path):
    store = NavigationPointStore(tmp_path)
    first = node([{"token": "1", "name": "Same", "pan": .1, "tilt": -.2,
                   "pan_tilt_space": "space:pan-tilt"}])
    second = {**first, "profile_tokens": ["profile-2"], "configuration_tokens": ["configuration-2"]}
    state = store.merge_inventory("camera", [first, second])
    assert len(state["points"]) == 1
    point = next(iter(state["points"].values()))
    assert point["ownership"] == "external" and point["origin"] == "camera_existing"
    assert point["profile_tokens"] == ["profile-1", "profile-2"]
    assert point["resource"]["position"]["zoom"] is None
    assert point["resource"]["position"]["pan_tilt_space"] == "space:pan-tilt"
    assert point["status"] == "unlocated" and point["bindings"] == {} and point["destination"] is None
    repeated = store.merge_inventory("camera", [first, second])
    assert list(repeated["points"]) == [point["id"]]
    other_node = store.merge_inventory("camera", [{**first, "node_token": "node-2"}])
    assert len(other_node["points"]) == 2


def test_unknown_node_keeps_profiles_separate(tmp_path):
    store = NavigationPointStore(tmp_path)
    state = store.merge_inventory("camera", [node(node_token=None), node(node_token=None, profile_tokens=["other"])])
    assert len(state["points"]) == 2
    with pytest.raises(NavigationPointError, match="point_node_unidentified"):
        store.merge_inventory("camera", [node(node_token=None, profile_tokens=["one", "two"])])


@pytest.mark.parametrize("status", ["unknown", "contradictory"])
def test_failed_inventory_preserves_last_known_resources_and_marks_stale(tmp_path, status):
    store = NavigationPointStore(tmp_path)
    before = store.merge_inventory("camera", [node(maximum_count=1)])
    assert before["inventories"]["node:node-1"]["available_count"] == 0
    after = store.merge_inventory("camera", [node(presets=[], status=status)])
    assert after["points"] == before["points"]
    assert after["inventories"]["node:node-1"]["stale"] is True
    assert after["inventories"]["node:node-1"]["presets"] == before["inventories"]["node:node-1"]["presets"]
    missing = store.merge_inventory("camera", [node(presets=[])])
    assert next(iter(missing["points"].values()))["resource"]["present"] is False


def test_local_drafts_do_not_act_or_destroy_confirmed_resources(tmp_path):
    store = NavigationPointStore(tmp_path)
    state = store.merge_inventory("camera", [node()])
    identifier = next(iter(state["points"]))
    before = deepcopy(state["points"][identifier])
    crop = {"u_start": .8, "u_width": .4, "v_start": 0, "v_height": 1}
    state = store.save_draft("camera", "main", expected_revision=state["revision"], binding=binding(),
                             points=[draft(identifier, name="Local name")], crop=crop)
    assert state["points"][identifier]["name"] == "Local name"
    assert state["points"][identifier]["resource"] == before["resource"]
    assert state["points"][identifier]["ownership"] == "external"
    assert state["drafts"]["main"]["crop"] == crop
    assert state["jobs"] == {}
    with pytest.raises(NavigationPointError, match="point_revision_conflict"):
        store.save_draft("camera", "main", expected_revision=1, binding=binding(), points=[])


def test_job_status_reuses_only_the_unchanged_file(tmp_path, monkeypatch):
    store, _, job = setup_job(tmp_path)
    reads = []
    original = store._read

    def read(camera_id):
        reads.append(camera_id)
        return original(camera_id)

    monkeypatch.setattr(store, "_read", read)
    assert store.job_status("camera", job["id"]) == "running"
    assert store.job_status("camera", job["id"]) == "running"
    assert reads == ["camera"]
    other = NavigationPointStore(tmp_path)
    other.update_job("camera", job["id"], expected_revision=job["revision"],
                     status="stopping", phase="stopping", physical_state="stopped")
    assert store.job_status("camera", job["id"]) == "stopping"
    assert reads == ["camera", "camera"]


def test_job_status_detects_replacement_even_with_same_size_and_modification_time(tmp_path):
    store, _, job = setup_job(tmp_path)
    assert store.job_status("camera", job["id"]) == "running"
    path = store._path("camera")
    stat = path.stat()
    changed = path.read_text().replace('"status": "running"', '"status":"stopping"', 1)
    replacement = path.with_suffix(".replacement")
    replacement.write_text(changed)
    assert replacement.stat().st_size == stat.st_size
    os.utime(replacement, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    replacement.replace(path)
    assert store.job_status("camera", job["id"]) == "stopping"


@pytest.mark.parametrize("change", ["missing_job", "missing_file", "corrupt_file"])
def test_job_status_never_reuses_a_cached_status_after_store_failure(tmp_path, change):
    store, _, job = setup_job(tmp_path)
    assert store.job_status("camera", job["id"]) == "running"
    if change == "missing_job":
        state = store.snapshot("camera")
        del state["jobs"][job["id"]]
        store._write(state)
    elif change == "missing_file":
        store._path("camera").unlink()
    else:
        store._path("camera").write_text("{")
    code = "point_store_unreadable" if change == "corrupt_file" else "point_job_unavailable"
    with pytest.raises(NavigationPointError, match=code):
        store.job_status("camera", job["id"])


@pytest.mark.parametrize("changes", [{"u": 1}, {"v": 1.1}, {"ray": [0, 0, 2]}, {"u": float("nan")}])
def test_drafts_reject_noncanonical_or_nonfinite_positions(changes):
    with pytest.raises(ValidationError):
        PointDraft.model_validate(draft(**changes))


def test_job_is_idempotent_freezes_input_and_blocks_other_sources(tmp_path):
    store = NavigationPointStore(tmp_path)
    point = draft()
    state = store.save_draft("camera", "main", expected_revision=0, binding=binding(), points=[point])
    args = dict(expected_revision=state["revision"], idempotency_key="request", kind="prepare",
                binding=binding(), point_ids=[point["id"]])
    first = store.create_job("camera", "main", **args)
    first["items"][0]["input"]["u"] = .9
    again = store.create_job("camera", "main", **args)
    assert again["id"] == first["id"] and again["items"][0]["input"]["u"] == .25
    assert len(store.snapshot("camera")["jobs"]) == 1
    with pytest.raises(NavigationPointError, match="point_idempotency_conflict"):
        store.create_job("camera", "main", **{**args, "binding": binding(artifact_revision=2)})
    state = store.snapshot("camera")
    with pytest.raises(NavigationPointError, match="point_preparation_busy"):
        store.create_job("camera", "other", **{**args, "expected_revision": state["revision"], "idempotency_key": "another"})
    with pytest.raises(NavigationPointError, match="point_preparation_busy"):
        store.save_draft("camera", "main", expected_revision=state["revision"], binding=binding(), points=[])


def test_restart_does_not_repeat_uncertain_creation_or_claim_the_camera_stopped(tmp_path):
    store, points, job = setup_job(tmp_path)
    point = points[0]
    intent = pending(point["id"])
    args = dict(expected_revision=job["revision"], pending=intent, node_token="node-1", baseline_presets=[])
    first = store.begin_creation("camera", job["id"], point["id"], **args)
    assert first["dispatch_allowed"] is True
    restarted = NavigationPointStore(tmp_path)
    assert restarted.snapshot("camera")["jobs"][job["id"]]["status"] == "running"
    recovered = restarted.recover_interrupted()
    assert len(recovered) == 1
    assert recovered[0]["status"] == "recovery_required" and recovered[0]["physical_state"] == "unknown"
    assert restarted.begin_creation("camera", job["id"], point["id"], **args)["dispatch_allowed"] is False
    assert restarted.recover_interrupted() == []
    with pytest.raises(NavigationPointError, match="point_creation_unresolved"):
        restarted.resume_job("camera", job["id"], expected_revision=recovered[0]["revision"],
                             binding=binding(), stopped_observation_at=time.time())


def test_cancelled_request_survives_restart_and_cannot_affect_another_source(tmp_path):
    store = NavigationPointStore(tmp_path)
    assert store.cancel_job_request("camera", "main", "cancel-before-create") is None
    restarted = NavigationPointStore(tmp_path)
    before = restarted.snapshot("camera")
    with pytest.raises(NavigationPointError, match="point_job_unavailable"):
        restarted.cancel_job_request("camera", "other", "cancel-before-create")
    assert restarted.snapshot("camera") == before
    with pytest.raises(NavigationPointError, match="point_interrupted"):
        restarted.create_job("camera", "main", expected_revision=0, idempotency_key="cancel-before-create",
                             kind="prepare", binding=binding(), point_ids=["a" * 32])
    assert restarted.snapshot("camera") == before


@pytest.mark.parametrize("inventory", [[], [{"token": "1", "name": "name"}],
    [{"token": "2", "name": "name"}, {"token": "3", "name": "name"}]])
def test_reconciliation_requires_one_new_token_and_never_reissues_creation(tmp_path, inventory):
    store, points, job = setup_job(tmp_path)
    point = points[0]
    intent = {**pending(point["id"]), "preset_name": "name"}
    args = dict(expected_revision=job["revision"], pending=intent, node_token="node-1",
                baseline_presets=[{"token": "1", "name": "old"}])
    store.begin_creation("camera", job["id"], point["id"], **args)
    result = store.reconcile_creation("camera", job["id"], point["id"], presets=inventory)
    assert result["status"] == "unresolved"
    assert store.snapshot("camera")["jobs"][job["id"]]["status"] == "recovery_required"
    assert store.begin_creation("camera", job["id"], point["id"], **args)["dispatch_allowed"] is False


def test_resolved_creation_resumes_same_job_without_second_dispatch(tmp_path):
    store, points, job = setup_job(tmp_path)
    point = points[0]
    create_and_reconcile(store, point, job)
    recovered = store.recover_interrupted()[0]
    resumed = store.resume_job("camera", job["id"], expected_revision=recovered["revision"],
                               binding=binding(), stopped_observation_at=time.time())
    assert resumed["id"] == job["id"] and resumed["status"] == "queued"
    assert resumed["items"][0]["creation"]["resolved_token"] == "2"
    assert store.begin_creation("camera", job["id"], point["id"], expected_revision=1,
                                pending=pending(point["id"]), node_token="node-1", baseline_presets=[])["dispatch_allowed"] is False


def test_confirmation_requires_return_and_keeps_native_and_refined_errors(tmp_path):
    store, points, job = setup_job(tmp_path)
    point = points[0]
    destination, inventory = create_and_reconcile(store, point, job)
    # Inventory may arrive before worker confirmation. It must not create a duplicate physical point.
    store.merge_inventory("camera", [node(inventory)])
    current = store.snapshot("camera")["jobs"][job["id"]]
    confirmed = store.confirm_binding("camera", job["id"], point["id"], expected_revision=current["revision"],
                                      position=position(point), destination=destination, evidence=evidence())
    state = store.snapshot("camera")
    ready = state["points"][point["id"]]
    assert ready["origin"] == "toposync_created" and ready["ownership"] == "toposync"
    assert ready["destination"] == destination
    assert ready["bindings"]["main"][binding()["artifact_id"]]["evidence"]["native_measurement"]["center_error_pixels"] == 24
    assert ready["bindings"]["main"][binding()["artifact_id"]]["evidence"]["measurement"]["center_error_pixels"] == 2
    assert sum((item.get("resource") or {}).get("token") == "2" for item in state["points"].values()) == 1
    complete = store.update_job("camera", job["id"], expected_revision=confirmed["revision"],
                               status="completed", phase="complete", physical_state="stopped")
    assert complete["counts"]["ready"] == 1
    with pytest.raises(NavigationPointError, match="point_job_not_running"):
        store.update_job("camera", job["id"], expected_revision=complete["revision"],
                         status="running", phase="again", physical_state="stopped")


@pytest.mark.parametrize("changes", [
    {"physical_state": "unknown"}, {"return_observed": False}, {"departure_observed": False},
    {"state": "pending"}, {"measurement": {"center_error_pixels": 13}},
    {"measurement": {"center_error_pixels": True}}, {"measurement": []},
    {"native_measurement": None}, {"native_measurement": {"center_error_pixels": float("nan")}},
    {"purpose": "approach"}, {"verified": False}, {"arrival_verified": False},
])
def test_unconfirmed_return_cannot_promote_a_point(tmp_path, changes):
    store, points, job = setup_job(tmp_path, persistence="absolute")
    with pytest.raises(NavigationPointError, match="point_return_unconfirmed"):
        store.confirm_binding("camera", job["id"], points[0]["id"], expected_revision=job["revision"],
            position=position(points[0]), destination={"kind": "absolute", "pan": .1, "tilt": -.2, "space": "space"},
            evidence=evidence(**changes))
    assert store.snapshot("camera")["points"][points[0]["id"]]["status"] == "draft"


def test_absolute_destination_does_not_create_a_preset_or_invent_zoom(tmp_path):
    store, points, job = setup_job(tmp_path, persistence="absolute")
    destination = {"kind": "absolute", "pan": .1, "tilt": -.2, "space": "space:normalized",
                   "preserve_zoom": True, "binding": {"configuration_signature": "verified"}}
    store.confirm_binding("camera", job["id"], points[0]["id"], expected_revision=job["revision"],
                          position=position(points[0]), destination=destination, evidence=evidence())
    point = store.snapshot("camera")["points"][points[0]["id"]]
    assert point["origin"] == "local_position" and point["ownership"] == "none" and point["resource"] is None
    assert "zoom" not in point["destination"]


def test_recognizing_external_preset_does_not_grant_ownership(tmp_path):
    store = NavigationPointStore(tmp_path)
    state = store.merge_inventory("camera", [node()])
    identifier = next(iter(state["points"]))
    job = store.create_job("camera", "main", expected_revision=state["revision"], idempotency_key="recognize",
                           kind="recognize", binding=binding(), point_ids=[identifier])
    job = store.update_job("camera", job["id"], expected_revision=job["revision"], status="running",
                           phase="locating", physical_state="stopped")
    job = store.update_item("camera", job["id"], identifier, expected_revision=job["revision"], status="running", phase="locating")
    store.confirm_binding("camera", job["id"], identifier, expected_revision=job["revision"],
                          position=position(draft(identifier)), evidence=evidence(),
                          destination={"kind": "preset", "preset_token": "1", "preset_name": "Existing", "owner_id": "not-ownership"})
    point = store.snapshot("camera")["points"][identifier]
    assert point["origin"] == "camera_existing" and point["ownership"] == "external"
    same = store.invalidate_bindings("camera", "main", binding())
    assert same["points"][identifier]["bindings"]["main"][binding()["artifact_id"]]["status"] == "ready"
    changed = store.invalidate_bindings("camera", "main", binding(geometry={"model_digest": "different"}))
    assert changed["points"][identifier]["resource"] == point["resource"]
    assert changed["points"][identifier]["bindings"]["main"][binding()["artifact_id"]]["status"] == "needs_revalidation"


def test_missing_then_reused_token_does_not_keep_owned_identity(tmp_path):
    store, points, job = setup_job(tmp_path)
    destination, inventory = create_and_reconcile(store, points[0], job)
    current = store.snapshot("camera")["jobs"][job["id"]]
    store.confirm_binding("camera", job["id"], points[0]["id"], expected_revision=current["revision"],
                          position=position(points[0]), destination=destination, evidence=evidence())
    store.merge_inventory("camera", [node(presets=[])])
    state = store.merge_inventory("camera", [node(inventory)])
    point = state["points"][points[0]["id"]]
    assert point["ownership"] == "external" and point["destination"] is None
    assert point["bindings"]["main"][binding()["artifact_id"]]["status"] == "needs_revalidation"


def test_cannot_complete_pending_items_or_continue_after_stop_requested(tmp_path):
    store, points, job = setup_job(tmp_path)
    with pytest.raises(NavigationPointError, match="point_job_incomplete"):
        store.update_job("camera", job["id"], expected_revision=job["revision"],
                         status="completed", phase="complete", physical_state="stopped")
    job = store.update_job("camera", job["id"], expected_revision=job["revision"],
                           status="stopping", phase="stopping", physical_state="unknown")
    with pytest.raises(NavigationPointError, match="point_job_stopping"):
        store.update_job("camera", job["id"], expected_revision=job["revision"],
                         status="running", phase="again", physical_state="stopped")
    job = store.update_job("camera", job["id"], expected_revision=job["revision"],
                           status="failed", phase="stop_unconfirmed", physical_state="unknown")
    assert job["status"] == "recovery_required"


def test_disk_failure_before_replace_keeps_old_state_and_does_not_allow_dispatch(tmp_path, monkeypatch):
    store, points, job = setup_job(tmp_path)
    before = store.snapshot("camera")
    def failed_replace(*args):
        raise OSError("disk failure")
    monkeypatch.setattr(Path, "replace", failed_replace)
    with pytest.raises(OSError, match="disk failure"):
        store.begin_creation("camera", job["id"], points[0]["id"], expected_revision=job["revision"],
                             pending=pending(points[0]["id"]), node_token="node-1", baseline_presets=[])
    assert store.snapshot("camera") == before
    assert list(tmp_path.glob("*.tmp")) == []


def test_corrupt_state_is_not_treated_as_empty_or_overwritten(tmp_path):
    store = NavigationPointStore(tmp_path)
    store.merge_inventory("camera", [node()])
    path = next(tmp_path.glob("*.json"))
    path.write_text("not JSON")
    with pytest.raises(NavigationPointError, match="point_store_unreadable"):
        store.merge_inventory("camera", [node()])
    assert path.read_text() == "not JSON"


def test_concurrent_instances_preserve_job_progress_and_inventory(tmp_path):
    store, points, job = setup_job(tmp_path)
    other = NavigationPointStore(tmp_path)
    barrier = threading.Barrier(2)
    def progress():
        barrier.wait()
        return store.update_item("camera", job["id"], points[0]["id"], expected_revision=job["revision"],
                                 status="failed", phase="locating", error="no_match")
    def inventory():
        barrier.wait()
        return other.merge_inventory("camera", [node()])
    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.submit(progress), pool.submit(inventory)
        first.result()
        second.result()
    state = store.snapshot("camera")
    assert state["jobs"][job["id"]]["items"][0]["error"] == "no_match"
    assert len(state["points"]) == 2 and state["inventories"]["node:node-1"]["used_count"] == 1


def test_secrets_never_enter_point_state(tmp_path):
    store = NavigationPointStore(tmp_path)
    with pytest.raises(NavigationPointError, match="point_secret_forbidden"):
        store.save_draft("camera", "main", expected_revision=0,
                         binding=binding(source_identity={"credentials": {"password": "private"}}), points=[draft()])
    assert list(tmp_path.glob("*.json")) == []


def test_late_receipt_cannot_replace_previously_resolved_creation_identity(tmp_path):
    store, points, job = setup_job(tmp_path)
    point = points[0]
    create_and_reconcile(store, point, job)
    late = store.reconcile_creation("camera", job["id"], point["id"],
        presets=[{"token": "3", "name": pending(point["id"])["preset_name"]}], receipt_token="3")
    assert late["status"] == "unresolved" and late["resolved_token"] == "2"
    assert store.snapshot("camera")["jobs"][job["id"]]["status"] == "recovery_required"


def test_confirmation_cannot_change_the_frozen_target(tmp_path):
    store, points, job = setup_job(tmp_path, persistence="absolute")
    with pytest.raises(NavigationPointError, match="point_target_changed"):
        store.confirm_binding("camera", job["id"], points[0]["id"], expected_revision=job["revision"],
            position={"u": .1, "v": .9, "ray": [1, 0, 0]}, evidence=evidence(),
            destination={"kind": "absolute", "pan": .1, "tilt": -.2, "space": "space"})


@pytest.mark.parametrize("visual_optics", [False, True])
def test_candidate_preserves_active_observation_and_qualifies_its_own_optics(tmp_path, visual_optics):
    store = NavigationPointStore(tmp_path)
    state = store.merge_inventory("camera", [node()])
    identifier = next(iter(state["points"]))
    contexts = [binding(), binding(artifact_id="b" * 32, geometry={"model_digest": "candidate"})]
    destinations = []
    for index, context in enumerate(contexts):
        destination = {"kind": "preset", "preset_token": "1", "preset_name": "Existing", "preserve_zoom": True}
        if visual_optics:
            destination["optical_validation"] = {"mode": "visual_model", "model_sha256": ("a" if index == 0 else "b") * 64}
        destinations.append(destination)
        job = store.create_job("camera", "main", expected_revision=store.snapshot("camera")["revision"],
            idempotency_key=f"recognize-{index}", kind="recognize", binding=context, point_ids=[identifier])
        job = store.update_job("camera", job["id"], expected_revision=job["revision"],
            status="running", phase="visiting", physical_state="stopped")
        job = store.update_item("camera", job["id"], identifier, expected_revision=job["revision"],
            status="running", phase="visiting")
        job = store.confirm_binding("camera", job["id"], identifier, expected_revision=job["revision"],
            position=position(draft(identifier)), destination=destination,
            evidence=evidence(native_rotation_matrix=[[1, 0, 0], [0, 1, 0], [0, 0, 1]]))
        store.update_job("camera", job["id"], expected_revision=job["revision"],
            status="completed", phase="complete", physical_state="stopped")

    for context, destination in zip(contexts, destinations):
        references = store.prepared_references("camera", "main", context)
        assert len(references) == 1 and references[0]["destination"] == destination
    candidate_reference = store.prepared_references("camera", "main", contexts[1])[0]
    assert store.invalidate_reference(candidate_reference, "visual_correction_diverged")
    assert len(store.prepared_references("camera", "main", contexts[0])) == 1
    assert store.prepared_references("camera", "main", contexts[1]) == []
    store.merge_inventory("camera", [node(presets=[{"token": "1", "name": "Changed externally"}])])
    assert all(store.prepared_references("camera", "main", context) == [] for context in contexts)


def test_replacing_destination_invalidates_other_source_bindings(tmp_path):
    store, points, job = setup_job(tmp_path, persistence="absolute")
    point = points[0]
    confirmed = store.confirm_binding("camera", job["id"], point["id"], expected_revision=job["revision"],
        position=position(point), evidence=evidence(), destination={"kind": "absolute", "pan": 0, "tilt": 0, "space": "space"})
    store.update_job("camera", job["id"], expected_revision=confirmed["revision"],
                     status="completed", phase="complete", physical_state="stopped")
    other = draft(point["id"], persistence="absolute", u=.5, ray=[1, 0, 0])
    context = binding(source_identity={"source_id": "zoom", "lens": "zoom"})
    state = store.save_draft("camera", "zoom", expected_revision=store.snapshot("camera")["revision"],
                            binding=context, points=[other])
    next_job = store.create_job("camera", "zoom", expected_revision=state["revision"], idempotency_key="request-2",
                                kind="prepare", binding=context, point_ids=[point["id"]])
    next_job = store.update_job("camera", next_job["id"], expected_revision=next_job["revision"],
                                status="running", phase="centralizing", physical_state="stopped")
    next_job = store.update_item("camera", next_job["id"], point["id"], expected_revision=next_job["revision"],
                                 status="running", phase="centralizing")
    store.confirm_binding("camera", next_job["id"], point["id"], expected_revision=next_job["revision"],
        position=position(other), evidence=evidence(), destination={"kind": "absolute", "pan": .5, "tilt": 0, "space": "space"})
    saved = store.snapshot("camera")["points"][point["id"]]
    assert saved["bindings"]["main"][binding()["artifact_id"]]["status"] == "needs_revalidation"
    assert saved["bindings"]["zoom"][binding()["artifact_id"]]["status"] == "ready"


def test_restart_with_unknown_motion_blocks_a_new_job_even_without_creation(tmp_path):
    store, points, job = setup_job(tmp_path, persistence="absolute")
    interrupted = store.recover_interrupted()[0]
    assert interrupted["status"] == "interrupted" and interrupted["physical_state"] == "unknown"
    with pytest.raises(NavigationPointError, match="point_preparation_busy"):
        store.create_job("camera", "main", expected_revision=store.snapshot("camera")["revision"],
                         idempotency_key="request-2", kind="prepare", binding=binding(), point_ids=[points[0]["id"]])


def test_recognition_rejects_a_preset_from_another_node(tmp_path):
    store = NavigationPointStore(tmp_path)
    state = store.merge_inventory("camera", [node()])
    point_id = next(iter(state["points"]))
    with pytest.raises(NavigationPointError, match="point_node_binding_changed"):
        store.create_job("camera", "other", expected_revision=state["revision"], idempotency_key="recognize",
            kind="recognize", binding=binding(source_identity={"node_token": "node-2", "profile_token": "profile-2"}),
            point_ids=[point_id])


def test_creation_and_confirmation_cannot_switch_nodes(tmp_path):
    store, points, job = setup_job(tmp_path)
    point = points[0]
    with pytest.raises(NavigationPointError, match="point_node_binding_changed"):
        store.begin_creation("camera", job["id"], point["id"], expected_revision=job["revision"],
                             pending=pending(point["id"]), node_token="node-2", baseline_presets=[])
    destination, inventory = create_and_reconcile(store, point, job)
    destination["binding"]["node_token"] = "node-2"
    job = store.snapshot("camera")["jobs"][job["id"]]
    with pytest.raises(NavigationPointError, match="point_node_binding_changed"):
        store.confirm_binding("camera", job["id"], point["id"], expected_revision=job["revision"],
                              position=position(point), destination=destination, evidence=evidence())


def test_inventory_preserves_capability_context_even_when_initial_read_fails(tmp_path):
    store = NavigationPointStore(tmp_path)
    value = node(presets=[], status="unknown", capabilities_by_profile={"profile-1": {"absolute": True}},
                 queried_at=10, valid_until=20)
    state = store.merge_inventory("camera", [value])
    inventory = state["inventories"]["node:node-1"]
    assert inventory["profile_tokens"] == ["profile-1"]
    assert inventory["configuration_tokens"] == ["configuration-1"]
    assert inventory["capabilities_by_profile"]["profile-1"]["absolute"] is True
    assert inventory["queried_at"] == 10 and inventory["valid_until"] == 20
    before = store.snapshot("camera")
    store.snapshot("camera")
    assert store.snapshot("camera") == before


def test_rename_unlocated_preset_needs_no_fabricated_position(tmp_path):
    store = NavigationPointStore(tmp_path)
    state = store.merge_inventory("camera", [node()])
    point_id = next(iter(state["points"]))
    before = deepcopy(state["points"][point_id])
    saved = store.save_draft("camera", "main", expected_revision=state["revision"],
                            binding=binding(), points=[], names={point_id: "Local only"})
    point = saved["points"][point_id]
    assert point["name"] == "Local only" and point["bindings"] == {}
    assert point["status"] == "unlocated" and point["resource"] == before["resource"]
    assert saved["jobs"] == {}


def test_profile_binding_survives_late_node_discovery_but_rejects_other_profile(tmp_path):
    store = NavigationPointStore(tmp_path)
    state = store.merge_inventory("camera", [node()])
    point_id = next(iter(state["points"]))
    context = binding(source_identity={"geometry_identity": "geometry-v1:abc", "source_id": "main", "profile_token": "profile-1"})
    job = store.create_job("camera", "main", expected_revision=state["revision"], idempotency_key="recognize",
                           kind="recognize", binding=context, point_ids=[point_id])
    assert job["binding"] == context
    other = NavigationPointStore(tmp_path / "other")
    state = other.merge_inventory("camera", [node()])
    with pytest.raises(NavigationPointError, match="point_node_binding_changed"):
        other.create_job("camera", "main", expected_revision=state["revision"], idempotency_key="recognize",
            kind="recognize", binding=binding(source_identity={"profile_token": "different"}), point_ids=list(state["points"]))


@pytest.mark.parametrize("fault", [None, "source", "geometry", "profile", "node", "missing", "unready", "rotation", "missing_native_pose", "visual", "unobserved", "moving", "unverified", "measurement", "optics"])
def test_prepared_references_are_read_only_and_bound_to_observed_pose(tmp_path, fault):
    from toposync_ext_cameras.processing.panorama_mapping import _rotation_basis
    store, points, job = setup_job(tmp_path)
    point = points[0]
    destination, _ = create_and_reconcile(store, point, job)
    job = store.snapshot("camera")["jobs"][job["id"]]
    rotation = [[1, 0, 0], [0, 1, 0], [0, 0, 1]]
    store.confirm_binding("camera", job["id"], point["id"], expected_revision=job["revision"],
                          position=position(point), destination=destination,
                          evidence=evidence(observed_rotation_matrix=[[1, 0, 0], [0, -1, 0], [0, 0, -1]],
                                            native_rotation_matrix=rotation))
    state = store.snapshot("camera")
    saved = state["points"][point["id"]]
    linked = saved["bindings"]["main"][binding()["artifact_id"]]
    requested = binding()
    source = "main"
    if fault == "source":
        source = "other"
    elif fault == "geometry":
        requested["geometry"] = {"model_digest": "different"}
    elif fault == "profile":
        requested["source_identity"]["profile_token"] = "different"
    elif fault == "node":
        saved["resource"]["node_token"] = "different"
    elif fault == "missing":
        saved["resource"]["present"] = False
    elif fault == "unready":
        linked["status"] = "needs_revalidation"
    elif fault == "missing_native_pose":
        linked["evidence"].pop("native_rotation_matrix")
    elif fault == "rotation":
        linked["evidence"]["native_rotation_matrix"] = [[0, 0, 0]] * 3
    elif fault == "visual":
        linked["destination"]["kind"] = "visual"
    elif fault == "unobserved":
        linked["evidence"]["state"] = "pending"
    elif fault == "moving":
        linked["evidence"]["physical_state"] = "moving"
    elif fault == "unverified":
        linked["evidence"]["verified"] = False
    elif fault == "measurement":
        linked["evidence"]["measurement"] = []
    elif fault == "optics":
        linked["destination"]["preserve_zoom"] = False
    store._write(state)
    before = store.snapshot("camera")
    references = store.prepared_references("camera", source, requested)
    assert store.snapshot("camera") == before
    assert bool(references) is (fault is None)
    if references:
        reference = references[0]
        assert reference["ray"] == _rotation_basis(rotation)[:, 2].tolist()
        assert reference["revision"] == saved["revision"]
        assert reference["binding"] == requested
        reference["destination"]["preset_token"] = "changed"
        reference["binding"]["geometry"].clear()
        assert store.snapshot("camera") == before


@pytest.mark.parametrize("changed", [None, "revision", "binding", "destination"])
def test_reference_invalidation_is_source_local_and_rejects_stale_failure(tmp_path, changed):
    store, points, job = setup_job(tmp_path)
    point = points[0]
    destination, _ = create_and_reconcile(store, point, job)
    job = store.snapshot("camera")["jobs"][job["id"]]
    store.confirm_binding("camera", job["id"], point["id"], expected_revision=job["revision"],
                          position=position(point), destination=destination,
                          evidence=evidence(observed_rotation_matrix=[[1, 0, 0], [0, 1, 0], [0, 0, 1]], native_rotation_matrix=[[1, 0, 0], [0, 1, 0], [0, 0, 1]]))
    reference = store.prepared_references("camera", "main", binding())[0]
    state = store.snapshot("camera")
    saved = state["points"][point["id"]]
    saved["bindings"]["other"] = deepcopy(saved["bindings"]["main"])
    if changed == "revision":
        saved["revision"] += 1
    elif changed == "binding":
        saved["bindings"]["main"][binding()["artifact_id"]]["geometry"] = {"model_digest": "new"}
    elif changed == "destination":
        saved["bindings"]["main"][binding()["artifact_id"]]["destination"]["preset_token"] = "new"
    store._write(state)
    before = store.snapshot("camera")
    assert store.invalidate_reference(reference, "visual_native_reference_unconfirmed") is (changed is None)
    after = store.snapshot("camera")
    if changed:
        assert after == before
    else:
        updated = after["points"][point["id"]]
        assert updated["bindings"]["main"][binding()["artifact_id"]]["status"] == "needs_revalidation"
        assert updated["bindings"]["other"] == before["points"][point["id"]]["bindings"]["other"]
        assert updated["status"] == "ready"
        assert updated["ownership"] == saved["ownership"]
        assert updated["resource"] == saved["resource"]
        assert not store.invalidate_reference(reference, "late_failure")


@pytest.mark.parametrize("existing", ["ready", "other_geometry", "running", "none"])
def test_estimates_preserve_observed_bindings_and_active_preparation(tmp_path, existing):
    store = NavigationPointStore(tmp_path)
    state = store.merge_inventory("camera", [node()])
    point = next(iter(state["points"].values()))
    context = binding()
    if existing in {"ready", "other_geometry"}:
        point["bindings"].setdefault("main", {})[binding()["artifact_id"]] = {**context, "u": .25, "v": .5, "ray": [0, 0, 1],
                                     "status": "ready", "evidence": evidence()}
        if existing == "other_geometry": point["bindings"]["main"][binding()["artifact_id"]]["artifact_id"] = "f" * 32
        store._write(state)
    if existing == "running":
        store.create_job("camera", "main", expected_revision=state["revision"], binding=context,
                         idempotency_key="running", kind="recognize", point_ids=[point["id"]])
    before = store.snapshot("camera")
    projected = {"u": .5, "v": .5, "ray": [0, 0, 1],
                 "evidence": {"kind": "native_projection", "sample_count": 9, "maximum_validation_error_pixels": 1}}
    after = store.estimate_bindings("camera", "main", expected_revision=before["revision"],
                                    binding=context, estimates={point["id"]: projected})
    if existing != "none":
        assert after == before
    else:
        result = after["points"][point["id"]]
        assert result["bindings"]["main"][binding()["artifact_id"]]["status"] == "estimated"
        assert result["resource"] == point["resource"] and result["ownership"] == "external"
        assert result["destination"] is None
        assert not store.prepared_references("camera", "main", context)
        assert store.estimate_bindings("camera", "main", expected_revision=after["revision"],
            binding=context, estimates={point["id"]: projected}) == after
