from copy import deepcopy

import pytest
import numpy as np

from toposync_ext_cameras.panorama_native_coordinates import qualified_native_observation
from toposync_ext_cameras.panorama_native_coordinates import fit_native_projection, project_native_position
from toposync_ext_cameras.processing.panorama_mapping import _rotation_basis


def projection_observations(offset=0):
    observations = []
    for pan in (-.1, 0, .1):
        for tilt in (-.1, 0, .1):
            yaw = offset + pan
            rotation = np.array([[np.cos(yaw), 0, np.sin(yaw)], [0, 1, 0], [-np.sin(yaw), 0, np.cos(yaw)]]) @ np.array(
                [[1, 0, 0], [0, np.cos(tilt), -np.sin(tilt)], [0, np.sin(tilt), np.cos(tilt)]])
            observations.append({"qualified": True, "pan": pan, "tilt": tilt, "zoom": None, "zoom_space": "",
                                 "pan_tilt_space": "native", "rotation_matrix": rotation.tolist(),
                                 "lens": {"width": 960, "height": 540, "fx": 960, "fy": 960}})
    return observations


@pytest.mark.parametrize("offset", [0, np.pi - .01, -np.pi + .01])
@pytest.mark.parametrize("target", [(0., 0.), (.045, .035), (-.025, .075)])
def test_native_projection_stays_local_and_handles_panorama_seam(offset, target):
    observations = projection_observations(offset)
    model = fit_native_projection(observations)
    assert model is not None and model["sample_count"] == 9
    assert model["maximum_validation_error_pixels"] < 2
    position = {"pan": target[0], "tilt": target[1], "zoom": None, "zoom_space": "", "pan_tilt_space": "native"}
    projected = project_native_position(model, position)
    yaw, tilt = offset + target[0], target[1]
    rotation = np.array([[np.cos(yaw), 0, np.sin(yaw)], [0, 1, 0], [-np.sin(yaw), 0, np.cos(yaw)]]) @ np.array(
        [[1, 0, 0], [0, np.cos(tilt), -np.sin(tilt)], [0, np.sin(tilt), np.cos(tilt)]])
    expected = _rotation_basis(rotation)[:, 2]
    error = 960 * np.tan(np.arccos(np.clip(np.asarray(projected["ray"]) @ expected, -1, 1)))
    assert error < 2
    assert 0 <= projected["u"] < 1 and 0 <= projected["v"] <= 1
    assert project_native_position(model, {**position, "pan": .2}) is None
    assert project_native_position(model, {**position, "pan_tilt_space": "another"}) is None
    assert project_native_position(model, {**position, "zoom": .2}) is None


@pytest.mark.parametrize("failure", ["few", "duplicates", "conflicting_duplicate", "unqualified", "space", "lens",
                                    "nonfinite", "degenerate", "nonlinear", "axis_gap", "wide", "stationary_image", "jitter"])
def test_native_projection_does_not_invent_calibration(failure):
    observations = projection_observations()
    if failure == "few": observations = observations[:5]
    if failure == "duplicates": observations = observations[:3] * 3
    if failure == "conflicting_duplicate":
        observations.append({**deepcopy(observations[0]), "rotation_matrix": observations[-1]["rotation_matrix"]})
    if failure == "unqualified": observations[0]["qualified"] = False
    if failure == "space": observations[0]["pan_tilt_space"] = "other"
    if failure == "lens": observations[0]["lens"]["fx"] = 450
    if failure == "nonfinite": observations[0]["pan"] = float("nan")
    if failure == "degenerate":
        for index, item in enumerate(observations): item.update(pan=index, tilt=index)
    if failure == "nonlinear": observations[4]["rotation_matrix"] = observations[0]["rotation_matrix"]
    if failure == "axis_gap":
        for item in observations:
            if item["pan"] == .1: item["pan"] = 2
    if failure == "wide": observations[0]["rotation_matrix"] = projection_observations(np.pi)[0]["rotation_matrix"]
    if failure == "stationary_image":
        for item in observations: item["rotation_matrix"] = np.eye(3).tolist()
    if failure == "jitter":
        for item in observations:
            angle = item["pan"] / 100
            item["rotation_matrix"] = [[np.cos(angle), 0, np.sin(angle)], [0, 1, 0], [-np.sin(angle), 0, np.cos(angle)]]
    assert fit_native_projection(observations) is None


def observation():
    before = {"pan": .1, "tilt": .2, "zoom": None, "pan_tilt_space": "native-position",
              "zoom_space": "", "move_status": "IDLE", "error": "",
              "observed_monotonic": 10.1,
              "position_provenance": {"pan_tilt": {"source": "ONVIF.GetStatus", "space": "native-position",
                                                    "started_monotonic": 10., "observed_monotonic": 10.1}}}
    after = deepcopy(before)
    after["observed_monotonic"] = 10.6
    after["position_provenance"]["pan_tilt"].update(started_monotonic=10.5, observed_monotonic=10.6)
    frame = {"received_monotonic": 10.3, "capture_instance": "decoder", "generation": 2, "sequence": 5,
             "capture_evidence": {"source": "source", "frame": 5}}
    prior = {**frame, "sequence": 4, "received_monotonic": 9.9}
    located = {"rotation_matrix": [[1, 0, 0], [0, 1, 0], [0, 0, 1]],
               "capture_evidence": deepcopy(frame["capture_evidence"])}
    return dict(before=before, after=after, previous_frame=prior, frame=frame,
                located=located, physical_state="stopped", now=10.7)


@pytest.mark.parametrize("failure", [None, "missing_pan", "nonfinite", "changed_pan", "moving", "error",
                                    "space", "provenance", "old_frame", "old_pose", "unbracketed_before",
                                    "unbracketed_after", "generation", "instance", "sequence", "capture",
                                    "rotation", "zoom", "zoom_space", "slow_readback", "old_before", "physical_state"])
def test_native_observation_requires_bracketed_unchanged_onvif_pose(failure):
    value = observation()
    if failure == "missing_pan": value["before"]["pan"] = None
    if failure == "nonfinite": value["after"]["pan"] = float("nan")
    if failure == "changed_pan": value["after"]["pan"] += .001
    if failure == "moving": value["after"]["move_status"] = "MOVING"
    if failure == "error": value["before"]["error"] = "device error"
    if failure == "space": value["after"]["pan_tilt_space"] = "different"
    if failure == "provenance": value["before"]["position_provenance"]["pan_tilt"]["source"] = "estimated"
    if failure == "old_frame": value["now"] = 12
    if failure == "old_pose": value["after"]["observed_monotonic"] = 9
    if failure == "unbracketed_before": value["before"]["observed_monotonic"] = 10.4
    if failure == "unbracketed_after": value["after"]["position_provenance"]["pan_tilt"]["started_monotonic"] = 10.2
    if failure == "generation": value["frame"]["generation"] += 1
    if failure == "instance": value["frame"]["capture_instance"] = "other"
    if failure == "sequence": value["frame"]["sequence"] = 4
    if failure == "capture": value["located"]["capture_evidence"] = {"frame": 4}
    if failure == "rotation": value["located"]["rotation_matrix"][0][0] = 2
    if failure == "zoom": value["after"]["zoom"] = .5
    if failure == "zoom_space":
        value["before"]["zoom"] = value["after"]["zoom"] = .5
    if failure == "slow_readback":
        value["before"]["position_provenance"]["pan_tilt"]["started_monotonic"] = 8
    if failure == "old_before":
        value["before"]["observed_monotonic"] = 8.1
        value["before"]["position_provenance"]["pan_tilt"].update(started_monotonic=8, observed_monotonic=8.1)
    if failure == "physical_state": value["physical_state"] = "unknown"
    result = qualified_native_observation(**value)
    if failure:
        assert result is None
    else:
        assert result["pan"] == .1 and result["tilt"] == .2
        assert result["pan_tilt_space"] == "native-position"
        assert result["rotation_matrix"] == value["located"]["rotation_matrix"]
        assert result["capture_evidence"] == value["frame"]["capture_evidence"]
        assert result["qualified"] is True
