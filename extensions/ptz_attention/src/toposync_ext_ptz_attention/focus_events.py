"""Publish live attention decisions without holding the camera or exposing captures."""

from __future__ import annotations

import asyncio
from collections import OrderedDict

from toposync.runtime.pipelines.execution import SourceOperatorRuntime
from toposync.runtime.pipelines.runtime import Lifecycle, Packet

from .constants import EXTENSION_ID
from .models import StrictModel


class FocusEventsConfig(StrictModel):
    profile_id: str
    pipeline_name: str


class FocusEventsRuntime(SourceOperatorRuntime):
    """The first decision sequence identifies both notices for one recorded occurrence."""

    def __init__(self, config, controller):
        self.config = FocusEventsConfig.model_validate(config)
        self.controller = controller
        self._seen: OrderedDict[str, tuple[int, bool]] = OrderedDict()

    def project(self, decision):
        if (decision.get("profile_id") != self.config.profile_id
                or decision.get("pipeline_name") != self.config.pipeline_name):
            return None
        details = decision["details"]
        occurrence = details.get("occurrence_id")
        if (not occurrence or details.get("event_focus") is not True or not details.get("observation_id")
                or not details.get("area_id") or decision["reason"] == "event_focus_replay"):
            return None
        action = decision["action"]
        if action in {"candidate_opened", "intent_rejected", "intent_ignored"}:
            if occurrence in self._seen:
                return None
            number = decision["seq"]
            stage = "detected"
        elif action in {"focus_acquired", "route_completed", "route_blocked", "fault"}:
            # A verified receipt can prove displacement even if the photo failed.
            # A reservation, a return or a photo from rest cannot prove departure.
            if (occurrence not in self._seen or details.get("decision") != "move"
                    or details.get("movement_observed") is not True
                    or not details.get("outbound_commands")
                    or (details.get("acknowledged_commands") or 0) <= (details.get("return_commands") or 0)):
                return None
            number, moved = self._seen[occurrence]
            if moved:
                return None
            stage = "moved"
        else:
            return None

        self._seen[occurrence] = number, stage == "moved"
        if len(self._seen) > 4096:
            self._seen.popitem(last=False)
        identifier = f"{self.config.profile_id}.{number}.{stage}"
        return stage, Packet.create(stream_id=identifier, lifecycle=Lifecycle.OPEN, payload={
            "event_id": identifier, "detection_number": number, "stage": stage,
            "event_type": details.get("event_type", ""), "area_id": details["area_id"],
            "category": details.get("subject_category", ""), "decision_sequence": decision["seq"],
        })

    async def run(self, context):
        events = self.controller.events
        queue = events.subscribe()
        try:
            while not context.is_cancelled():
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=5.)
                except TimeoutError:
                    continue
                if event.get("type") != "decision" or context.is_cancelled():
                    continue
                output = self.project(event["decision"])
                if output:
                    port, packet = output
                    await context.emit(packet, port=port)
                    await context.emit(packet.with_lifecycle(Lifecycle.CLOSE), port=port)
                    context.metrics.record_completion()
        finally:
            events.unsubscribe(queue)


def register_focus_events(registry, controller):
    if registry.get("ptz_attention.focus_events") is not None:
        return
    registry.register_operator(
        operator_id="ptz_attention.focus_events",
        description="Publishes one detection and one confirmed outbound movement per live PTZ occurrence.",
        config_model=FocusEventsConfig, inputs=[], outputs=[{"name": "detected"}, {"name": "moved"}],
        capabilities=["source", "origin_only", "ptz", "lifecycle"],
        defaults={"profile_id": "", "pipeline_name": ""},
        state_kind="runtime_resource", share_strategy="never", output_modalities=["data"],
        produces_payload_keys=["event_id", "detection_number", "stage", "event_type", "area_id",
                               "category", "decision_sequence"],
        owner=EXTENSION_ID,
        runtime_factory=lambda config, _dependencies: FocusEventsRuntime(config, controller),
    )
