from copy import deepcopy

import pytest

from toposync_ext_cameras.panorama_native_coordinates import qualified_native_observation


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
