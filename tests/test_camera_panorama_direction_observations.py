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
    diagnostic = {}
    assert reference_probe_direction("tilt", target, np.eye(3), observations, diagnostics=diagnostic) == -1
    assert diagnostic["reason"] == "qualified_direction" and diagnostic["votes"] == 2
    assert reference_probe_direction("tilt", target, np.eye(3), observations[:1], diagnostics=diagnostic) is None
    assert diagnostic["reason"] == "insufficient_observations" and diagnostic["votes"] == 1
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
    diagnostic = {}
    assert reference_probe_direction("tilt", target, np.eye(3), observations, diagnostics=diagnostic) is None
    assert diagnostic["reason"] == "contradictory_observations"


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


@pytest.mark.parametrize("scale,distortion", [(1, []), (2, [-0.1, 0.01, 0, 0, 0])])
@pytest.mark.parametrize("shift", [30.0, -30.0])
@pytest.mark.parametrize("axis,motor_sign", [("pan", 1), ("pan", -1), ("tilt", 1), ("tilt", -1)])
def test_return_direction_uses_same_optics_and_image_correspondence(monkeypatch, scale, distortion, shift, axis, motor_sign):
    import asyncio
    from unittest.mock import AsyncMock

    monkeypatch.setattr("toposync_ext_cameras.panorama_navigation.time.monotonic", lambda: 120.0)
    frame = {"image": np.zeros((540 * scale, 960 * scale, 3), np.uint8), "received_monotonic": 119.9,
        "capture_evidence": {"capture_instance": "stream", "generation": 1, "sequence": 100}}
    lens = {"width": 960 * scale, "height": 540 * scale, "fx": 800 * scale, "fy": 810 * scale,
        "cx": 480 * scale, "cy": 270 * scale, "distortion": distortion}
    scanner = SimpleNamespace(last_frame=frame, physical_state="stopped")
    navigator = VisualNavigator(scanner, SimpleNamespace(lens=lens, probe_observations=[]))
    navigator.trace = [command(0), command(1)]
    for index, record in enumerate(navigator.trace):
        record["axis"], record["amount"] = axis, motor_sign * .24
        record["movement_observation"]["requested_velocity"] = {axis: motor_sign * .1}
        step = np.array([0., .04, 0.]) if axis == "pan" else np.array([-.04, 0., 0.])
        record["response_before"]["rotation_matrix"] = cv2.Rodrigues(step * index)[0].tolist()
        record["response_after"]["rotation_matrix"] = cv2.Rodrigues(step * (index + 1))[0].tolist()
    navigator._locate_current = AsyncMock(return_value={"rotation_matrix": np.eye(3)})
    matching = {"verified": True, "support_scope": "distributed_scene", "overlap": .98,
        "analysis_size": [960, 540], "homography": [[1, 0, shift if axis == "pan" else 0], [0, 1, shift if axis == "tilt" else 0], [0, 0, 1]]}
    assert asyncio.run(navigator.return_probe_direction(axis, frame, matching)) == motor_sign * int(np.sign(shift))
    assert navigator.response == {} and navigator.direction_responses == {} and navigator.commands == 0


@pytest.mark.parametrize("failure", ["expired", "future", "moving", "changed_frame", "capture", "generation",
    "sequence", "history_age", "single", "overlap", "scope", "singular", "size", "outside", "lens", "localization", "slow_localization", "transformed_frame", "nan_time", "infinite_time"])
def test_return_direction_refuses_unbound_or_weak_evidence(monkeypatch, failure):
    import asyncio
    from unittest.mock import AsyncMock
    from toposync_ext_cameras.panorama_capture import PanoramaCaptureError

    monkeypatch.setattr("toposync_ext_cameras.panorama_navigation.time.monotonic", lambda: 120.0)
    frame = {"image": np.zeros((540, 960, 3), np.uint8), "received_monotonic": 119.9,
        "capture_evidence": {"capture_instance": "stream", "generation": 1, "sequence": 100}}
    lens = {"width": 960, "height": 540, "fx": 800, "fy": 810, "cx": 480, "cy": 270}
    scanner = SimpleNamespace(last_frame=frame, physical_state="stopped")
    navigator = VisualNavigator(scanner, SimpleNamespace(lens=lens, probe_observations=[]))
    navigator.trace = [command(0), command(1)]
    navigator._locate_current = AsyncMock(return_value={"rotation_matrix": np.eye(3)})
    matching = {"verified": True, "support_scope": "distributed_scene", "overlap": .98,
        "analysis_size": [960, 540], "homography": [[1, 0, 0], [0, 1, 30], [0, 0, 1]]}
    if failure in {"expired", "future"}:
        frame["received_monotonic"] = 118 if failure == "expired" else 121
    elif failure in {"nan_time", "infinite_time"}:
        frame["received_monotonic"] = float("nan") if failure == "nan_time" else float("-inf")
    elif failure == "moving":
        scanner.physical_state = "moving"
    elif failure == "changed_frame":
        async def changed():
            scanner.last_frame = dict(frame)
            return {"rotation_matrix": np.eye(3)}
        navigator._locate_current.side_effect = changed
    elif failure == "capture":
        frame["capture_evidence"]["capture_instance"] = "other"
    elif failure == "generation":
        frame["capture_evidence"]["generation"] = 2
    elif failure == "sequence":
        frame["capture_evidence"]["sequence"] = 1
    elif failure == "history_age":
        monkeypatch.setattr("toposync_ext_cameras.panorama_navigation.time.monotonic", lambda: 500.0)
        frame["received_monotonic"] = 499.9
    elif failure == "single":
        navigator.trace.pop()
    elif failure == "overlap":
        matching["overlap"] = .84
    elif failure == "scope":
        matching["support_scope"] = "localized_command_transition"
    elif failure == "singular":
        matching["homography"] = np.zeros((3, 3)).tolist()
    elif failure == "size":
        matching["analysis_size"] = [960, 100]
    elif failure == "outside":
        matching["homography"][1][2] = 1000
    elif failure == "lens":
        lens["width"] = 1920
    elif failure == "transformed_frame":
        frame["image_geometry"] = {"source_size": [960, 540], "transform": [[1, 0, 200], [0, 1, 0], [0, 0, 1]]}
    elif failure == "localization":
        navigator._locate_current.side_effect = PanoramaCaptureError("panorama_visual_localization_failed")
    elif failure == "slow_localization":
        async def slow():
            monkeypatch.setattr("toposync_ext_cameras.panorama_navigation.time.monotonic", lambda: 121.0)
            return {"rotation_matrix": np.eye(3)}
        navigator._locate_current.side_effect = slow
    if failure in {"expired", "future", "moving", "changed_frame", "localization", "slow_localization", "nan_time", "infinite_time"}:
        from toposync_ext_cameras.panorama_navigation import _ExpiredQualifiedFrame
        with pytest.raises(PanoramaCaptureError) as raised:
            asyncio.run(navigator.return_probe_direction("tilt", frame, matching))
        assert isinstance(raised.value, _ExpiredQualifiedFrame) == (failure in {"expired", "slow_localization"})
    else:
        assert asyncio.run(navigator.return_probe_direction("tilt", frame, matching)) is None


@pytest.mark.parametrize("mode", ["continuous", "relative", "rejected", "exhausted", "uncertain", "cancelled", "wrong_direction"])
def test_return_direction_cannot_extend_budget_or_replace_image_validation(monkeypatch, mode):
    import asyncio
    from unittest.mock import AsyncMock
    from toposync_ext_cameras import panorama_navigation as navigation

    frame = {"image": np.zeros((2, 2), np.uint8)}
    pulses = []
    checkpoint = {}
    if mode == "rejected":
        checkpoint["return_correction_state"] = "rejected"
    if mode == "exhausted":
        checkpoint["return_correction_commands"] = [{"state": "observed"}] * navigation.MAXIMUM_FINE_CORRECTIONS
    provider = AsyncMock(return_value=-1)
    if mode == "cancelled":
        provider.side_effect = asyncio.CancelledError()
    if mode == "uncertain":
        provider.return_value = None

    def match(*args):
        shift = (30 if mode == "wrong_direction" else 0) if pulses else 20
        return {"verified": True, "overlap": .98, "displacement": shift, "shift_x": 0, "shift_y": shift}

    async def pulse(axis, direction, amount, **kwargs):
        pulses.append((axis, direction, amount))
        assert kwargs["expected_frame"] is frame
        return {"frame": frame}

    monkeypatch.setattr(navigation, "_match", match)
    scanner = SimpleNamespace(checkpoint=checkpoint, physical_state="stopped", _pulse=pulse,
        capabilities={"axes": {"tilt": True}, "velocity_supported": mode != "relative"})
    operation = navigation.correct_reference(scanner, frame["image"], {"frame": frame}, direction_provider=provider)
    if mode == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(operation)
        assert not pulses
    else:
        asyncio.run(operation)
        if mode in {"rejected", "exhausted"}:
            assert not pulses
            provider.assert_not_awaited()
        else:
            guided = mode in {"continuous", "wrong_direction"}
            assert pulses == [("tilt", -1 if guided else 1, .08)]
            assert checkpoint["return_correction_state"] == ("rejected" if mode == "wrong_direction" else "complete")
            assert checkpoint["return_corrections"][0]["reference_probe_direction"] == (-1 if guided else None)
            if mode == "relative":
                provider.assert_not_awaited()


@pytest.mark.parametrize('change', ['none', 'expired', 'future', 'capture', 'generation', 'sequence', 'duplicate', 'missing_time'])
def test_direction_evidence_keeps_original_age_across_navigators(monkeypatch, change):
    monkeypatch.setattr('toposync_ext_cameras.panorama_navigation.time.monotonic', lambda: 120.)
    frame = {'capture_evidence': {'capture_instance': 'stream', 'generation': 1, 'sequence': 100}}
    first = VisualNavigator(SimpleNamespace(last_frame=frame), SimpleNamespace())
    first.trace = [command(0), command(1)]
    saved = first.observed_probe_directions()
    assert [item['observed_monotonic'] for item in saved] == [100.9, 110.9]
    current = copy.deepcopy(frame)
    if change == 'expired':
        monkeypatch.setattr('toposync_ext_cameras.panorama_navigation.time.monotonic', lambda: 420.)
    elif change == 'future':
        monkeypatch.setattr('toposync_ext_cameras.panorama_navigation.time.monotonic', lambda: 90.)
    elif change == 'capture':
        current['capture_evidence']['capture_instance'] = 'replacement'
    elif change == 'generation':
        current['capture_evidence']['generation'] = 2
    elif change == 'sequence':
        current['capture_evidence']['sequence'] = 1
    elif change == 'duplicate':
        saved += copy.deepcopy(saved)
    elif change == 'missing_time':
        for item in saved:
            item.pop('observed_monotonic')
    second = VisualNavigator(SimpleNamespace(last_frame=current), SimpleNamespace())
    second.prior_probe_observations = saved
    selected = second.observed_probe_directions()
    assert bool(selected) is (change in {'none', 'capture', 'generation', 'sequence'})
    target = _rotation_basis(np.eye(3)) @ np.array([0., .05, 1.])
    assert second._probe_direction('tilt', target, {'rotation_matrix': np.eye(3)}) == (-1 if change == 'none' else None)
    if selected:
        assert selected == saved
        selected[0]['before_rotation'][0][0] = 99
        assert saved[0]['before_rotation'][0][0] != 99
    assert second.commands == 0 and second.response == {} and second.trace == []


def test_transferred_direction_history_is_bounded_without_refreshing_timestamps(monkeypatch):
    from toposync_ext_cameras.panorama_navigation import MAXIMUM_NAVIGATION_COMMANDS

    monkeypatch.setattr('toposync_ext_cameras.panorama_navigation.time.monotonic', lambda: 120.)
    frame = {'capture_evidence': {'capture_instance': 'stream', 'generation': 1, 'sequence': 100}}
    navigator = VisualNavigator(SimpleNamespace(last_frame=frame), SimpleNamespace())
    observation = navigation_probe_observations([command()], now=120.)[0]
    navigator.prior_probe_observations = [{**observation, 'command_id': f'command-{index}'}
        for index in range(MAXIMUM_NAVIGATION_COMMANDS + 3)]
    retained = navigator.observed_probe_directions()
    assert len(retained) == MAXIMUM_NAVIGATION_COMMANDS
    assert retained[0]['command_id'] == 'command-3'
    assert all(item['observed_monotonic'] == 100.9 for item in retained)


@pytest.mark.anyio
@pytest.mark.parametrize("replacement", ["capture", "generation"])
@pytest.mark.parametrize("condition", ["valid", "not_localized", "stale", "moving", "replaced_frame",
    "replaced_result", "commands_changed", "mutated_identity", "failed_lookup", "cropped", "conflict", "single", "far", "expired_pair"])
async def test_replacement_reader_revalidates_direction_from_current_image(monkeypatch, replacement, condition):
    from unittest.mock import Mock
    from toposync_ext_cameras.panorama_capture import PanoramaCaptureError

    clock = [120.]
    monkeypatch.setattr("toposync_ext_cameras.panorama_navigation.time.monotonic", lambda: clock[0])
    frame = {"image": np.zeros((54, 96, 3), np.uint8), "received_monotonic": 119.9,
        "capture_evidence": {"capture_instance": "replacement" if replacement == "capture" else "stream",
            "generation": 2 if replacement == "generation" else 1, "sequence": 1}}
    scanner = SimpleNamespace(last_frame=frame, physical_state="stopped", checkpoint={}, _check=lambda: None)
    result = {"status": "localized", "rotation_matrix": np.eye(3).tolist()}
    localizer = SimpleNamespace(locate=Mock(return_value=result), probe_observations=[])
    navigator = VisualNavigator(scanner, localizer)
    navigator.prior_probe_observations = navigation_probe_observations([command(0), command(1)], now=120.)
    saved = copy.deepcopy(navigator.prior_probe_observations)
    if condition == "cropped":
        frame["image_geometry"] = {"source_size": [192, 108]}
    if condition == "far":
        result["rotation_matrix"] = cv2.Rodrigues(np.array([.5, 0., 0.]))[0].tolist()
    located = result if condition == "not_localized" else await navigator._locate_current()
    if condition == "stale":
        clock[0] = 121.1
    elif condition == "moving":
        scanner.physical_state = "moving"
    elif condition == "replaced_frame":
        scanner.last_frame = copy.deepcopy(frame)
    elif condition == "replaced_result":
        located = copy.deepcopy(located)
    elif condition == "commands_changed":
        navigator.commands += 1
    elif condition == "mutated_identity":
        frame["capture_evidence"]["sequence"] += 1
    elif condition == "failed_lookup":
        localizer.locate.side_effect = PanoramaCaptureError("panorama_visual_localization_failed")
        with pytest.raises(PanoramaCaptureError):
            await navigator._locate_current()
    elif condition == "conflict":
        navigator.prior_probe_observations[1]["direction"] *= -1
    elif condition == "single":
        navigator.prior_probe_observations.pop()
    elif condition == "expired_pair":
        clock[0] = 421.
        frame["received_monotonic"] = 420.9
        located = await navigator._locate_current()
    target = _rotation_basis(np.eye(3)) @ np.array([0., .05, 1.])
    assert navigator._probe_direction("tilt", target, located) == (-1 if condition == "valid" else None)
    assert navigator.response == {} and navigator.direction_responses == {} and navigator.probe_durations == {}
    if condition == "valid":
        # Caching preserves provenance; it never renames the reader or renews the observations.
        assert navigator.observed_probe_directions() == saved
