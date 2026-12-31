"""Attach a provider's immutable locator to the observed sample, never to a preview."""
from __future__ import annotations

import time
from dataclasses import replace
from typing import Any

from pydantic import BaseModel, ConfigDict

from toposync.runtime.camera_providers import call_camera_provider
from toposync.runtime.notifications.occurrences import ExternalRecordingReference
from toposync.runtime.pipelines import TransformOperatorRuntime
from toposync.runtime.pipelines.execution import PipelineRuntimeDependencies
from toposync.runtime.pipelines.operator_registry import OperatorRegistry
from toposync.runtime.pipelines.packet_contract import resolve_frame_freshness
from toposync.runtime.pipelines.runtime import Packet


class RecordingReferenceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    provider_id: str = ""
    binding_id: str = ""


class RecordingReferenceRuntime(TransformOperatorRuntime):
    def __init__(self, config: dict[str, Any], dependencies: PipelineRuntimeDependencies) -> None:
        self.config = RecordingReferenceConfig.model_validate(config)
        self.services = dependencies.services

    def _sample(self, packet: Packet, evidence: dict[str, Any]) -> tuple[float, str, str | None] | None:
        if "external_observation" in packet.payload:
            observation = packet.payload["external_observation"]
            if not isinstance(observation, dict):
                return None
            timestamp = observation.get("frame_time")
            revision = observation.get("binding_revision")
            if (
                observation.get("provider_id") != self.config.provider_id
                or observation.get("binding_id") != self.config.binding_id
                or not isinstance(revision, str) or not revision.strip()
                or type(timestamp) not in (int, float) or not 0 < timestamp <= time.time()
                or timestamp != evidence.get("observed_at")
            ):
                return None
            return timestamp, "provider_observation", revision

        freshness = resolve_frame_freshness(packet)
        if freshness.age_seconds is None:
            return None
        capture = packet.payload["capture_evidence"]
        if any(evidence.get(target) != capture[source] for target, source in (
            ("capture_instance", "capture_instance"),
            ("capture_generation", "generation"),
            ("frame_sequence", "sequence"),
        )):
            raise ValueError("activity_capture_identity_mismatch")
        return capture["published_at"], "source_publication", None

    async def process_packet(self, packet: Packet, context: Any) -> list[Packet]:
        evidence = packet.payload.get("activity_observation")
        if not isinstance(evidence, dict):
            raise ValueError("activity_observation_required")
        references = evidence.get("recording_references", [])
        if (
            evidence.get("replay") is True or packet.metadata.get("replay") is True
            or evidence.get("reuse_visit_evidence") or len(references) >= 8
            or any(ref.get("provider") == self.config.provider_id for ref in references)
        ):
            return [packet]

        sample = self._sample(packet, evidence)
        if sample is None or self.services is None:
            if context is not None:
                context.inspect("filtered", packet, reason="recording_sample_unavailable")
            return [packet]
        timestamp, basis, revision = sample
        try:
            value = await call_camera_provider(
                self.services, self.config.provider_id, "recording_reference",
                camera_id=evidence["camera_id"], source_id=evidence["source_id"],
                binding_id=self.config.binding_id, binding_revision=revision,
                timestamp=timestamp, time_basis=basis,
            )
            if value is None:
                return [packet]
            reference = ExternalRecordingReference.model_validate(value)
            if (reference.provider, reference.timestamp, reference.time_basis) != (
                self.config.provider_id, timestamp, basis,
            ):
                raise ValueError("recording_reference_mismatch")
        except Exception:
            # A recorder failure must not discard the observation or disclose connection data.
            if context is not None:
                context.inspect("filtered", packet, reason="recording_reference_unavailable")
            return [packet]
        updated = {**evidence, "recording_references": [*references, reference.model_dump(mode="json")]}
        return [replace(packet, payload={**packet.payload, "activity_observation": updated})]


def register_recording_reference_operator(registry: OperatorRegistry) -> None:
    registry.register_operator(
        operator_id="camera.recording_reference",
        description="Link the observation to its recording using the original source clock.",
        config_model=RecordingReferenceConfig,
        defaults=RecordingReferenceConfig().model_dump(),
        inputs=[{"name": "in", "required": True}], outputs=[{"name": "out"}],
        requires_payload_keys=["activity_observation"], produces_payload_keys=["activity_observation"],
        owner="com.toposync.cameras", share_strategy="never", state_kind="stateless", ordering="strict",
        capabilities=["camera", "origin_only"],
        ui={"pipeline_group": "transform", "pipeline_level": "advanced"},
        runtime_factory=RecordingReferenceRuntime,
    )
