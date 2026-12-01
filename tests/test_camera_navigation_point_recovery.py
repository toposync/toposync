"""Original-framing recovery journals; no camera or network is used."""

from copy import deepcopy
from pathlib import Path
import time

import pytest

from toposync_ext_cameras.navigation_points import NavigationPointError, NavigationPointStore


def setup_recovery(tmp_path, *, absolute=False):
    store = NavigationPointStore(tmp_path)
    binding = {"artifact_id": "a" * 32, "artifact_revision": 1,
               "geometry": {"model_digest": "geometry"},
               "source_identity": {"source_id": "main", "profile_token": "profile", "node_token": "node"}}
    point = {"id": "b" * 32, "name": None, "persistence": "preset", "u": .25, "v": .5, "ray": [0, 0, 1]}
    snapshot = store.save_draft("camera", "main", expected_revision=0, binding=binding, points=[point])
    job = store.create_job("camera", "main", expected_revision=snapshot["revision"], idempotency_key="prepare",
                           kind="prepare", binding=binding, point_ids=[point["id"]])
    job = store.update_job("camera", job["id"], expected_revision=job["revision"], status="running",
                           phase="preparing", physical_state="stopped")
    record = {"owner_id": "native-original", "reference": {"initial_path": "original.jpg", "frame_sequence": 42}}
    if absolute:
        record["destination"] = absolute_destination()
    job = store.save_recovery("camera", job["id"], expected_revision=job["revision"], record=record)
    return store, job, record


def absolute_destination(**changes):
    return {"kind": "absolute", "role": "original", "pan": .25, "tilt": .1, "zoom": None,
            "space": "position-space", "zoom_space": None,
            "binding": {"node_token": "node", "profile_token": "profile"}, **changes}


def pending_original(**changes):
    return {"kind": "pending_preset", "role": "original", "owner_id": "native-original",
            "preset_name": "Pano O original", "baseline_tokens": ["existing"],
            "idempotency_key": "original-intent", "zoom": None,
            "binding": {"node_token": "node", "profile_token": "profile"}, **changes}


def current_job(store, job):
    return store.snapshot("camera")["jobs"][job["id"]]


def begin_original(store, job, **changes):
    return store.begin_recovery_creation("camera", job["id"], expected_revision=job["revision"],
        pending=pending_original(**changes), node_token="node", baseline_presets=[{"token": "existing", "name": "User"}])


def resolve_original(store, job, *, token="created", receipt_token=None):
    return store.reconcile_recovery_creation("camera", job["id"],
        presets=[{"token": token, "name": "Pano O original"}], receipt_token=receipt_token)


def return_evidence(**changes):
    return {"state": "observed", "physical_state": "stopped", "return_observed": True,
            "measurement": {"displacement": 2.0, "verified": True, "overlap": .99}, **changes}


def observed_return(store, job, **changes):
    return store.observe_recovery("camera", job["id"], expected_revision=current_job(store, job)["revision"],
        state="returned", physical_state="stopped", observed_at=time.time(), evidence=return_evidence(**changes))


def test_original_intent_is_durable_before_dispatch_and_restart_never_redispatches(tmp_path):
    store, job, _ = setup_recovery(tmp_path)
    first = begin_original(store, job)
    assert first["dispatch_allowed"] is True
    restarted = NavigationPointStore(tmp_path)
    recovered = restarted.recover_interrupted()[0]
    assert recovered["physical_state"] == "unknown"
    assert recovered["recovery"]["pending"] == pending_original()
    assert begin_original(restarted, job)["dispatch_allowed"] is False
    resolved = resolve_original(restarted, job)
    assert resolved["creation_status"] == "resolved"
    assert resolved["destination"]["zoom"] is None
    assert resolved["destination"]["preset_token"] == "created"
    assert "idempotency_key" not in resolved["destination"]
    assert current_job(restarted, job)["status"] in {"interrupted", "recovery_required"}
    point = next(iter(restarted.snapshot("camera")["points"].values()))
    assert point["resource"] is None and point["ownership"] == "none"


def test_failure_to_fsync_original_intent_leaves_no_dispatch_permission(tmp_path, monkeypatch):
    store, job, _ = setup_recovery(tmp_path)
    before = store.snapshot("camera")
    with monkeypatch.context() as patch:
        patch.setattr("toposync_ext_cameras.navigation_points.os.fsync", lambda _descriptor: (_ for _ in ()).throw(OSError("disk")))
        with pytest.raises(OSError):
            begin_original(store, job)
    assert store.snapshot("camera") == before
    assert begin_original(store, job)["dispatch_allowed"] is True


def test_original_inventory_order_can_change_without_changing_the_baseline(tmp_path):
    store, job, _ = setup_recovery(tmp_path)
    result = store.begin_recovery_creation("camera", job["id"], expected_revision=job["revision"],
        pending=pending_original(baseline_tokens=["first", "second"]), node_token="node",
        baseline_presets=[{"token": "second", "name": "Other"}, {"token": "first", "name": "User"}])
    assert result["dispatch_allowed"] is True


@pytest.mark.parametrize("presets", [[], [{"token": "existing", "name": "Pano O original"}],
    [{"token": "new-1", "name": "Pano O original"}, {"token": "new-2", "name": "Pano O original"}]])
def test_unresolved_original_blocks_queue_and_never_grants_another_dispatch(tmp_path, presets):
    store, job, _ = setup_recovery(tmp_path)
    begin_original(store, job)
    recovery = store.reconcile_recovery_creation("camera", job["id"], presets=presets)
    assert recovery["creation_status"] == "unresolved" and recovery["destination"] is None
    assert current_job(store, job)["status"] == "recovery_required"
    assert begin_original(store, job)["dispatch_allowed"] is False
    snapshot = store.snapshot("camera")
    with pytest.raises(NavigationPointError, match="point_preparation_busy"):
        store.create_job("camera", "main", expected_revision=snapshot["revision"], idempotency_key="another",
            kind="prepare", binding=job["binding"], point_ids=[job["items"][0]["point_id"]])


def test_conflicting_receipt_cannot_replace_the_resolved_original(tmp_path):
    store, job, _ = setup_recovery(tmp_path)
    begin_original(store, job)
    original = resolve_original(store, job, receipt_token="created")
    conflict = resolve_original(store, job, receipt_token="another")
    assert conflict["creation_status"] == "unresolved"
    assert conflict["resolved_token"] == "created"
    assert conflict["destination"] == original["destination"]
    with pytest.raises(NavigationPointError, match="point_recovery_unresolved"):
        observed_return(store, job)
    resolved = resolve_original(store, job, receipt_token="created")
    assert resolved["creation_status"] == "resolved"
    assert current_job(store, job)["status"] == "recovery_required"


@pytest.mark.parametrize("changes", [
    {"owner_id": "another-owner"}, {"role": "reference"}, {"baseline_tokens": []},
    {"binding": {"node_token": "another-node", "profile_token": "profile"}},
    {"binding": {"node_token": "node", "profile_token": "another-profile"}},
])
def test_original_creation_rejects_changed_owner_role_baseline_or_binding(tmp_path, changes):
    store, job, _ = setup_recovery(tmp_path)
    before = store.snapshot("camera")
    with pytest.raises(NavigationPointError):
        begin_original(store, job, **changes)
    assert store.snapshot("camera") == before


def test_absolute_original_is_immutable_and_does_not_create_a_preset(tmp_path):
    store, job, _ = setup_recovery(tmp_path)
    job = store.set_recovery_destination("camera", job["id"], expected_revision=job["revision"],
                                        destination=absolute_destination())
    assert job["recovery"]["pending"] is None and job["recovery"]["state"] == "prepared"
    before = store.snapshot("camera")
    with pytest.raises(NavigationPointError, match="point_recovery_conflict"):
        store.set_recovery_destination("camera", job["id"], expected_revision=job["revision"],
                                        destination=absolute_destination(pan=.7))
    assert store.snapshot("camera") == before


def test_preset_receipt_cannot_bypass_original_intent_or_substitute_its_optics(tmp_path):
    store, job, _ = setup_recovery(tmp_path)
    destination = {**pending_original(), "kind": "preset", "preset_token": "created"}
    with pytest.raises(NavigationPointError, match="point_recovery_unresolved"):
        store.set_recovery_destination("camera", job["id"], expected_revision=job["revision"], destination=destination)
    begin_original(store, job)
    resolved = resolve_original(store, job)
    with pytest.raises(NavigationPointError, match="point_recovery_unresolved"):
        store.set_recovery_destination("camera", job["id"], expected_revision=current_job(store, job)["revision"],
            destination={**resolved["destination"], "zoom": .5})


def test_cleanup_does_not_release_a_recovery_required_job(tmp_path):
    store, job, _ = setup_recovery(tmp_path, absolute=True)
    job = store.observe_recovery("camera", job["id"], expected_revision=job["revision"],
        state="interrupted", physical_state="unknown", checkpoint={"navigation_commands": [{"state": "pending"}]})
    assert job["status"] == "recovery_required" and job["physical_state"] == "unknown"
    job = observed_return(store, job)
    job = store.complete_recovery_cleanup("camera", job["id"], expected_revision=job["revision"])
    assert job["status"] == "recovery_required"
    assert job["recovery"]["cleanup_confirmed"] is True
    assert job["recovery"]["checkpoint"]["navigation_commands"][0]["state"] == "pending"


@pytest.mark.parametrize("changes", [
    {"state": "accepted"}, {"physical_state": "unknown"}, {"return_observed": False},
    {"measurement": {"displacement": 12.01, "maximum_error_pixels": 100, "verified": True, "overlap": .99}},
    {"measurement": {"displacement": -1, "verified": True, "overlap": .99}},
    {"measurement": {"displacement": float("nan"), "verified": True, "overlap": .99}},
    {"measurement": {"displacement": 1, "verified": False, "overlap": .99}},
    {"measurement": {"displacement": 1, "verified": True, "overlap": .84}},
    {"measurement": {"center_error_pixels": 1}}, {"measurement": {"center_error_pixels": -1}},
    {"measurement": {"center_error_pixels": float("nan")}},
])
def test_original_return_requires_observed_stopped_arrival_within_tolerance(tmp_path, changes):
    store, job, _ = setup_recovery(tmp_path, absolute=True)
    before = store.snapshot("camera")
    with pytest.raises(NavigationPointError):
        observed_return(store, job, **changes)
    assert store.snapshot("camera") == before
    with pytest.raises(NavigationPointError, match="point_recovery_unconfirmed"):
        store.complete_recovery_cleanup("camera", job["id"], expected_revision=job["revision"])


@pytest.mark.parametrize("displacement", [3.01, 11.8, 12])
def test_original_return_uses_same_framing_tolerance_as_prepared_destination(tmp_path, displacement):
    store, job, _ = setup_recovery(tmp_path, absolute=True)
    returned = observed_return(store, job,
        measurement={"displacement": displacement, "verified": True, "overlap": .99})
    assert returned["recovery"]["state"] == "returned"
    assert returned["recovery"]["cleanup_confirmed"] is False


def test_stop_observation_is_fresh_and_does_not_claim_original_return(tmp_path):
    store, job, _ = setup_recovery(tmp_path, absolute=True)
    with pytest.raises(NavigationPointError, match="point_stop_observation_required"):
        store.observe_recovery("camera", job["id"], expected_revision=job["revision"], state="stopped",
            physical_state="stopped", observed_at=time.time() - 6, evidence=return_evidence())
    job = store.observe_recovery("camera", job["id"], expected_revision=job["revision"], state="stopped",
        physical_state="stopped", observed_at=time.time(), evidence={"state": "observed", "physical_state": "stopped"})
    assert job["status"] == "running" and job["recovery"]["state"] == "stopped"
    with pytest.raises(NavigationPointError, match="point_recovery_unconfirmed"):
        store.complete_recovery_cleanup("camera", job["id"], expected_revision=job["revision"])


def test_next_session_requires_return_and_cleanup_then_archives_original(tmp_path):
    store, job, _ = setup_recovery(tmp_path, absolute=True)
    record = {"owner_id": "native-second", "reference": {"initial_path": "second.jpg"}}
    for should_return in (False, True):
        if should_return:
            job = observed_return(store, job)
        with pytest.raises(NavigationPointError, match="point_recovery_pending"):
            store.save_recovery("camera", job["id"], expected_revision=job["revision"], record=record)
    job = store.complete_recovery_cleanup("camera", job["id"], expected_revision=job["revision"])
    prior = deepcopy(job["recovery"])
    job = store.save_recovery("camera", job["id"], expected_revision=job["revision"], record=record)
    assert job["recovery"]["owner_id"] == "native-second"
    assert job["recovery_history"] == [prior]
    prior["reference"]["initial_path"] = "changed"
    assert current_job(store, job)["recovery_history"][0]["reference"]["initial_path"] == "original.jpg"


def test_same_point_owner_gets_a_new_original_only_after_verified_cleanup(tmp_path):
    store, job, record = setup_recovery(tmp_path, absolute=True)
    next_record = {"owner_id": record["owner_id"],
                   "reference": {"session_id": "second-attempt", "initial_path": "second/original.jpg"}}
    with pytest.raises(NavigationPointError, match="point_recovery_pending"):
        store.save_recovery("camera", job["id"], expected_revision=job["revision"], record=next_record)
    job = observed_return(store, job)
    job = store.complete_recovery_cleanup("camera", job["id"], expected_revision=job["revision"])
    job = store.save_recovery("camera", job["id"], expected_revision=job["revision"], record=next_record)
    assert job["recovery"]["destination"] is None
    assert job["recovery"]["cleanup_confirmed"] is False
    assert job["recovery"]["reference"] == next_record["reference"]
    assert job["recovery_history"][0]["destination"] == absolute_destination()
    assert begin_original(store, job)["dispatch_allowed"] is True


def test_observing_stop_after_restart_does_not_unlock_the_interrupted_job(tmp_path):
    store, job, _ = setup_recovery(tmp_path, absolute=True)
    recovered = store.recover_interrupted()[0]
    assert recovered["status"] == "interrupted" and recovered["physical_state"] == "unknown"
    job = store.observe_recovery("camera", job["id"], expected_revision=recovered["revision"],
        state="stopped", physical_state="stopped", observed_at=time.time(),
        evidence={"state": "observed", "physical_state": "stopped"})
    assert job["status"] in {"interrupted", "recovery_required"}
    snapshot = store.snapshot("camera")
    with pytest.raises(NavigationPointError, match="point_preparation_busy"):
        store.create_job("camera", "main", expected_revision=snapshot["revision"], idempotency_key="another",
            kind="prepare", binding=job["binding"], point_ids=[job["items"][0]["point_id"]])
    job = observed_return(store, job)
    job = store.complete_recovery_cleanup("camera", job["id"], expected_revision=job["revision"])
    assert job["status"] == "recovery_required"


def test_checkpoint_failure_preserves_previous_physical_evidence_and_revision(tmp_path, monkeypatch):
    store, job, _ = setup_recovery(tmp_path, absolute=True)
    before = store.snapshot("camera")
    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", lambda *_args: (_ for _ in ()).throw(OSError("disk")))
        with pytest.raises(OSError):
            store.observe_recovery("camera", job["id"], expected_revision=job["revision"],
                state="returning", physical_state="moving", checkpoint={"navigation_commands": [{"state": "pending"}]})
    assert store.snapshot("camera") == before
    job = store.observe_recovery("camera", job["id"], expected_revision=job["revision"],
        checkpoint={"navigation_commands": [{"state": "pending", "command": 1}]})
    restarted = NavigationPointStore(tmp_path)
    assert current_job(restarted, job)["recovery"]["checkpoint"]["navigation_commands"][0]["command"] == 1
    with pytest.raises(NavigationPointError, match="point_job_revision_conflict"):
        store.observe_recovery("camera", job["id"], expected_revision=job["revision"] - 1, checkpoint={})


def test_recovery_rejects_secrets_without_modifying_journal(tmp_path):
    store, job, _ = setup_recovery(tmp_path)
    before = store.snapshot("camera")
    with pytest.raises(NavigationPointError, match="point_secret_forbidden"):
        store.observe_recovery("camera", job["id"], expected_revision=job["revision"], checkpoint={"password": "private"})
    assert store.snapshot("camera") == before


def test_resumption_is_a_durable_revision_and_restart_does_not_reuse_old_stop(tmp_path):
    store, job, _ = setup_recovery(tmp_path, absolute=True)
    interrupted = store.recover_interrupted()[0]
    resuming = store.begin_resumption("camera", job["id"], expected_revision=interrupted["revision"])
    assert resuming["revision"] > interrupted["revision"]
    assert resuming["phase"] == "recovering" and resuming["resumption"]["status"] == "running"
    restarted = NavigationPointStore(tmp_path)
    recovered = restarted.recover_interrupted()[0]
    assert recovered["status"] == "recovery_required" and recovered["physical_state"] == "unknown"
    assert recovered["resumption"]["status"] == "interrupted"
    assert restarted.recover_interrupted() == []
    with pytest.raises(NavigationPointError, match="point_recovery_pending"):
        restarted.resume_job("camera", job["id"], expected_revision=recovered["revision"],
                             binding=job["binding"], stopped_observation_at=time.time())


def test_failed_resumption_publishes_error_without_unlocking_camera(tmp_path):
    store, job, _ = setup_recovery(tmp_path, absolute=True)
    interrupted = store.recover_interrupted()[0]
    resuming = store.begin_resumption("camera", job["id"], expected_revision=interrupted["revision"])
    failed = store.fail_resumption("camera", job["id"], error="point_recovery_timeout")
    assert failed["revision"] > resuming["revision"]
    assert failed["error"] == "point_recovery_timeout" and failed["status"] == "recovery_required"
    assert failed["resumption"]["status"] == "failed"
    state = store.snapshot("camera")
    with pytest.raises(NavigationPointError, match="point_preparation_busy"):
        store.create_job("camera", "main", expected_revision=state["revision"], idempotency_key="other",
            kind="prepare", binding=job["binding"], point_ids=["b" * 32])
