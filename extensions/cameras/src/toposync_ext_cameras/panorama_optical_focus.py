"""Evidence retained between two bounded operations. No camera or pipeline handles."""

from __future__ import annotations

from dataclasses import dataclass, replace

import numpy as np

from .panorama_capture import PanoramaCaptureError
from .panorama_navigation import MAXIMUM_LIVE_CENTER_ERROR_PIXELS, localized_axis_measurement
from .panorama_optical_decision import observed_rays
from .panorama_optical_geometry import optical_view
from .panorama_optical_navigation import ReturnReference
from .panorama_route_coverage import LensAlignment, framing_veto
from .processing.panorama_localization import frame_identity


@dataclass(frozen=True)
class OpticalFocus:
    context: dict
    control: dict
    pending: dict
    state: dict
    reservations: tuple[int, ...]
    reference: ReturnReference
    departure_zoom: np.ndarray
    arrival_zoom: np.ndarray
    arrival_alignment: LensAlignment
    magnification: float
    adopted_sequence: int = 0

    def matches(self, context, identifier):
        return self.context == context and self.state["event_focus_id"] == identifier

    def adopted(self, observation):
        """A newer frame may change whose interest is served, never the departure evidence."""
        frame = frame_identity(observation.capture_evidence)
        arrival = frame_identity(self.reference.endpoint["capture_evidence"])
        if (not frame or not arrival or frame[:2] != arrival[:2]
                or frame[2] <= max(arrival[2], self.adopted_sequence)):
            raise PanoramaCaptureError("frame_identity_unverified")
        event = observation.episode_id
        state = dict(self.state, occupancy_id=observation.target["occupancy_id"], subject_id=event, event_id=event)
        return replace(self, state=state, adopted_sequence=frame[2])

    def observe(self, localizer, observation):
        """The current pose can prove framing but never authorize a second leg from here."""
        location = observation.located
        measurement = localized_axis_measurement(self.reference.target, localizer.lens, location)
        if (observation.motion_epoch != self.reference.stop["motion_epoch"]
                or location.get("lens") != localizer.lens or not measurement
                or measurement["center_error_pixels"] > MAXIMUM_LIVE_CENTER_ERROR_PIXELS):
            raise PanoramaCaptureError("visual_origin_changed")
        subject = observation.target["subject_category"]
        view = optical_view(localizer=localizer, subject=subject, rays=observed_rays(observation),
                            pose=location, alignment=self.arrival_alignment)
        return dict(decision="observe", outbound_seconds=0., target_coverage=view["fraction"],
                    reason="optical_focus_outside" if framing_veto(view, subject) else "optical_focus_held")
