"""Physical resource identity is separate from qualified visual point bindings."""

import pytest
from copy import deepcopy

from test_camera_navigation_point_recovery import (
    begin_original,
    current_job,
    observed_return,
    resolve_original,
    setup_recovery,
)
from test_camera_navigation_points import binding, create_and_reconcile, evidence, node, pending, position, setup_job
from toposync_ext_cameras.navigation_points import created_resource_destination, unqualified_creation_target


def inventory(presets=None, **changes):
    return {"node_token": "node", "profile_tokens": ["profile"], "configuration_tokens": ["configuration"],
            "status": "consulted", "maximum_count": 3,
            "presets": presets if presets is not None else [
                {"token": "existing", "name": "User"}, {"token": "created", "name": "Pano O original"}], **changes}


@pytest.mark.parametrize("resolved", [False, True])
def test_original_temporary_uses_inventory_slot_without_becoming_a_point(tmp_path, resolved):
    store, job, _ = setup_recovery(tmp_path)
    begin_original(store, job)
    if resolved:
        resolve_original(store, job)
    state = store.merge_inventory("camera", [inventory()])
    resources = [point["resource"] for point in state["points"].values() if point.get("resource")]
    assert [resource["token"] for resource in resources] == ["existing"]
    node = state["inventories"]["node:node"]
    assert node["used_count"] == 2 and node["available_count"] == 1 and len(node["presets"]) == 2
    assert current_job(store, job)["recovery"]["cleanup_confirmed"] is False


@pytest.mark.parametrize("case", ["no_intent", "different_node", "baseline_token", "ambiguous_name", "conflicting_token"])
def test_name_alone_never_hides_an_external_preset(tmp_path, case):
    store, job, _ = setup_recovery(tmp_path)
    if case != "no_intent":
        begin_original(store, job)
    data = inventory()
    if case == "different_node":
        data["node_token"] = "different"
    elif case == "baseline_token":
        data["presets"] = [{"token": "existing", "name": "Pano O original"}]
    elif case == "ambiguous_name":
        data["presets"].append({"token": "other", "name": "Pano O original"})
    elif case == "conflicting_token":
        resolve_original(store, job, token="known")
    state = store.merge_inventory("camera", [data])
    resources = [point for point in state["points"].values() if point.get("resource")]
    assert len(resources) == len(data["presets"])
    assert all(point["ownership"] == "external" for point in resources)


def test_cleanup_confirmation_does_not_hide_later_external_token_reuse(tmp_path):
    store, job, _ = setup_recovery(tmp_path)
    begin_original(store, job)
    resolve_original(store, job)
    observed_return(store, job)
    store.complete_recovery_cleanup("camera", job["id"], expected_revision=current_job(store, job)["revision"])
    state = store.merge_inventory("camera", [inventory()])
    reused = next(point for point in state["points"].values() if (point.get("resource") or {}).get("token") == "created")
    assert reused["ownership"] == "external" and reused["origin"] == "camera_existing"


def test_final_created_resource_survives_before_visual_confirmation_without_becoming_ready(tmp_path):
    store, points, job = setup_job(tmp_path)
    target = points[0]
    destination, presets = create_and_reconcile(store, target, job)
    state = store.snapshot("camera")
    point = state["points"][target["id"]]
    assert point["resource"]["token"] == "2" and point["resource"]["present"] is True
    assert point["ownership"] == "toposync" and point["origin"] == "toposync_created"
    assert point["status"] == "unlocated" and point["destination"] is None and point["bindings"] == {}
    recovered_destination = created_resource_destination(state, target["id"])
    assert recovered_destination["preset_token"] == "2" and recovered_destination["owner_id"] == destination["owner_id"]
    assert "idempotency_key" not in recovered_destination
    assert unqualified_creation_target(state, target["id"], "main", binding()) == target
    merged = store.merge_inventory("camera", [node(presets)])
    created = [point for point in merged["points"].values() if (point.get("resource") or {}).get("token") == "2"]
    assert len(created) == 1 and created[0]["id"] == target["id"] and created[0]["ownership"] == "toposync"


@pytest.mark.parametrize("change", ["external", "missing", "different_token", "different_node", "different_name", "different_source", "different_binding"])
def test_reconciled_helpers_never_invent_ownership_or_coordinates(tmp_path, change):
    store, points, job = setup_job(tmp_path)
    target = points[0]
    create_and_reconcile(store, target, job)
    state = deepcopy(store.snapshot("camera"))
    point = state["points"][target["id"]]
    source, context = "main", binding()
    if change == "external":
        point["ownership"] = "external"
    elif change == "missing":
        point["resource"]["present"] = False
    elif change == "different_token":
        point["resource"]["token"] = "unrelated"
    elif change == "different_node":
        point["resource"]["node_token"] = "unrelated"
    elif change == "different_name":
        point["resource"]["name"] = "User renamed"
    elif change == "different_source":
        source = "other"
    else:
        context = binding(geometry={"model_digest": "changed"})
    assert unqualified_creation_target(state, target["id"], source, context) is None
    if change not in {"different_source", "different_binding"}:
        assert created_resource_destination(state, target["id"]) is None


def test_repeated_reconciliation_preserves_confirmed_point_and_revision(tmp_path):
    store, points, job = setup_job(tmp_path)
    target = points[0]
    destination, presets = create_and_reconcile(store, target, job)
    job = store.snapshot("camera")["jobs"][job["id"]]
    store.confirm_binding("camera", job["id"], target["id"], expected_revision=job["revision"],
                          position=position(target), destination=destination, evidence=evidence())
    before = store.snapshot("camera")["points"][target["id"]]
    store.reconcile_creation("camera", job["id"], target["id"], presets=presets)
    assert store.snapshot("camera")["points"][target["id"]] == before


def test_creating_replacement_does_not_invalidate_previous_ready_destination(tmp_path):
    store, points, job = setup_job(tmp_path, persistence="absolute")
    target = points[0]
    job = store.confirm_binding("camera", job["id"], target["id"], expected_revision=job["revision"],
        position=position(target), destination={"kind": "absolute", "pan": .1, "tilt": .2, "space": "absolute"},
        evidence=evidence())
    store.update_job("camera", job["id"], expected_revision=job["revision"], status="completed",
                     phase="complete", physical_state="stopped")
    target = {**target, "persistence": "preset"}
    state = store.snapshot("camera")
    state = store.save_draft("camera", "main", expected_revision=state["revision"], binding=binding(), points=[target])
    before = state["points"][target["id"]]
    replacement = store.create_job("camera", "main", expected_revision=state["revision"], idempotency_key="replace",
                                   kind="prepare", binding=binding(), point_ids=[target["id"]])
    replacement = store.update_job("camera", replacement["id"], expected_revision=replacement["revision"],
                                    status="running", phase="preparing", physical_state="stopped")
    replacement = store.update_item("camera", replacement["id"], target["id"], expected_revision=replacement["revision"],
                                     status="running", phase="preparing")
    create_and_reconcile(store, target, replacement)
    after = store.snapshot("camera")
    assert after["points"][target["id"]] == before
    assert after["jobs"][replacement["id"]]["items"][0]["creation"]["status"] == "resolved"


@pytest.mark.parametrize("refresh_before_reconcile", [False, True])
def test_creation_reuses_deleted_token_without_erasing_old_point(tmp_path, refresh_before_reconcile):
    store, points, job = setup_job(tmp_path)
    target = points[0]
    state = store.merge_inventory("camera", [node([{"token": "2", "name": "Old preset"}])])
    old_id = next(identifier for identifier, point in state["points"].items() if point.get("resource"))
    state = store.merge_inventory("camera", [node([])])
    retired = deepcopy(state["points"][old_id])
    intent = pending(target["id"])
    store.begin_creation("camera", job["id"], target["id"], expected_revision=job["revision"],
                         pending=intent, node_token="node-1", baseline_presets=[])
    presets = [{"token": "2", "name": intent["preset_name"]}]
    if refresh_before_reconcile:
        store.merge_inventory("camera", [node(presets)])
    resolved = store.reconcile_creation("camera", job["id"], target["id"], presets=presets, receipt_token="2")
    assert resolved["status"] == "resolved"
    job = store.snapshot("camera")["jobs"][job["id"]]
    store.confirm_binding("camera", job["id"], target["id"], expected_revision=job["revision"],
                          position=position(target), destination={**intent, "kind": "preset", "preset_token": "2"},
                          evidence=evidence())
    for _ in range(2):
        state = store.merge_inventory("camera", [node(presets)])
        assert state["points"][old_id] == retired
        live = [point for point in state["points"].values() if (point.get("resource") or {}).get("present")]
        assert len(live) == 1 and live[0]["id"] == target["id"]
        assert live[0]["status"] == "ready" and live[0]["ownership"] == "toposync"
