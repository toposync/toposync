"""Correlate a route with the original subject image. Never transport image data."""
from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from toposync.runtime.notifications.occurrences import Identifier, OccurrenceReference
from toposync.runtime.pipelines.runtime import Lifecycle, Packet
from toposync.runtime.services import ServiceRegistry

if TYPE_CHECKING:
    from .models import AttentionIntent, AttentionProfile


class OriginalCapture(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    reference: OccurrenceReference
    episode_id: Identifier
    member_id: Identifier
    category: Literal["person", "car"]
    camera_id: Identifier
    source_id: Identifier
    capture_instance: Identifier
    capture_generation: int = Field(ge=0, strict=True)
    frame_sequence: int = Field(ge=0, strict=True)

    def same_subject(self, other: OriginalCapture) -> bool:
        return (
            self.reference.occurrence_id == other.reference.occurrence_id
            and self.reference.privacy_revision == other.reference.privacy_revision
            and self.reference.participant_id == other.reference.participant_id
            and self.model_dump(exclude={"reference", "frame_sequence"})
            == other.model_dump(exclude={"reference", "frame_sequence"})
        )


def original_for_packet(
    packet: Packet, profile: AttentionProfile, event_id: str, originals: dict[str, OriginalCapture]
) -> OriginalCapture | None:
    if packet.lifecycle == Lifecycle.CLOSE or packet.metadata.get("replay"):
        return None
    payload = packet.payload
    observation = payload.get("activity_observation")
    subject = payload.get("subject")
    source = payload.get("source")
    capture = payload.get("capture_evidence")
    media = payload.get("media")
    if not all(isinstance(value, dict) for value in (observation, subject, source, capture, media)):
        return None
    try:
        current = OriginalCapture(
            reference=payload.get("occurrence_reference"),
            **{key: observation.get(key) for key in OriginalCapture.model_fields if key != "reference"},
        )
    except ValidationError:
        return None
    if (
        observation.get("replay")
        or observation.get("lifecycle") != packet.lifecycle.value.upper()
        or not current.episode_id == subject.get("id") == event_id
        or current.category != subject.get("category")
        or not current.camera_id == payload.get("camera_id") == profile.camera_id
        or not current.source_id == source.get("source_id") == profile.source_id
        or current.capture_instance != capture.get("capture_instance")
        or current.capture_generation != capture.get("generation")
        or current.frame_sequence != capture.get("sequence")
        or current.reference.participant_id != observation.get("participant_id")
        or current.reference.evidence_id != observation.get("evidence_id")
        or not current.reference.observed_at == observation.get("observed_at") == media.get("ts")
    ):
        return None
    # An UPDATE can arrive while the original is still being encoded. Never replace
    # it with an unrelated participant, a newer frame or a restarted source.
    if packet.lifecycle == Lifecycle.OPEN:
        originals.setdefault(event_id, current)
    original = originals.get(event_id)
    return original if original and original.same_subject(current) else None


async def original_confirmed(services: ServiceRegistry, intent: AttentionIntent, *,
                             closed_member: bool = False) -> bool:
    original = intent.original_capture
    frame = intent.framing_observation
    capture = intent.capture_evidence or {}
    if (original is None or intent.lifecycle == "close" or intent.event_id != original.episode_id
            or intent.subject_category != original.category or intent.ptz_device_id != original.camera_id
            or capture.get("capture_instance") != original.capture_instance
            or capture.get("generation") != original.capture_generation
            or type(capture.get("sequence")) is not int or capture["sequence"] < original.frame_sequence
            or (frame is not None and (frame.camera_id, frame.source_id) != (original.camera_id, original.source_id))):
        return False
    try:
        confirmed = await services.call(
            "occurrences.capture_confirmed",
            reference=original.reference,
            evidence=original.model_dump(exclude={"reference"}),
            **({"closed_member": True} if closed_member else {}),
        )
    except Exception:
        # Core versions without this capability and storage failures both deny departure.
        return False
    return confirmed is True
