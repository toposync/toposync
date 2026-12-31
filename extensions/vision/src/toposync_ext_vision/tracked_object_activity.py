"""Build a visit from one remote track at a time, without frame-wide absence inference."""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, replace

from pydantic import BaseModel, ConfigDict, Field

from toposync.runtime.notifications.occurrences import (
    Identifier,
    OccurrenceConflict,
    OccurrenceStore,
    Scope,
)
from toposync.runtime.pipelines import Lifecycle, OperatorRegistry, Packet, TransformOperatorRuntime

from .activity_evidence import (
    _evidence_identifier,
    _identifier,
    _message_identifier,
    _observation_coordinates,
    _position_fields,
)


class TrackedObjectActivityConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    objective_id: Identifier | None = None
    kind: Identifier | None = None
    scope: Scope | None = None
    maximum_active_members: int = Field(default=256, ge=1, le=4096)


@dataclass
class _Visit:
    origin: tuple[str, str, str, str]
    revision: str
    tracking_id: str
    observation: dict


def _subject(value: dict, tracking_id: str) -> dict:
    return {
        "type": "event",
        "id": value["episode_id"],
        "category": value["category"],
        "source_tracking_id": tracking_id,
        "started_ts": value["started_at"],
        "lifecycle": value["lifecycle"].lower(),
        "visit_update_sequence": value["visit_update_sequence"],
        "observation_state": value["observation_state"],
        "gap": value["gap"],
    }


def _event(packet: Packet, value: dict, subject: dict, occurrence_id: str) -> Packet:
    value["message_id"] = _message_identifier(value)
    return replace(
        packet,
        stream_id=subject["id"],
        lifecycle=Lifecycle(subject["lifecycle"]),
        preserve_update=True,
        payload={
            **packet.payload,
            "subject": subject,
            "event_id": subject["id"],
            "raw_tracking_id": subject["source_tracking_id"],
            "activity_observation": value,
        },
        metadata={
            **packet.metadata,
            "subject_id": subject["id"],
            "subject_lifecycle": subject["lifecycle"],
            "recording_occurrence_id": occurrence_id,
        },
        artifacts={},
    )


def _reference(visit: _Visit, occurrence_id: str, *, reason: str, close: bool) -> Packet:
    # A terminal message without a new position and a lost subscription both
    # reference the last sample. Neither can create a new point or advance time.
    previous = visit.observation
    value = {
        **previous,
        "reuse_visit_evidence": True,
        "reason": reason,
        "visit_update_sequence": previous["visit_update_sequence"] + 1,
        "lifecycle": "CLOSE" if close else "UPDATE",
    }
    for key in (
        "image_box",
        "image_box_reason",
        "position",
        "coordinate_reference",
        "mapping_revision",
    ):
        value.pop(key, None)
    if not close:
        value.update(observation_state="interrupted", gap=True)
    provider, binding, camera, source = visit.origin
    packet = Packet.create(
        stream_id=value["episode_id"],
        payload={
            "camera_id": camera,
            "source": {
                "device_id": camera,
                "source_id": source,
                "clock_domain": value["clock_domain"],
            },
            "media": {"ts": value["observed_at"]},
            "frame_ts": value["observed_at"],
            "external_observation": {
                "provider_id": provider,
                "binding_id": binding,
                "binding_revision": visit.revision,
                "frame_time": value["observed_at"],
            },
        },
    )
    visit.observation = value
    return _event(packet, value, _subject(value, visit.tracking_id), occurrence_id)


def _sample(packet: Packet, track: dict, value: dict, occurrence_id: str) -> Packet:
    subject = _subject(value, track["source_tracking_id"])
    subject["score"] = track["score"]
    if "image_box" in track:
        value["image_box"] = track["image_box"]
        subject["bbox01"] = track["bbox01"]
        projection = (track.get("metadata") or {}).get("world_projection") or {}
        if (
            track.get("world_anchor")
            and projection.get("extrapolated") is False
            and packet.metadata.get("ptz_geometry_safe") is True
        ):
            subject["world_anchor"] = track["world_anchor"]
            mapped = replace(packet, payload={**packet.payload, "subject": subject})
            value.update(_position_fields(mapped))
            if "position" not in value:
                subject.pop("world_anchor")
    else:
        value["image_box_reason"] = track["image_box_reason"]
    value["evidence_id"] = _evidence_identifier(value)
    return _event(packet, value, subject, occurrence_id)


class TrackedObjectActivityRuntime(TransformOperatorRuntime):
    def __init__(self, config, dependencies):
        self.config = TrackedObjectActivityConfig.model_validate(config)
        self.services = dependencies.services
        self.members: dict[str, _Visit] = {}
        self.closed: OrderedDict[str, None] = OrderedDict()

    async def prepare(self, context):
        if not all((self.config.objective_id, self.config.kind, self.config.scope)):
            raise ValueError("Select the activity consumer objective and source scope")
        if self.services is None or not self.services.has("occurrences.visit_cursor"):
            raise RuntimeError("Occurrence recovery is unavailable")

    async def invalidate_occurrence(self, identifier):
        self.members.pop(identifier, None)
        # The store is authoritative after eviction. This small ledger also
        # covers late packets while a terminal contribution is still in flight.
        self.closed[identifier] = None
        if len(self.closed) > 4096:
            self.closed.popitem(last=False)

    def _interrupt(self, origin, reason, *, except_revision=None):
        outputs = []
        for identifier, visit in self.members.items():
            if (
                visit.origin == origin
                and visit.revision != except_revision
                and visit.observation["observation_state"] != "interrupted"
            ):
                outputs.append(_reference(visit, identifier, reason=reason, close=False))
        return outputs

    async def _restore(self, origin, external, value):
        cursor = await self.services.call(
            "occurrences.visit_cursor",
            objective_id=self.config.objective_id,
            kind=self.config.kind,
            scope=self.config.scope,
            episode_id=value["episode_id"],
            member_id=value["member_id"],
            participant_id=value["participant_id"],
            category=value["category"],
            clock_domain=value["clock_domain"],
        )
        if cursor is None:
            return None
        return _Visit(origin, external["binding_revision"], external["id"], {**value, **cursor})

    async def process_packet(self, packet, context):
        payload = packet.payload
        external = payload["external_observation"]
        origin = (
            external["provider_id"],
            external["binding_id"],
            payload["camera_id"],
            payload["source"]["source_id"],
        )
        if payload["camera_id"] not in self.config.scope.camera_ids:
            raise ValueError("Observed camera is outside the activity consumer scope")
        if packet.metadata.get("replay") or packet.artifacts or "capture_evidence" in payload:
            return []
        if external["type"] == "interrupted":
            return self._interrupt(origin, external["reason"])

        vision = payload["vision"]
        if not vision.get("individual_update") or len(vision["tracks"]) != 1:
            raise ValueError("Expected one individual object update")
        track = vision["tracks"][0]
        revision = external["binding_revision"]
        episode = _identifier([*origin, revision, external["id"], external["start_time"]])
        identifier = OccurrenceStore.identifier(self.config.objective_id, episode)
        if identifier in self.closed:
            return []
        value = {
            **_observation_coordinates(payload),
            "category": track["label"],
            "episode_id": episode,
            "participant_id": _identifier(["track", episode]),
            "member_id": episode,
            "started_at": external["start_time"],
            "resumable_visit": True,
        }
        visit = self.members.get(identifier)
        if visit is None:
            try:
                visit = await self._restore(origin, external, value)
            except OccurrenceConflict as error:
                if context is not None:
                    context.inspect("filtered", packet, reason=str(error))
                return []
            if identifier in self.closed:
                return []

        outputs = self._interrupt(origin, "binding_changed", except_revision=revision)
        invalidated = external["false_positive"]
        closing = external["type"] == "end" or invalidated
        reason = "false_positive" if invalidated else "tracking_ended"
        if visit is None and closing:
            return outputs
        if visit is not None:
            prior = visit.observation
            elapsed = value["observed_at"] - prior["observed_at"]
            if elapsed < 0 or value["category"] != prior["category"]:
                return outputs
            if not closing and elapsed == 0:
                if (
                    context is not None
                    and "image_box" in prior
                    and track.get("image_box") != prior["image_box"]
                ):
                    context.inspect("filtered", packet, reason="conflicting_object_position")
                return outputs
            if closing and (elapsed == 0 or invalidated or "image_box" not in track):
                outputs.append(_reference(visit, identifier, reason=reason, close=True))
                await self.invalidate_occurrence(identifier)
                return outputs
            value.update(
                visit_update_sequence=prior["visit_update_sequence"] + 1,
                initial_inventory=prior["initial_inventory"],
                continuity_uncertain=prior["continuity_uncertain"],
                gap=prior["gap"],
            )
        else:
            partial = external["type"] == "update"
            value.update(
                visit_update_sequence=1,
                initial_inventory=False,
                continuity_uncertain=partial,
                gap=partial,
            )

        if (
            not closing
            and identifier not in self.members
            and len(self.members) >= self.config.maximum_active_members
        ):
            if context is not None:
                context.inspect("filtered", packet, reason="object_capacity")
            return outputs + self._interrupt(origin, "object_capacity")

        opening = visit is None and external["type"] == "new"
        value.update(
            lifecycle="CLOSE" if closing else "OPEN" if opening else "UPDATE",
            observation_state="observing",
            reason=reason if closing else "observed",
        )
        outputs.append(_sample(packet, track, value, identifier))
        if closing:
            await self.invalidate_occurrence(identifier)
        else:
            self.members[identifier] = _Visit(origin, revision, external["id"], value)
        return outputs


def register_tracked_object_activity_operator(registry: OperatorRegistry) -> None:
    if registry.get("vision.tracked_object_activity") is not None:
        return
    registry.register_operator(
        operator_id="vision.tracked_object_activity",
        description="Observe individual tracked objects as resumable events without image capture.",
        config_model=TrackedObjectActivityConfig,
        inputs=[{"name": "in", "required": True}],
        outputs=[{"name": "out"}],
        requires_payload_keys=["camera_id", "source", "vision", "external_observation"],
        produces_payload_keys=["subject", "activity_observation", "event_id"],
        owner="com.toposync.vision",
        share_strategy="never",
        can_drop_updates=False,
        capabilities=["vision", "tracking", "origin_only"],
        pressure_behavior="block",
        ui={"pipeline_group": "vision", "pipeline_level": "advanced"},
        state_kind="stateful_per_stream",
        ordering="strict",
        runtime_factory=TrackedObjectActivityRuntime,
    )
