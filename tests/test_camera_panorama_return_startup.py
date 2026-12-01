"""Return identification shares navigation's bounded startup behavior."""
import asyncio
from types import SimpleNamespace

import numpy as np
import pytest

from toposync_ext_cameras import panorama_navigation as navigation
from toposync_ext_cameras.panorama_capture import PanoramaCaptureError


@pytest.mark.parametrize('outcome', [
    'recovers', 'persistent', 'unverified', 'low_overlap', 'not_stopped',
    'relative_only', 'contradictory', 'not_stationary', 'interrupted', 'reference_drift', 'reversal', 'reversal_one_measurement',
])
def test_return_identifies_startup_only_from_stopped_causal_evidence(monkeypatch, outcome):
    shift = np.array([0., 30.])
    frame = {'image': np.zeros((1, 1), np.uint8), 'capture_evidence': {'sequence': 0}}
    pulses = []
    directions = []
    checkpoint = {}

    def match(*_):
        return {'verified': True, 'overlap': .97, 'displacement': float(np.linalg.norm(shift)),
                'shift_x': float(shift[0]), 'shift_y': float(shift[1])}

    async def pulse(axis, direction, seconds, **options):
        assert axis == 'tilt'
        assert direction == (-1 if outcome.startswith('reversal') and pulses else 1)
        assert options['expected_frame']['capture_evidence']['sequence'] == len(pulses)
        assert checkpoint['return_correction_commands'][-1]['state'] == 'planned'
        assert len(checkpoint['return_correction_commands']) == len(pulses) + 1
        pulses.append(seconds)
        directions.append(direction)
        if outcome == 'interrupted' and len(pulses) == 2:
            raise PanoramaCaptureError('capture_failed')
        startup = .08 if outcome == 'reversal_one_measurement' else .16
        delta = max(0., seconds - startup) * 80 if outcome == 'recovers' or outcome.startswith('reversal') else 0.
        if outcome.startswith('reversal') and len(pulses) == 1:
            delta = -3.
        shift[1] += 1.5 if outcome == 'reference_drift' else -delta
        return {'frame': {**frame, 'capture_evidence': {'sequence': len(pulses)}},
                'stationary': delta == 0 and outcome != 'not_stationary',
                'match': {'verified': outcome != 'unverified',
                          'overlap': .7 if outcome == 'low_overlap' else .97,
                          'displacement': 5. if outcome == 'contradictory' else abs(delta),
                          'shift_x': 0., 'shift_y': -delta}}

    monkeypatch.setattr(navigation, '_match', match)
    scanner = SimpleNamespace(checkpoint=checkpoint,
        physical_state='unknown' if outcome == 'not_stopped' else 'stopped',
        capabilities={'velocity_supported': outcome != 'relative_only', 'axes': {'tilt': True}},
        _pulse=pulse)
    if outcome == 'interrupted':
        with pytest.raises(PanoramaCaptureError, match='capture_failed'):
            asyncio.run(navigation.correct_reference(scanner, frame['image'], {'frame': frame}, maximum_error_pixels=12))
        assert pulses == [.08, .16]
        assert checkpoint['return_correction_state'] == 'failed'
    else:
        asyncio.run(navigation.correct_reference(scanner, frame['image'], {'frame': frame}, maximum_error_pixels=12))
        if outcome == 'recovers':
            assert pulses[:3] == [.08, .16, .32]
            assert len(pulses) == 4 and .16 < pulses[-1] <= pulses[-2]
            assert checkpoint['return_correction_state'] == 'complete'
            assert np.linalg.norm(shift) <= 12
            assert checkpoint['return_corrections'][-1]['prediction_basis'] == 'finite_response_with_startup'
            assert all(not row['response_qualified'] for row in checkpoint['return_corrections'][:2])
        elif outcome == 'reversal_one_measurement':
            assert pulses[:3] == [.08, .08, .16]
            assert directions == [1, -1, -1, -1]
            assert pulses[-1] <= .16, 'The opposite direction is not a second measured response'
            assert checkpoint['return_correction_state'] == 'budget_exhausted'
        elif outcome == 'reversal':
            assert pulses == [.08, .08, .16, .32]
            assert directions == [1, -1, -1, -1]
            assert checkpoint['return_correction_state'] == 'budget_exhausted'
            assert checkpoint['return_corrections'][-1]['response_qualified'] is True
        elif outcome == 'persistent':
            assert pulses == [.08, .16, .32, .48]
            assert checkpoint['return_correction_state'] == 'rejected'
            assert checkpoint['return_corrections'][-1]['reason'] == 'visual_response_unavailable'
            assert all(not row['response_qualified'] for row in checkpoint['return_corrections'])
        else:
            assert pulses == [.08]
            assert checkpoint['return_correction_state'] == 'rejected'
    assert len(checkpoint['return_correction_commands']) <= navigation.MAXIMUM_FINE_CORRECTIONS
    if outcome != 'recovers':
        count = len(pulses)
        asyncio.run(navigation.correct_reference(scanner, frame['image'], {'frame': frame}, maximum_error_pixels=12))
        assert len(pulses) == count, 'No restart may replay identification or renew the budget'


@pytest.mark.parametrize('limit', [.1, .16])
def test_startup_plan_never_crosses_the_observed_pulse_limit(limit):
    with pytest.raises(PanoramaCaptureError, match='visual_control_resolution_unverified'):
        navigation._startup_pulse_seconds(np.array([0., 30.]), np.array([0., -12.8]), .32, .16, limit)


@pytest.mark.parametrize("initial", [31., 35.])
@pytest.mark.parametrize("outcome", ["recovers", "persistent", "unverified", "not_stationary", "not_stopped", "interrupted"])
def test_return_identifies_fine_velocity_startup_without_reusing_coarse_gain(monkeypatch, outcome, initial):
    shift = [initial]
    pulses = []
    frame = {"image": np.zeros((1, 1), np.uint8)}

    def match(*_):
        return {"verified": True, "overlap": .97, "displacement": abs(shift[0]),
                "shift_x": shift[0], "shift_y": 0.}

    async def pulse(axis, direction, seconds, **options):
        speed = options.get("speed", .1)
        pulses.append((seconds, speed))
        if outcome == "interrupted" and len(pulses) == 3:
            raise PanoramaCaptureError("capture_failed")
        delta = seconds * 325 if speed == .1 else max(0., seconds - .05) * 80 if outcome == "recovers" else 0.
        shift[0] -= direction * delta
        if speed != .1 and outcome == "not_stopped":
            scanner.physical_state = "unknown"
        return {"frame": frame, "stationary": delta == 0 and outcome != "not_stationary",
                "match": {"verified": outcome != "unverified", "overlap": .97,
                          "displacement": abs(delta), "shift_x": -direction * delta, "shift_y": 0.}}

    scanner = SimpleNamespace(checkpoint={}, physical_state="stopped", _pulse=pulse, capabilities={
        "velocity_supported": True, "axes": {"pan": True}, "defaults": {"continuous": "normalized"},
        "spaces": {"continuous": [{"uri": "normalized", "normalized": True,
            "x": {"min": -1., "max": 1.}, "y": {"min": -1., "max": 1.}}]},
    })
    monkeypatch.setattr(navigation, "_match", match)
    if outcome == "interrupted":
        with pytest.raises(PanoramaCaptureError, match="capture_failed"):
            asyncio.run(navigation.correct_reference(scanner, frame["image"], {"frame": frame}))
        assert pulses == [(.08, .1), (.05, .025), (.1, .025)]
        assert scanner.checkpoint["return_correction_state"] == "failed"
    else:
        asyncio.run(navigation.correct_reference(scanner, frame["image"], {"frame": frame}))
    if outcome == "recovers":
        assert pulses == [(.08, .1), (.05, .025), (.1, .025)] + ([(.1, .025)] if initial == 35 else [])
        assert abs(shift[0]) <= 3
        assert scanner.checkpoint["return_correction_state"] == "complete"
    elif outcome == "persistent":
        assert pulses == [(.08, .1), (.05, .025), (.1, .025), (.15, .025)]
        assert scanner.checkpoint["return_correction_state"] == "rejected"
    elif outcome != "interrupted":
        assert pulses == [(.08, .1), (.05, .025)]
        assert scanner.checkpoint["return_correction_state"] == "rejected"
    assert all(entry["expected_shift_delta"] is None for entry in scanner.checkpoint["return_corrections"][1:3])
    assert len(pulses) <= navigation.MAXIMUM_FINE_CORRECTIONS
    count = len(pulses)
    asyncio.run(navigation.correct_reference(scanner, frame["image"], {"frame": frame}))
    assert len(pulses) == count


@pytest.mark.parametrize("samples,limit,expected", [(0, .48, .3), (1, .48, .3), (2, .48, .48), (2, .24, .24)])
def test_startup_extrapolation_requires_repeated_response_in_the_same_direction(samples, limit, expected):
    # C20: a 0.30 s response must not immediately justify the divergent 0.48 s command.
    before = np.array([.005999066553689299, .03211107439070976])
    after = np.array([.005959300638498024, .0247567454258917])
    duration = navigation._startup_pulse_seconds(after, after - before, .3, .15, limit,
        qualified_samples=samples)
    assert duration == pytest.approx(expected)
