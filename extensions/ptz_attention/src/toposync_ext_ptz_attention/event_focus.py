"""A focus is a place of interest. Observations and motor commands have shorter lives."""

from __future__ import annotations

from dataclasses import dataclass, field

from . import optical_point, routes
from .models import AttentionIntent, AttentionProfile, EventFocusStatus, ResolvedTarget


def interest(intent: AttentionIntent) -> tuple[str, ...]:
    # A new local track near the same parked vehicle cannot reset the motor timer.
    return (intent.pipeline_name, intent.node_id, intent.occupancy_id, intent.subject_category)


def same_member(previous: AttentionIntent, current: AttentionIntent) -> bool:
    if optical_point.same_subject(previous, current):
        return True
    # Parking already proved the unique correspondence of a vehicle on the map.
    # It cannot prove the identity of a person from the vehicle's location.
    before = previous.target.optical_observation if previous.target else None
    after = current.target.optical_observation if current.target else None
    return bool(before and after and before.subject_category == after.subject_category == "car"
                and before.area_id == after.area_id and before.occupancy_id == after.occupancy_id)


def expiry(intent: AttentionIntent) -> float:
    if intent.subject_category != "car":
        return float("inf")
    data = intent.event_evidence
    stopped, expires = data.get("stopped_at"), data.get("expires_at")
    if not stopped or not expires or not stopped <= intent.event_at < expires <= stopped + 600:
        return 0.
    return expires


@dataclass
class FocusHistory:
    """Per-head redirect deadlines survive event and plan replacement."""
    redirects: dict[tuple[str, ...], float] = field(default_factory=dict)
    reacquire_until: float = 0.

    def sent(self, profile: AttentionProfile, intent: AttentionIntent, now: float):
        self.redirects = {key: end for key, end in self.redirects.items() if end > now}
        self.redirects[interest(intent)] = now + profile.event_focus.min_redirect_seconds

    def remaining(self, intent: AttentionIntent, now: float) -> float:
        return max(0., self.redirects.get(interest(intent), now) - now)

    def marker(self, intent: AttentionIntent, resolved: ResolvedTarget | None, *, now: float,
               wall: float, stale: bool, reason: str) -> EventFocusStatus | None:
        destination = resolved.optical_point if resolved else None
        sample = intent.target.optical_observation if intent.target else None
        if not (sample and destination and destination.panorama_point and destination.source_artifact_id
                and destination.source_artifact_revision and destination.geometry_digest
                and destination.observation_id == sample.observation_id):
            return None
        return EventFocusStatus(
            event_key=intent.key, event_id=intent.event_id, subject_id=sample.subject_id, area_id=sample.area_id,
            occurrence_id=intent.original_capture.reference.occurrence_id if intent.original_capture else None,
            camera_id=destination.camera_id, source_id=destination.source_id,
            source_artifact_id=destination.source_artifact_id, source_artifact_revision=destination.source_artifact_revision,
            geometry_digest=destination.geometry_digest, panorama_point=destination.panorama_point,
            observed_seconds=intent.event_evidence.get("observed_seconds", 0.),
            redirect_remaining_seconds=self.remaining(intent, now), last_confirmed_at=sample.published_at,
            reason=reason or resolved.reason, stale=stale or not 0 <= wall - sample.published_at < routes.MAX_FRAME_AGE)
