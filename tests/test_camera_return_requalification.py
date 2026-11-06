"""Finite pulse recovery simulations; no camera hardware is contacted."""

import asyncio
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import numpy as np
import pytest

from toposync_ext_cameras import panorama_navigation as navigation
from toposync_ext_cameras import panorama_scan as scan


def comparison(error):
    return {"verified": True, "support_scope": "distributed_scene", "overlap": .99,
            "displacement": abs(error), "shift_x": 0., "shift_y": error}


def recovery_fixture():
    def identity(sequence):
        return {"capture_instance": "original-session", "generation": 1, "sequence": sequence}

    trace = []
    for index, (before, after, amount) in enumerate(((24., 18., -.08), (18., 10., -.08), (10., 8.5, -.066)), 1):
        trace.append({"axis": "tilt", "kind": "probe" if index == 1 else "correction",
            "amount": amount, "pulse_seconds": abs(amount), "velocity": .1,
            "before_shift": [0., before], "after_shift": [0., after],
            "before_pixels": before, "after_pixels": after, "before_overlap": .99, "after_overlap": .99,
            "verified": True, "before_match_verified": True, "match_verified": True,
            "state": "observed", "modality": "visual_continuous", "return_epoch": "previous-return",
            "response_qualified": index < 3, "response_vector": [0., (after - before) / amount],
            "response_direction": -1, "response_velocity": .1, "correction_command_index": index,
            "reason": "visual_response_unavailable" if index == 3 else None,
            "expected_frame_evidence": identity(index), "after_frame_evidence": identity(index + 1),
            "motion_match": comparison(after - before)})
    scanner = SimpleNamespace(checkpoint={"return_corrections": trace, "return_correction_commands": deepcopy(trace),
        "return_correction_state": "rejected", "return_epoch": "explicit-resumption"},
        physical_state="stopped", capabilities={"velocity_supported": True, "axes": {"tilt": True}})
    return scanner, comparison(8.5)


@pytest.mark.parametrize("invalid", [None, "same_epoch", "missing_epoch", "moving", "unverified", "local_support",
    "view_changed", "budget", "uncertain", "different_axis", "different_speed", "different_duration",
    "same_duration", "reversal", "inconsistent", "missing_frame", "broken_chain", "too_variable",
    "overshoot", "already_requalified", "duplicate_command", "axis_unavailable", "nan", "malformed"])
def test_observed_pulse_requires_independent_local_evidence_and_remaining_budget(invalid):
    scanner, measured = recovery_fixture()
    trace = scanner.checkpoint["return_corrections"]
    if invalid == "same_epoch":
        scanner.checkpoint["return_epoch"] = "previous-return"
    elif invalid == "missing_epoch":
        scanner.checkpoint.pop("return_epoch")
    elif invalid == "moving":
        scanner.physical_state = "moving"
    elif invalid == "unverified":
        measured["verified"] = False
    elif invalid == "local_support":
        measured["support_scope"] = "banded_command_transition"
    elif invalid == "view_changed":
        measured.update(shift_y=10., displacement=10.)
    elif invalid == "budget":
        scanner.checkpoint["return_correction_commands"].append({"state": "observed", "axis": "tilt", "modality": "absolute"})
    elif invalid == "uncertain":
        trace[-1]["state"] = "planned"
    elif invalid == "different_axis":
        trace[0]["axis"] = "pan"
    elif invalid == "different_speed":
        trace[1]["velocity"] = .05
    elif invalid == "different_duration":
        trace[1]["amount"] = -.1
    elif invalid == "same_duration":
        trace[-1]["amount"] = -.08
    elif invalid == "reversal":
        trace[-1]["amount"] = .066
    elif invalid == "inconsistent":
        trace[-1]["reason"] = "visual_response_inconsistent"
    elif invalid == "missing_frame":
        trace[0].pop("after_frame_evidence")
    elif invalid == "broken_chain":
        trace[1]["expected_frame_evidence"]["capture_instance"] = "another-session"
    elif invalid == "too_variable":
        trace[0]["before_shift"] = [0., 21.]
    elif invalid == "overshoot":
        for item in trace[:2]:
            item["before_shift"] = [0., item["after_shift"][1] + 20.]
    elif invalid == "already_requalified":
        trace[0]["requalification"] = {"previous_epoch": "older"}
    elif invalid == "duplicate_command":
        trace[1]["correction_command_index"] = 1
    elif invalid == "axis_unavailable":
        scanner.capabilities["axes"]["tilt"] = False
    elif invalid == "nan":
        trace[0]["before_shift"][0] = float("nan")
    elif invalid == "malformed":
        trace[0]["before_shift"] = None
    result = navigation.observed_return_requalification(scanner, measured)
    if invalid:
        assert result is None
    else:
        assert result["amount"] == -.08
        assert result["predicted_errors_pixels"] == [2.5, .5]
        assert result["sample_commands"] == [1, 2]
        assert result["rejected_command"] == 3


@pytest.mark.parametrize("effect", [6., 8., 2., 0., -3., None, "view_changed"])
def test_requalification_spends_only_remaining_command_and_needs_observed_return(tmp_path, monkeypatch, effect):
    fixture, _ = recovery_fixture()
    if effect == 2.:
        # Requalification remains one-shot independently of the enclosing budget.
        monkeypatch.setattr(navigation, "MAXIMUM_FINE_CORRECTIONS", 8)
    checkpoint = fixture.checkpoint
    original = deepcopy(checkpoint["return_corrections"])
    checkpoint.update(initial_path="unused-reference.png", return_coarse_recalls={"previous-return": {"state": "observed"}},
                      return_coarse_recall={"epoch": "previous-return", "state": "observed"})
    scanner = scan._Scan(SimpleNamespace(), tmp_path, AsyncMock(), lambda: False, checkpoint)
    scanner.capabilities = fixture.capabilities
    scanner.saved_return = {"kind": "preset", "preset_token": "original"}
    scanner.last_frame = {"image": np.zeros((8, 8, 3), np.uint8), "capture_evidence": {"sequence": 1}}
    scanner.physical_state = "stopped"
    scanner.acquired = True
    scanner._persist = AsyncMock()
    scanner._emit = AsyncMock()
    scanner._private_image = lambda *_: np.zeros((8, 8, 3), np.uint8)
    scanner._move = AsyncMock(side_effect=AssertionError("A native recall would invalidate the observed residual"))
    current = [8.5]

    async def stopped(**kwargs):
        scanner.physical_state = "stop_unconfirmed" if effect is None else "stopped"
        if effect == "view_changed":
            current[0] = 12.

    async def pulse(axis, direction, seconds, **options):
        assert (axis, direction, seconds) == ("tilt", -1, .08)
        assert options["expected_frame"] is scanner.last_frame
        current[0] -= effect
        scanner.last_frame = {**scanner.last_frame, "capture_evidence": {"sequence": 2}}
        return {"frame": scanner.last_frame, "stationary": effect == 0, "match": comparison(-effect)}

    scanner._confirm_stop = stopped
    scanner._pulse = AsyncMock(side_effect=pulse)
    monkeypatch.setattr(scan, "_match", lambda *_: comparison(current[0]))
    monkeypatch.setattr(navigation, "_match", lambda *_: comparison(current[0]))
    asyncio.run(scanner._restore())
    scanner._move.assert_not_awaited()
    attempted = effect not in {None, "view_changed"}
    assert scanner._pulse.await_count == int(attempted)
    assert scanner.checkpoint["return_corrections"][:3] == original
    assert len(scanner.checkpoint["return_correction_commands"]) == (4 if attempted else 3)
    assert scanner.checkpoint["return_coarse_recalls"] == checkpoint["return_coarse_recalls"]
    assert (scanner.physical_state == "restored") == (effect in {6., 8.})
    if attempted:
        assert scanner.checkpoint["return_corrections"][-1]["requalification"]["rejected_command"] == 3
    assert navigation.observed_return_requalification(scanner, comparison(current[0])) is None
