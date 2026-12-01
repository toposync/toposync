"""Short measured probes may skip a known ineffective first step, never import gain."""
import copy
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from test_camera_panorama_direction_observations import command
from toposync_ext_cameras.panorama_navigation import VisualNavigator
from toposync_ext_cameras.processing.panorama_mapping import _rotation_basis


@pytest.mark.parametrize("fault", [None, "stop", "corrective", "long", "old", "future", "far", "direction", "near", "unknown_direction"])
def test_short_probe_start_preserves_fresh_observation_and_capacity(monkeypatch, fault):
    import toposync_ext_cameras.panorama_navigation as module
    monkeypatch.setattr(module.time, "monotonic", lambda: 120.)
    monkeypatch.setattr(module.time, "time", lambda: 100000.)
    navigator = VisualNavigator(SimpleNamespace(), SimpleNamespace())
    record = {**command(), "kind": "probe"}
    if fault == "stop":
        record["movement_observation"]["stop_command_accepted"] = False
    elif fault == "corrective":
        record["kind"] = "correction"
    elif fault == "long":
        record["amount"] = -.6
    navigator.trace = [record]
    navigator.probe_starts = copy.deepcopy(navigator.observed_probe_starts())
    assert bool(navigator.probe_starts) is (fault not in {"stop", "corrective", "long"})
    if navigator.probe_starts:
        hint = navigator.probe_starts[0]
        if fault == "old":
            hint["observed_at"] -= 86401
        elif fault == "future":
            hint["observed_at"] += 1
        elif fault == "direction":
            hint["direction"] = 1
        elif fault == "far":
            hint["before_rotation"] = cv2.Rodrigues(np.array([.5, 0., 0.]))[0].tolist()
    navigator._probe_direction = lambda *args: None if fault == "unknown_direction" else -1
    target = _rotation_basis(np.eye(3)) @ np.array([0., .2, 1.])
    _, amount, _, prediction = navigator._probe_plan(target, {"rotation_matrix": np.eye(3).tolist()},
        ["tilt"], [0., .2], fault == "near")
    assert abs(amount) == (.24 if fault is None else .12)
    assert prediction is None and navigator.response == {} and navigator.pulse_capacity == {}


@pytest.mark.parametrize("changed", [None, "opposite", "near", "expired", "view", "already_probed"])
def test_known_duration_does_not_require_or_invent_a_direction_vote(monkeypatch, changed):
    import toposync_ext_cameras.panorama_navigation as module
    monkeypatch.setattr(module.time, "time", lambda: 100000.)
    navigator = VisualNavigator(SimpleNamespace(), SimpleNamespace())
    navigator._probe_direction = lambda *args: None
    navigator.probe_starts = [{"axis": "tilt", "direction": 1,
        "duration_seconds": .24, "observed_at": 99999.,
        "before_rotation": np.eye(3).tolist(), "after_rotation": np.eye(3).tolist()}]
    sample = navigator.probe_starts[0]
    if changed == "opposite": sample["direction"] = -1
    if changed == "expired": sample["observed_at"] = 0
    if changed == "view": sample["after_rotation"] = cv2.Rodrigues(np.array([.5, 0., 0.]))[0].tolist()
    if changed == "already_probed": navigator.probe_durations["tilt"] = .48
    target = _rotation_basis(np.eye(3)) @ np.array([0., .2, 1.])
    _, amount, direction, prediction = navigator._probe_plan(target,
        {"rotation_matrix": np.eye(3).tolist()}, ["tilt"], [0., .2], changed == "near")
    assert amount == (.24 if changed is None else .48 if changed == "already_probed" else .12)
    assert direction is None and prediction is None
    assert navigator.response == {} and navigator.pulse_capacity == {}
