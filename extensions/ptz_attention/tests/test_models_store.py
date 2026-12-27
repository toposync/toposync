from __future__ import annotations

import sqlite3
import json

import pytest
from pydantic import ValidationError

from toposync_ext_ptz_attention.models import (
    AttentionIntent,
    AttentionProfile,
    DeviceStatus,
    OpticalDestination,
)
from toposync_ext_ptz_attention.store import AttentionStore, DeviceProfileConflictError


def profile_payload(**overrides):  # noqa: ANN003, ANN201
    payload = {
        "id": "front_attention",
        "name": "Front attention",
        "mode": "shadow",
        "camera_id": "front",
        "source_id": "wide",
        "ptz_device_id": "front",
        "composition_id": "yard",
        "home_view_id": "home",
        "eligible_view_ids": ["home", "driveway"],
        "event_policies": [
            {
                "event_type": "person_near_vehicle",
                "enabled": True,
                "priority": 50,
                "preferred_view_id": "driveway",
            }
        ],
        "candidate_confirm_seconds": 0,
        "min_focus_seconds": 0,
        "close_grace_seconds": 0,
    }
    payload.update(overrides)
    return payload


def test_profile_is_strict_and_governs_event_policies() -> None:
    profile = AttentionProfile.model_validate(profile_payload())
    assert profile.event_policies[0].priority == 50
    assert profile.same_head_observer_acknowledged is False

    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        AttentionProfile.model_validate(profile_payload(raw_preset="vendor-token"))
    with pytest.raises(ValidationError, match="duplicate event policy"):
        AttentionProfile.model_validate(
            profile_payload(event_policies=[*profile_payload()["event_policies"]] * 2)
        )
    with pytest.raises(ValidationError, match="home_view_id must be included"):
        AttentionProfile.model_validate(
            profile_payload(mode="live_preset", eligible_view_ids=["driveway"])
        )
    with pytest.raises(ValidationError, match="distinct from home_view_id"):
        AttentionProfile.model_validate(
            profile_payload(mode="live_preset", eligible_view_ids=["home"])
        )
    with pytest.raises(ValidationError, match="ptz_device_id must equal camera_id"):
        AttentionProfile.model_validate(profile_payload(ptz_device_id="other-head"))


def optical_profile_payload(**overrides):
    return profile_payload(
        optical_point={"binding_id": "bound", "revision": 1, "zoom_source_id": "tele"},
        composition_id="", home_view_id="", eligible_view_ids=[], event_policies=[],
        same_head_observer_acknowledged=True, equal_priority_policy="keep_current",
    ) | overrides


@pytest.mark.parametrize("payload", [profile_payload(), optical_profile_payload()])
def test_legacy_profile_keeps_event_focus_absent(payload) -> None:
    profile = AttentionProfile.model_validate(payload)
    assert profile.event_focus is None
    assert "event_focus" not in profile.model_dump()
    assert "event_focus" not in json.loads(profile.model_dump_json())
    assert AttentionProfile.model_validate_json(profile.model_dump_json()) == profile


@pytest.mark.parametrize(("settings", "delay"), [
    ({}, 10.0), ({"min_redirect_seconds": 0}, 0.0), ({"min_redirect_seconds": 3600}, 3600.0)
])
def test_fixed_event_focus_is_opt_in_and_survives_restart(tmp_path, settings, delay) -> None:
    profile = AttentionProfile.model_validate(optical_profile_payload(event_focus=settings))
    assert profile.model_dump(mode="json")["event_focus"] == {"min_redirect_seconds": delay}
    path = tmp_path / "attention.sqlite3"
    store = AttentionStore(path)
    store.create_profile(profile, now=10)
    store.close()
    reopened = AttentionStore(path)
    assert reopened.get_profile(profile.id) == profile
    reopened.close()


@pytest.mark.parametrize("delay", [False, -1, 3601, float("nan"), float("inf"), "10"])
def test_invalid_event_focus_interval_is_rejected(delay) -> None:
    with pytest.raises(ValidationError, match="min_redirect_seconds"):
        AttentionProfile.model_validate(optical_profile_payload(event_focus={"min_redirect_seconds": delay}))


@pytest.mark.parametrize("payload", [
    profile_payload(), optical_profile_payload(follow_view_updates=True),
    optical_profile_payload(equal_priority_policy="newest_confirmed"),
])
def test_event_focus_requires_a_fixed_optical_subject(payload) -> None:
    with pytest.raises(ValidationError, match="optical"):
        AttentionProfile.model_validate(payload | {"event_focus": {}})


@pytest.mark.parametrize("revision, lost, expected", [
    ("a" * 64, True, True), ("invalid", True, False), ("a" * 64, 1, False),
    ("a" * 64, "true", False), ("a" * 64, False, False),
])
def test_only_a_verified_pipeline_flag_can_describe_a_parking_gap(revision, lost, expected):
    intent = AttentionIntent(
        key="key", event_id="one", profile_id="profile", ptz_device_id="front", event_type="car",
        pipeline_name="activity", node_id="attention", lifecycle="close", event_at=1, received_at=1,
        event_evidence={"pipeline_revision": revision, "parking_observation_lost": lost},
    )
    assert ("parking_observation_lost" in intent.event_evidence) is expected


def test_event_evidence_preserves_only_bounded_observation_metadata() -> None:
    fields = dict(key="key", event_id="one", profile_id="profile", ptz_device_id="front", event_type="car",
                  pipeline_name="activity", node_id="attention", lifecycle="update", event_at=1, received_at=1)
    evidence = dict(stopped_at=1.0, expires_at=601.0, observed_seconds=0, pipeline_revision="a" * 64,
                    dwell_seconds=5, member_decisions=["approved"])
    intent = AttentionIntent(**fields, event_evidence=evidence | {"unknown": "discard"})
    assert intent.event_evidence == evidence
    assert not AttentionIntent(**fields, event_evidence={"member_decisions": ["x" * 8192]}).event_evidence
    invalid = dict(stopped_at=True, expires_at=float("inf"), observed_seconds=-1, pipeline_revision={"path": "x"})
    assert AttentionIntent(**fields, event_evidence=invalid | {"dwell_seconds": 5}).event_evidence == {"dwell_seconds": 5}


def test_event_focus_marker_carries_a_typed_source_reference_and_public_reason() -> None:
    destination = dict(camera_id="front", source_id="wide", **optical_profile_payload()["optical_point"],
                       observation_id="observation", plan_id="plan", expires_at=20, decision="observe",
                       panorama_point={"x": .2, "y": .9})
    reference = dict(source_artifact_id="wide-v1", source_artifact_revision=1, geometry_digest="geometry")
    assert OpticalDestination(**destination).source_artifact_id is None
    assert OpticalDestination(**destination, **reference).model_dump(exclude_none=True) == destination | reference
    device = dict(ptz_device_id="front", profile_id="profile", state="FOCUSED", state_since=1)
    assert "event_focus" not in DeviceStatus(**device).public_payload()
    focus = dict(**reference, camera_id="front", source_id="wide", panorama_point=destination["panorama_point"],
                 event_key="key", event_id="one", subject_id="track", area_id="street", observed_seconds=2,
                 redirect_remaining_seconds=10, last_confirmed_at=11, reason="unqualified", stale=True)
    status = DeviceStatus(**device, event_focus=focus | {"reason": "unqualified:private diagnostic",
                                                        "occurrence_id": "private"})
    assert status.event_focus.occurrence_id == "private"
    assert "event_focus" not in status.public_payload()
    assert status.public_payload(include_event_focus=True)["event_focus"] == focus
    for invalid in ({"source_artifact_revision": True}, {"source_artifact_revision": 0},
                    {"panorama_point": {"x": 1.01, "y": 0}}, {"geometry_digest": ""}):
        with pytest.raises(ValidationError):
            OpticalDestination.model_validate(destination | reference | invalid)
        with pytest.raises(ValidationError):
            DeviceStatus(**device, event_focus=focus | invalid)


def test_store_persists_profiles_and_decisions_but_closes_live_sessions(tmp_path) -> None:
    path = tmp_path / "attention.sqlite3"
    store = AttentionStore(path)
    assert int(store._conn.execute("PRAGMA synchronous").fetchone()[0]) == 2
    profile = AttentionProfile.model_validate(profile_payload(same_head_observer_acknowledged=True))
    store.create_profile(profile, now=10)
    store.record_decision(
        ptz_device_id=profile.ptz_device_id,
        profile_id=profile.id,
        state="FOCUSED",
        action="shadow_focus",
        reason="candidate_confirmed",
        now=11,
    )
    store.start_session(
        ptz_device_id=profile.ptz_device_id,
        profile_id=profile.id,
        event_key="event-one",
        preset_token="preset-driveway",
        priority=50,
        now=12,
    )
    store.close()

    reopened = AttentionStore(path)
    assert reopened.get_profile(profile.id) == profile
    assert reopened.get_profile(profile.id).same_head_observer_acknowledged is True
    assert reopened.is_recovery_required(profile.ptz_device_id) is True
    decisions, cursor = reopened.list_decisions()
    assert cursor is None
    assert decisions[0].action == "shadow_focus"
    reopened.close()

    reopened_again = AttentionStore(path)
    assert reopened_again.is_recovery_required(profile.ptz_device_id) is True
    reopened_again.clear_recovery_required(profile.ptz_device_id)
    assert reopened_again.is_recovery_required(profile.ptz_device_id) is False
    reopened_again.close()

    connection = sqlite3.connect(path)
    row = connection.execute("SELECT outcome, ended_at FROM attention_session LIMIT 1").fetchone()
    connection.close()
    assert row is not None
    assert row[0] == "process_restarted"
    assert row[1] is not None


@pytest.mark.parametrize("ended", [False, True])
@pytest.mark.parametrize("recovery", [False, True])
def test_session_evidence_survives_close_or_restart_without_losing_recovery_policy(tmp_path, ended, recovery):
    path = tmp_path / "attention.sqlite3"
    store = AttentionStore(path)
    session_id = store.start_session(ptz_device_id="front", profile_id="attention",
        event_key="event", preset_token="", priority=50, now=0, recovery_on_restart=recovery,
        details={"source_id": "wide", "arrival_verified": False, "recovery_on_restart": not recovery})
    store.update_session(session_id, details={"arrival_verified": True,
        "command_to_arrival_ms": 400, "recovery_on_restart": not recovery})
    if ended:
        store.end_session(session_id, outcome="paused", now=1, details={"session_elapsed_ms": 1000})
        store.update_session(session_id, details={"source_id": "wrong"})
        store.end_session(session_id, outcome="wrong", now=2)
    store.close()
    reopened = AttentionStore(path)
    row = reopened._conn.execute("SELECT * FROM attention_session WHERE id = ?", (session_id,)).fetchone()
    details = json.loads(row["details_json"])
    assert row["started_at"] == 0
    assert row["outcome"] == ("paused" if ended else "process_restarted")
    assert details["source_id"] == "wide"
    assert details["arrival_verified"] is True
    assert details["command_to_arrival_ms"] == 400
    assert details["recovery_on_restart"] is recovery
    assert reopened.is_recovery_required("front") is (recovery and not ended)
    if ended:
        assert row["ended_at"] == 1
        assert details["session_elapsed_ms"] == 1000
    else:
        assert "session_elapsed_ms" not in details
    reopened.close()


def test_store_allows_only_one_profile_per_physical_device() -> None:
    store = AttentionStore(None)
    store.create_profile(AttentionProfile.model_validate(profile_payload()))
    with pytest.raises(DeviceProfileConflictError):
        store.create_profile(
            AttentionProfile.model_validate(
                profile_payload(id="other_profile", name="Other profile")
            )
        )
    store.close()


def test_invalid_persisted_profile_is_quarantined_from_runtime() -> None:
    store = AttentionStore(None)
    store._conn.execute(
        """
        INSERT INTO attention_profile(
          id, ptz_device_id, profile_json, revision, created_at, updated_at
        ) VALUES ('broken', 'broken', '{}', 1, 1, 1)
        """
    )
    assert store.list_profiles() == []
    assert store.get_profile("broken") is None
    store.close()
