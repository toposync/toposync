"""Unknown preset visits use the same optical evidence gate as native arrivals."""

from copy import deepcopy
import time
from types import SimpleNamespace

import numpy as np
import pytest

from toposync_ext_cameras.panorama_capture import PanoramaCaptureError
from toposync_ext_cameras.panorama_navigation import validate_reference_visual_optics
from toposync_ext_cameras.processing.panorama_mapping import _rotation_basis


@pytest.mark.parametrize("failure", [None, "native_and_visual", "digest", "model", "old_frame", "capture",
                                     "moving", "quality", "missing_lens", "wrong_lens"])
def test_unknown_preset_optics_require_current_bound_geometry(failure):
    lens = {"width": 960, "height": 540, "fx": 650, "fy": 650, "cx": 479.5, "cy": 269.5}
    localizer = SimpleNamespace(lens=lens, model_digest="a" * 64)
    frame = {"image": np.zeros((540, 960), np.uint8), "received_monotonic": time.monotonic(),
             "capture_evidence": {"capture_instance": "test", "generation": 1, "sequence": 2}}
    scanner = SimpleNamespace(last_frame=frame, physical_state="stopped")
    located = {"rotation_matrix": np.eye(3).tolist(), "capture_evidence": deepcopy(frame["capture_evidence"]),
               "analysis_width": 960, "validation_matches": 20, "validation_p95_pixels": 1,
               "inlier_fraction": .9, "reference_id": "original"}
    destination = {"kind": "preset", "preserve_zoom": True,
                   "optical_validation": {"mode": "visual_model", "model_sha256": "a" * 64}}
    from_localization = failure != "missing_lens"
    if failure == "native_and_visual":
        destination["optical_state"] = {"position": 0}
    elif failure == "digest":
        destination["optical_validation"]["model_sha256"] = "invalid"
    elif failure == "model":
        localizer.model_digest = "b" * 64
    elif failure == "old_frame":
        frame["received_monotonic"] -= 2
    elif failure == "capture":
        located["capture_evidence"]["sequence"] -= 1
    elif failure == "moving":
        scanner.physical_state = "moving"
    elif failure == "quality":
        located["validation_p95_pixels"] = 9
    elif failure == "wrong_lens":
        located["lens"] = {**lens, "fx": 800}
    arguments = destination, localizer, scanner, _rotation_basis(np.eye(3))[:, 2], located
    if failure:
        with pytest.raises(PanoramaCaptureError):
            validate_reference_visual_optics(*arguments, from_localization=from_localization)
    else:
        evidence = validate_reference_visual_optics(*arguments, from_localization=True)
        assert evidence["state"] == "visual_compatible"
        assert evidence["model_sha256"] == localizer.model_digest
        assert evidence["capture_evidence"] == frame["capture_evidence"]
