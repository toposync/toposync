from __future__ import annotations

import copy
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from toposync_ext_cameras.panorama_navigation import (
    VisualNavigator,
    navigation_probe_observations,
    reference_probe_direction,
)
from toposync_ext_cameras.processing.panorama_mapping import _rotation_basis


def command(index=0, *, exact=False):
    start = 100.0 + 10 * index
    sequence = 10 + 20 * index

    def identity(number):
        return {"capture_instance": "stream", "generation": 1, "sequence": number}

    before = identity(sequence)
    return {
        "state": "observed",
        "axis": "tilt",
        "amount": -0.24,
        "speed": 0.1,
        "response_qualified": True,
        "stationary_verified": False,
        "velocity_updates": [],
        "motion_feedback_stop": None,
        "motion_match": {"verified": True, "support_scope": "distributed_scene", "overlap": 0.98},
        "response_before": {
            "rotation_matrix": cv2.Rodrigues(np.array([-0.04 * index, 0.0, 0.0]))[0].tolist(),
            "capture_evidence": before,
            "frame_received_monotonic": start,
            "recorded_monotonic": start + 0.05,
        },
        "response_after": {
            "rotation_matrix": cv2.Rodrigues(np.array([-0.04 * (index + 1), 0.0, 0.0]))[0].tolist(),
            "capture_evidence": identity(sequence + 10),
            "frame_received_monotonic": start + 0.8,
            "recorded_monotonic": start + 0.9,
        },
        "movement_observation": {
            "command_outcome": "accepted",
            "outcome": "capture_stable",
            "physical_state": "stopped",
            "stop_command_accepted": True,
            "requested_velocity": {"pan": 0.0, "tilt": -0.1},
            "command_receipt": {
                "command_id": f"move-{index}",
                "command_kind": "continuous_move",
                "accepted": True,
                "stale_after_execution": False,
                "command_started_monotonic": start + 0.2,
                "command_finished_monotonic": start + 0.3,
            },
            "stop_receipt": {
                "command_id": f"stop-{index}",
                "command_started_monotonic": start + 0.5,
                "command_finished_monotonic": start + 0.6,
            },
            "baseline": {
                **identity(sequence if exact else sequence + 1),
                "received_monotonic": start if exact else start + 0.1,
            },
            "precondition_reference": copy.deepcopy(before),
            "correction_precondition": {"verified": True, "overlap": 0.98, "displacement": 0.1},
        },
    }


@pytest.mark.parametrize("exact", [False, True])
def test_paired_directions_reuse_existing_selector_without_importing_gain(exact):
    records = [command(0, exact=exact), command(1, exact=exact)]
    if exact:
        for record in records:
            record["movement_observation"].pop("correction_precondition")
            record["movement_observation"].pop("precondition_reference")
    observations = navigation_probe_observations(records, now=120.0)
    assert len(observations) == 2
    target = _rotation_basis(np.eye(3)) @ np.array([0.0, 0.05, 1.0])
    assert reference_probe_direction("tilt", target, np.eye(3), observations) == -1
    assert reference_probe_direction("tilt", target, np.eye(3), observations[:1]) is None
    assert all("response" not in item for item in observations)
    records[0]["response_after"]["rotation_matrix"][0][0] = 123.0
    assert observations[0]["after_rotation"][0][0] != 123.0


@pytest.mark.parametrize(
    "invalid",
    [
        "uncertain",
        "stale_receipt",
        "missing_receipt",
        "no_stop",
        "stop_before_command",
        "frame_before_stop",
        "expired_before",
        "expired_after",
        "expired_history",
        "future_history",
        "generation",
        "sequence",
        "missing_identity",
        "precondition",
        "reference",
        "precondition_shift",
        "precondition_overlap",
        "stationary",
        "unqualified",
        "feedback",
        "velocity_updates",
        "speed",
        "two_axes",
        "direction",
        "rotation",
        "small_rotation",
        "large_rotation",
        "nonfinite",
        "boolean_time",
        "support",
        "interrupted",
    ],
)
def test_incomplete_or_inconsistent_pairs_do_not_choose_direction(invalid):
    value = command()
    movement = value["movement_observation"]
    now = 120.0
    if invalid == "uncertain":
        movement["command_outcome"] = "unconfirmed"
    elif invalid == "stale_receipt":
        movement["command_receipt"]["stale_after_execution"] = True
    elif invalid == "missing_receipt":
        movement.pop("command_receipt")
    elif invalid == "no_stop":
        movement["stop_command_accepted"] = False
    elif invalid == "stop_before_command":
        movement["stop_receipt"]["command_started_monotonic"] = 100.1
    elif invalid == "frame_before_stop":
        value["response_after"]["frame_received_monotonic"] = 100.4
    elif invalid == "expired_before":
        value["response_before"]["frame_received_monotonic"] = 98.0
    elif invalid == "expired_after":
        value["response_after"]["recorded_monotonic"] = 102.0
    elif invalid == "expired_history":
        now = 500.0
    elif invalid == "future_history":
        now = 99.0
    elif invalid == "generation":
        value["response_after"]["capture_evidence"]["generation"] = 2
    elif invalid == "sequence":
        value["response_after"]["capture_evidence"]["sequence"] = 9
    elif invalid == "missing_identity":
        value["response_before"]["capture_evidence"].pop("capture_instance")
    elif invalid == "precondition":
        movement.pop("correction_precondition")
    elif invalid == "reference":
        movement["precondition_reference"]["sequence"] = 8
    elif invalid == "precondition_shift":
        movement["correction_precondition"]["displacement"] = 2.0
    elif invalid == "precondition_overlap":
        movement["correction_precondition"]["overlap"] = 0.8
    elif invalid == "stationary":
        value["stationary_verified"] = True
    elif invalid == "unqualified":
        value["response_qualified"] = False
    elif invalid == "feedback":
        value["motion_feedback_stop"] = "target_lost"
    elif invalid == "velocity_updates":
        value["velocity_updates"] = [{"speed": 0.2}]
    elif invalid == "speed":
        value["speed"] = 0.2
    elif invalid == "two_axes":
        movement["requested_velocity"]["pan"] = 0.1
    elif invalid == "direction":
        value["amount"] = 0.24
    elif invalid == "rotation":
        value["response_after"]["rotation_matrix"] = np.zeros((3, 3)).tolist()
    elif invalid == "small_rotation":
        value["response_after"]["rotation_matrix"] = np.eye(3).tolist()
    elif invalid == "large_rotation":
        value["response_after"]["rotation_matrix"] = cv2.Rodrigues(np.array([0.4, 0.0, 0.0]))[
            0
        ].tolist()
    elif invalid == "nonfinite":
        movement["baseline"]["received_monotonic"] = float("nan")
    elif invalid == "boolean_time":
        value["response_after"]["recorded_monotonic"] = True
    elif invalid == "support":
        value["motion_match"]["support_scope"] = "localized_command_transition"
    elif invalid == "interrupted":
        value["state"] = "interrupted"
    assert navigation_probe_observations([value], now=now) == []


def test_duplicate_commands_cannot_count_as_independent_observations():
    first = command()
    assert navigation_probe_observations([first, copy.deepcopy(first)], now=120.0) == []


@pytest.mark.parametrize(
    "current",
    [
        {"capture_instance": "stream", "generation": 1, "sequence": 100},
        {"capture_instance": "other", "generation": 1, "sequence": 100},
        {"capture_instance": "stream", "generation": 2, "sequence": 100},
        {"capture_instance": "stream", "generation": 1, "sequence": 5},
        {},
    ],
)
def test_planner_uses_only_current_navigator_validated_history(monkeypatch, current):
    from toposync_ext_cameras import panorama_navigation as navigation

    monkeypatch.setattr(navigation.time, "monotonic", lambda: 120.0)
    navigator = VisualNavigator(
        SimpleNamespace(last_frame={"capture_evidence": current}),
        SimpleNamespace(probe_observations=[]),
    )
    navigator.trace = [command(0), command(1)]
    target = _rotation_basis(np.eye(3)) @ np.array([0.0, 0.05, 1.0])
    axis, amount, direction, approximation = navigator._probe_plan(
        target, {"rotation_matrix": np.eye(3)}, ["tilt"], np.array([0.0, 0.05]), True
    )
    if current == {"capture_instance": "stream", "generation": 1, "sequence": 100}:
        assert (axis, amount, direction, approximation) == ("tilt", -0.12, -1, None)
    else:
        assert (axis, amount, direction, approximation) == ("tilt", 0.12, None, None)
    assert navigator.response == {} and navigator.direction_responses == {}
    navigator.trace[1]["movement_observation"]["command_outcome"] = "unconfirmed"
    assert (
        navigator._probe_plan(
            target, {"rotation_matrix": np.eye(3)}, ["tilt"], np.array([0.0, 0.05]), True
        )[1]
        == 0.12
    )


@pytest.mark.parametrize("invalid_duplicate", [False, True])
def test_a_duplicate_identifier_is_not_rescued_by_a_missing_stop(invalid_duplicate):
    first = command()
    duplicate = copy.deepcopy(first)
    if invalid_duplicate:
        duplicate["movement_observation"].pop("stop_receipt")
    assert navigation_probe_observations([first, duplicate], now=120.0) == []


def test_contradictory_observations_keep_default_probe_direction():
    records = [command(0), command(1)]
    records[1]["response_after"]["rotation_matrix"] = np.eye(3).tolist()
    observations = navigation_probe_observations(records, now=120.0)
    assert len(observations) == 2
    target = _rotation_basis(np.eye(3)) @ np.array([0.0, 0.05, 1.0])
    assert reference_probe_direction("tilt", target, np.eye(3), observations) is None


@pytest.mark.parametrize(
    "axis,step,direction",
    [
        ("pan", [0.0, 0.04, 0.0], 1),
        ("tilt", [0.04, 0.0, 0.0], 1),
        ("tilt", [-0.04, 0.0, 0.0], -1),
    ],
)
def test_measured_direction_is_not_a_brand_or_axis_sign_assumption(axis, step, direction):
    records = [command(0), command(1)]
    for index, record in enumerate(records):
        record["axis"], record["amount"] = axis, direction * 0.24
        record["movement_observation"]["requested_velocity"] = {
            name: direction * 0.1 if name == axis else 0.0 for name in ("pan", "tilt")
        }
        record["response_before"]["rotation_matrix"] = cv2.Rodrigues(np.asarray(step) * index)[
            0
        ].tolist()
        record["response_after"]["rotation_matrix"] = cv2.Rodrigues(np.asarray(step) * (index + 1))[
            0
        ].tolist()
    observations = navigation_probe_observations(records, now=120.0)
    assert len(observations) == 2
    target = _rotation_basis(cv2.Rodrigues(np.asarray(step) * 2)[0])[:, 2]
    assert reference_probe_direction(axis, target, np.eye(3), observations) == direction


def test_unmodeled_axis_cannot_be_hidden_in_the_velocity_receipt():
    record = command()
    record["movement_observation"]["requested_velocity"]["roll"] = 0.2
    assert navigation_probe_observations([record], now=120.0) == []
