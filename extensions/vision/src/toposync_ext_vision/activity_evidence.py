"""Project existing event provenance into the core occurrence contract without media."""

import hashlib
import json
import math
import uuid
from collections import OrderedDict
from dataclasses import replace

from pydantic import BaseModel, ConfigDict, Field

from toposync.runtime.pipelines import TransformOperatorRuntime
from toposync.runtime.pipelines.runtime import Lifecycle
from .identity.pipelines import current_member_binding
from .identity.spatial import spatial_context


def _identifier(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _observation_coordinates(payload):
    source = payload["source"]
    camera = payload["camera_id"]
    clock = source.get("clock_domain")
    if not clock:
        # A local capture generation without a shared clock has its own time base.
        capture = payload["capture_evidence"]
        clock = _identifier([camera, source.get("source_id"), capture["capture_instance"], capture["generation"]])
    coordinates = {
        "camera_id": camera, "source_id": source.get("source_id"), "clock_domain": clock,
        "observed_at": (payload.get("media") or {}).get("ts"),
    }
    for key, label in (("camera_name", payload.get("camera_name")), ("source_name", source.get("source_name"))):
        if isinstance(label, str) and label.strip():
            coordinates[key] = label.strip()
    return coordinates


def _position_fields(packet):
    spatial = spatial_context(packet)
    if (spatial.status != "estimate" or not spatial.calibration_revision
            or packet.metadata.get("ptz_geometry_safe") is False
            or (packet.payload.get("mapping") or {}).get("move_status") == "moving"):
        return {}
    return {"position": spatial.position, "coordinate_reference": spatial.composition_id,
            "mapping_revision": spatial.calibration_revision}


def _evidence_identifier(value):
    return _identifier({key: item for key, item in value.items() if key not in {
        "lifecycle", "reason", "replay", "episode_id", "member_id", "evidence_id", "message_id",
        "observation_state", "visit_update_sequence", "initial_inventory", "continuity_uncertain",
        "origins", "active_origins"}})


def _message_identifier(value):
    parts = [value["episode_id"], value["evidence_id"], value["lifecycle"], value["reason"]]
    if "visit_update_sequence" in value:
        parts.extend([value["visit_update_sequence"], value["observation_state"]])
    return _identifier(parts)


def _visit_fields(descriptor, subject, activity):
    sequence = descriptor.get("visit_update_sequence", subject.get("visit_update_sequence"))
    if sequence is None:
        return {}
    state = descriptor.get("observation_state", subject.get("observation_state"))
    if type(sequence) is not int or sequence < 1 or state not in ("observing", "interrupted"):
        raise ValueError("Invalid visit update")
    fields = {
        "visit_update_sequence": sequence,
        "observation_state": state,
        "initial_inventory": descriptor.get("initial_inventory", subject.get("initial_inventory", False)),
        "continuity_uncertain": descriptor.get("continuity_uncertain", subject.get("continuity_uncertain", False)),
        # A local tracking gap need not interrupt another camera's observation.
        "gap": state == "interrupted" or descriptor.get("gap", subject.get("gap", False)),
    }
    if activity:
        for name in ("origins", "active_origins"):
            origins = activity.get(name, [])
            if not isinstance(origins, (list, tuple)) or len(origins) > 16 or not all(
                isinstance(pair, (tuple, list)) and len(pair) == 2 for pair in origins
            ):
                raise ValueError("Invalid visit origins")
            fields[name] = [list(pair) for pair in origins]
    return fields


class ActivityEvidenceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    maximum_active_members: int = Field(default=256, ge=1, le=4096)


class ActivityEvidenceRuntime(TransformOperatorRuntime):
    def __init__(self, config=None, dependencies=None):
        self.config = ActivityEvidenceConfig.model_validate(config or {})
        self.members = OrderedDict()
        self.epoch = uuid.uuid4().hex
        self.sequence = 0

    @staticmethod
    def _close(packet, reason):
        value = {**packet.payload["activity_observation"], "lifecycle": "CLOSE", "reason": reason}
        value["gap"] |= reason in {"evidence_gap", "source_reset", "capacity", "subject_capacity", "activity_capacity"}
        subject = {**packet.payload["subject"], "lifecycle": "close"}
        payload = {**packet.payload, "subject": subject, "activity_observation": value}
        if "visit_update_sequence" in value:
            value["visit_update_sequence"] += 1
            subject.update(visit_update_sequence=value["visit_update_sequence"], gap=value["gap"], duration_seconds=None)
            if "active_origins" in value:
                value["active_origins"] = []
                payload["entity_activity"] = {
                    **payload["entity_activity"], "active_origins": [], "reason": reason,
                    "visit_update_sequence": value["visit_update_sequence"], "gap": value["gap"], "duration_seconds": None,
                }
        else:
            value["evidence_id"] = _evidence_identifier(value)
        value["message_id"] = _message_identifier(value)
        return replace(packet, lifecycle=Lifecycle.CLOSE, payload=payload,
                       metadata={"subject_id": subject["id"], "subject_lifecycle": "close"})

    async def process_packet(self, packet, context):
        payload = packet.payload
        subject, capture, source = (payload.get(key) for key in ("subject", "capture_evidence", "source"))
        if not all(isinstance(value, dict) for value in (subject, capture, source)):
            raise ValueError("Activity observation requires original source and capture provenance")
        if subject.get("type") != "event" or not subject.get("id"):
            raise ValueError("Activity observation requires an admitted event")
        if not isinstance(capture.get("capture_instance"), str) or not capture["capture_instance"] or any(
            type(capture.get(key)) is not int or capture[key] < 0 for key in ("generation", "sequence")
        ):
            raise ValueError("Activity observation requires capture coordinates")
        association = payload.get("association") or {}
        activity = payload.get("entity_activity") or {}
        camera = payload.get("camera_id")
        episode = subject["id"]
        descriptor = next((payload[name] for name in (
            "entity_activity", "area_occurrence", "region_occurrence", "frame_occurrence", "stationary_event"
        ) if isinstance(payload.get(name), dict)), {})
        visit = _visit_fields(descriptor, subject, activity)
        if visit and not activity:
            # A local visit outlives a tracking segment and a capture restart.
            participant = _identifier([camera, source.get("source_id"), episode])
            member = episode
        else:
            participant = association.get("entity_id") or _identifier([
                camera, source.get("source_id"), capture.get("capture_instance"), capture.get("generation"),
                payload.get("tracklet_id") or episode,
            ])
            member = episode if activity else _identifier([
                participant, camera, source.get("source_id"), capture["capture_instance"], capture["generation"], episode])
        reason = descriptor.get("reason") or descriptor.get("status") or "observed"
        value = {
            "episode_id": episode, "participant_id": participant, "member_id": member,
            "category": subject.get("category"), "lifecycle": packet.lifecycle.value.upper(),
            **_observation_coordinates(payload),
            "started_at": descriptor.get("started_at", subject.get("started_ts")),
            "capture_instance": capture.get("capture_instance"),
            "capture_generation": capture.get("generation"), "frame_sequence": capture.get("sequence"),
            "association_reason": association.get("reason"),
            "gap": bool(association.get("gap")) or reason in {"evidence_gap", "source_reset", "capacity", "subject_capacity"},
            "reason": reason, "replay": packet.metadata.get("replay") is True,
            **visit,
        }
        if activity and activity.get("entity_id") != participant:
            raise ValueError("Activity membership differs from its association evidence")
        group = association.get("group")
        group_id = None
        if group is not None:
            if (not isinstance(group, dict) or not isinstance(group.get("id"), str) or not 0 < len(group["id"]) <= 128
                    or not isinstance(group.get("members"), list) or not 2 <= len(group["members"]) <= 128
                    or not all(isinstance(member, str) and 0 < len(member) <= 256 for member in group["members"])
                    or len(set(group["members"])) != len(group["members"]) or participant not in group["members"]
                    or not isinstance(group.get("clock"), str) or not group["clock"] or group["clock"] != source.get("clock_domain")
                    or type(group.get("start")) not in (float, int) or not math.isfinite(group["start"])
                    or type(value["observed_at"]) not in (float, int) or not math.isfinite(value["observed_at"])
                    or group["start"] > value["observed_at"]
                    or (group.get("end") is not None and (type(group["end"]) not in (float, int)
                        or not math.isfinite(group["end"]) or group["end"] <= value["observed_at"]))):
                raise ValueError("Activity group requires current M3 membership and the original clock")
            group_id = "group:" + group["id"]
        key = (participant, member)
        previous = self.members.get(key)
        prior = previous[1].payload["activity_observation"] if previous else None
        if visit and prior:
            if visit["visit_update_sequence"] < prior.get("visit_update_sequence", 0):
                return []
            if value["replay"] and not prior["replay"] and packet.lifecycle == Lifecycle.UPDATE:
                # A replay rejected by the store must not replace the next control's reference.
                return []
        control = bool(visit) and (visit["observation_state"] == "interrupted" or reason == "origins_changed")
        if control and prior is None:
            return []
        if association.get("group_status") == "incomplete" and packet.lifecycle != Lifecycle.CLOSE:
            # Missing frame members are a gap, not evidence of a membership change.
            if previous is not None:
                retained = previous[1]
                self.members[key] = (previous[0], replace(retained, payload={**retained.payload,
                    "activity_observation": {**retained.payload["activity_observation"], "gap": True}}))
            return []
        if previous is not None:
            value["gap"] |= previous[1].payload["activity_observation"]["gap"]
        elif association.get("group_status") == "complete" and packet.lifecycle != Lifecycle.CLOSE:
            # Group membership is admitted only at the first complete capture.
            value["gap"] |= value["started_at"] is not None and value["started_at"] < value["observed_at"]
            value["started_at"] = value["observed_at"]
        outputs = []
        if packet.lifecycle == Lifecycle.CLOSE:
            # Closed or evicted memberships have no remaining contribution to close.
            if previous is None:
                return []
            self.members.pop(key)
            value["episode_id"] = previous[1].payload["activity_observation"]["episode_id"]
            value["started_at"] = previous[1].payload["activity_observation"]["started_at"]
        elif previous is not None and previous[0] != group_id:
            outputs.append(self._close(previous[1], "group_membership_changed"))
            value["episode_id"] = group_id or _identifier([
                "individual_segment", episode, previous[1].payload["activity_observation"]["episode_id"], capture])
            value["started_at"] = value["observed_at"]
        elif previous is not None:
            value["episode_id"] = previous[1].payload["activity_observation"]["episode_id"]
            value["started_at"] = previous[1].payload["activity_observation"]["started_at"]
        elif group_id is not None:
            value["episode_id"] = group_id
        if group_id is not None:
            value["started_at"] = max(group["start"], value["started_at"] or 0)
        lifecycle = packet.lifecycle
        # A consumer joining a visit late must use the store's guarded UPDATE admission.
        if not visit and lifecycle != Lifecycle.CLOSE and (previous is None or previous[0] != group_id):
            lifecycle = Lifecycle.OPEN
            value["lifecycle"] = "OPEN"
        if visit and prior and (control or lifecycle == Lifecycle.CLOSE and all(
            value[field] == prior[field] for field in (
                "camera_id", "source_id", "capture_instance", "capture_generation", "frame_sequence"
            )
        )):
            # A control revises the visit, not the retained sample or its capture coordinates.
            value = {**prior, **visit, "lifecycle": value["lifecycle"], "reason": reason,
                     "replay": value["replay"], "gap": value["gap"]}
            packet = replace(packet, artifacts={})
            payload = {**payload, **{field: previous[1].payload[field] for field in (
                "camera_id", "capture_evidence", "source", "media", "frame_ts"
            ) if field in previous[1].payload}}
        else:
            value.update(_position_fields(packet))
            if "position" in value and visit and association.get("position_error_metres") is not None:
                value["position_error_metres"] = association["position_error_metres"]
            value["evidence_id"] = _evidence_identifier(value)
        value["message_id"] = _message_identifier(value)
        if "identity_binding" in payload:
            binding = current_member_binding(packet)
            payload = {**payload, "identity_binding": (
                {**binding, "activity_evidence_id": value["evidence_id"]} if binding is not None else None
            )}
        metadata = packet.metadata
        crop = packet.artifacts.get("activity_capture")
        if crop is not None and not crop.private:
            binding = crop.metadata.get("subject_context")
            if (isinstance(binding, dict) and binding.get("subject_id") == episode
                    and binding.get("capture_evidence") == capture
                    and binding.get("source_bbox01") == subject.get("bbox01")):
                # Bind before grouping changes the subject identifier.
                packet = packet.with_artifact(replace(crop, metadata={
                    **crop.metadata, "subject_evidence_id": value["evidence_id"],
                    "subject_participant_id": participant,
                }))
        if value["episode_id"] != episode:
            if previous is None or previous[1].payload["activity_observation"]["episode_id"] != value["episode_id"]:
                self.sequence += 1
                sequence = self.sequence
            else:
                sequence = previous[1].payload["subject"]["lifecycle_sequence"]
            subject = {**subject, "id": _identifier([value["episode_id"], member]), "lifecycle": lifecycle.value,
                       "lifecycle_epoch": self.epoch, "lifecycle_sequence": sequence}
            metadata = {**metadata, "subject_id": subject["id"], "subject_lifecycle": lifecycle.value}
            if activity.get("activity_id") == episode:
                payload = {**payload, "entity_activity": {**activity, "activity_id": subject["id"]}}
        output = replace(packet, stream_id=subject["id"], lifecycle=lifecycle,
                         payload={**payload, "subject": subject, "activity_observation": value}, metadata=metadata)
        if packet.lifecycle != Lifecycle.CLOSE:
            if previous is None and len(self.members) >= self.config.maximum_active_members:
                _, retired = self.members.popitem(last=False)
                outputs.append(self._close(retired[1], "activity_capacity"))
            # Lifecycle bookkeeping retains no pixels or arbitrary detector/provider payload.
            retained = {name: output.payload[name] for name in (
                "subject", "camera_id", "frame_ts", "capture_evidence", "source", "media", "activity_observation"
            ) if name in output.payload}
            if visit and activity:
                retained["entity_activity"] = {
                    "entity_id": participant, "scope": activity.get("scope"), "origins": value["origins"],
                    "initial_inventory": value["initial_inventory"], "observation_state": value["observation_state"],
                    "continuity_uncertain": value["continuity_uncertain"],
                }
            self.members[key] = (group_id, replace(output, payload=retained, artifacts={}, metadata={}))
            self.members.move_to_end(key)
        return outputs + [output]


def register_activity_evidence_operator(registry):
    if registry.get("vision.activity_evidence") is not None:
        return
    registry.register_operator(
        operator_id="vision.activity_evidence", config_model=ActivityEvidenceConfig,
        inputs=[{"name": "in", "required": True}], outputs=[{"name": "out"}],
        requires_payload_keys=["subject"], produces_payload_keys=["subject", "activity_observation"],
        owner="com.toposync.vision", share_strategy="never",
        state_kind="stateful_per_stream", ordering="strict",
        runtime_factory=ActivityEvidenceRuntime,
    )
