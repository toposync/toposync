from __future__ import annotations

import time
import math
from dataclasses import replace
from typing import Any

from pydantic import ValidationError

from toposync.runtime.pipelines.execution import PipelineRuntimeDependencies, SinkRuntime
from toposync.runtime.pipelines.operator_registry import (
    OperatorDiagnostic,
    OperatorRegistry,
    metadata_path_hint,
    payload_path_hint,
)
from toposync.runtime.pipelines.runtime import Packet

from .bindings import attention_bindings, live_observer_binding_issue
from .constants import EXTENSION_ID, OPERATOR_ID_REQUEST
from .controller import PtzAttentionController
from .framing import declared_group_members, estimate_group_framing, observe_framing, observe_member_framing
from .models import (
    AttentionIntent,
    AttentionProfile,
    AttentionTarget,
    PtzAttentionRequestConfig,
    effective_mode,
    operator_profile_id,
)



def _event_end(packet: Packet, event_id: str, lifecycle: str) -> dict:
    value = packet.payload.get("event_end")
    if (lifecycle != "close" or not isinstance(value, dict) or value.get("event_id") != event_id
            or not isinstance(value.get("cause"), str) or value["cause"] not in {"border", "interior", "unknown"}
            or type(value.get("unobserved_seconds")) not in (int, float)
            or not math.isfinite(value["unobserved_seconds"]) or value["unobserved_seconds"] < 0):
        return {}
    return {"close_cause": value["cause"], "unobserved_seconds": value["unobserved_seconds"]}


def _packet_value(packet: Packet, path: str) -> Any:
    root, _, tail = str(path or "").partition(".")
    current: Any = (
        packet.payload if root == "payload" else packet.metadata if root == "metadata" else None
    )
    for part in tail.split("."):
        if not part:
            continue
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


def _target_from_packet(
    packet: Packet, config: PtzAttentionRequestConfig
) -> AttentionTarget | None:
    candidates = (
        ("world_envelope", _packet_value(packet, config.world_envelope_field)),
        ("world_anchor", _packet_value(packet, config.world_anchor_field)),
    )
    if not config.camera_id:
        candidates += (("bbox01", _packet_value(packet, config.bbox01_field)),)
    for key, raw in candidates:
        if raw is None:
            continue
        try:
            return AttentionTarget.model_validate({key: raw})
        except ValidationError:
            continue
    return None


def _relation_member(packet: Packet, role: str) -> dict | None:
    subject, relation = packet.payload.get("subject"), packet.payload.get("spatial_relation_event")
    if not isinstance(subject, dict) or subject.get("type") != "spatial_relation_event" or not isinstance(relation, dict):
        return None
    members, expected = subject.get("members"), subject.get("matched_member_event_ids")
    categories = relation.get("required_categories")
    active = relation.get("active_member_event_ids")
    if (not isinstance(members, list) or not isinstance(expected, list) or not expected
            or any(not isinstance(name, str) or not name for name in expected)
            or len(set(expected)) != len(expected)
            or any(not isinstance(member, dict) or not isinstance(member.get("event_id"), str) for member in members)
            or {member.get("event_id") for member in members} != set(expected)
            or len(members) != len(expected)
            or relation.get("matched_member_event_ids") != expected
            or not isinstance(active, list)
            or not isinstance(categories, dict) or not isinstance(categories.get(role), list)
            or relation.get("coordinate_space") != "world"):
        return None
    selected = [member for member in members if member.get("role") == role]
    return selected[0] if (len(selected) == 1 and selected[0].get("category") in categories[role]
                          and selected[0]["event_id"] in active) else None


def _ptz_attention_diagnostics(
    config: dict[str, Any], context: dict[str, Any]
) -> list[OperatorDiagnostic]:
    parsed = PtzAttentionRequestConfig.model_validate(config)
    if not parsed.camera_id:
        return []
    diagnostics: list[OperatorDiagnostic] = []
    if not parsed.native_tracking_disabled_confirmed and not parsed.preview_follow_views:
        diagnostics.append(
            OperatorDiagnostic(
                severity="error",
                code="ptz_attention_native_tracking_confirmation_required",
                message=(
                    "PTZ focus is blocked until native tracking, monitor point, and automatic "
                    "return are confirmed disabled in this operator."
                ),
                suggestion="Confirm the camera is not competing for control, then enable the acknowledgement.",
            )
        )
    upstream = list(context.get("upstream_nodes") or [])
    if not any(
        isinstance(item, dict) and item.get("operator_id") == "camera.camera_mapping"
        for item in upstream
    ):
        diagnostics.append(
            OperatorDiagnostic(
                severity="error",
                code="ptz_attention_mapping_required",
                message="PTZ focus needs a calibrated world mapping upstream of this operator.",
                suggestion="Add Map position in space before PTZ focus and select the same composition.",
            )
        )
    return diagnostics


class PtzAttentionRequestRuntime(SinkRuntime):
    def __init__(
        self,
        config: dict[str, Any],
        dependencies: PipelineRuntimeDependencies,
        controller: PtzAttentionController,
    ) -> None:
        self.config = PtzAttentionRequestConfig.model_validate(config)
        self.dependencies = dependencies
        self.controller = controller
        self._event_types: dict[str, str] = {}

    async def process_packet(self, packet: Packet, context: Any) -> list[Packet]:
        direct_operator = bool(self.config.camera_id)
        profile_id = (
            operator_profile_id(self.config.camera_id)
            if direct_operator
            else self.config.profile_id
        )
        if direct_operator and not self.config.native_tracking_disabled_confirmed and not self.config.preview_follow_views:
            self.controller.record_operator_rejection(
                profile_id=profile_id,
                pipeline_name=context.pipeline_name,
                node_id=context.node_id,
                event_id=str(_packet_value(packet, self.config.event_id_field) or packet.stream_id),
                event_type=str(self.config.event_type or ""),
                reason="native_tracking_disabled_confirmation_required",
            )
            return []
        governance_event_type = ""
        if direct_operator:
            try:
                governance_event_type = self.controller.register_operator_binding(
                    self.config,
                    pipeline_name=context.pipeline_name,
                    node_id=context.node_id,
                )
                profile = await self.controller.ensure_operator_profile(
                    self.config,
                    operator_event_type=governance_event_type,
                )
            except ValueError as error:
                self.controller.record_operator_rejection(
                    profile_id=profile_id,
                    pipeline_name=context.pipeline_name,
                    node_id=context.node_id,
                    event_id=str(_packet_value(packet, self.config.event_id_field) or packet.stream_id),
                    event_type=str(self.config.event_type or ""),
                    reason=str(error),
                )
                return []
        else:
            profile = self.controller.store.get_profile(self.config.profile_id)
        event_id = str(
            _packet_value(packet, self.config.event_id_field) or packet.stream_id
        ).strip()
        lifecycle = packet.lifecycle.value
        cached_event_type = self._event_types.get(event_id, "")
        event_type = str(
            self.config.event_type
            or (cached_event_type if lifecycle != "open" else "")
            or _packet_value(packet, self.config.event_type_field)
            or ""
        ).strip()
        # Directly configured operators govern their own stable event type.  Event
        # operators such as spatial_relation_event intentionally expose an event
        # id/code instead of a generic payload.event_type, so requiring that
        # optional field here would make an otherwise valid PTZ branch inert.
        if not event_type and direct_operator:
            event_type = governance_event_type
        if profile is None:
            self.controller.record_operator_rejection(
                profile_id=self.config.profile_id,
                pipeline_name=context.pipeline_name,
                node_id=context.node_id,
                event_id=event_id,
                event_type=event_type,
                reason="profile_not_found",
            )
            return []
        observer_issue = await self._live_observer_binding_issue(profile, context)
        if observer_issue is not None:
            self.controller.record_operator_rejection(
                profile_id=profile.id,
                pipeline_name=context.pipeline_name,
                node_id=context.node_id,
                event_id=event_id,
                event_type=event_type,
                reason=observer_issue,
            )
            event_key = (
                f"{profile.ptz_device_id}:{context.pipeline_name}:{context.node_id}:{event_id}"
            )
            cached_event_known = bool(event_id and event_id in self._event_types)
            close_event_type = cached_event_type or event_type
            event_was_active = bool(
                event_id
                and any(
                    status.active_event_key == event_key
                    for status in self.controller.status(profile_id=profile.id)
                )
            )
            should_forward_close = bool(
                event_id
                and close_event_type
                and (lifecycle == "close" or cached_event_known or event_was_active)
            )
            if should_forward_close:
                now = time.time()
                safe_close = AttentionIntent(
                    key=event_key,
                    event_id=event_id,
                    event_type=governance_event_type or close_event_type,
                    profile_id=profile.id,
                    ptz_device_id=profile.ptz_device_id,
                    pipeline_name=context.pipeline_name,
                    node_id=context.node_id,
                    lifecycle="close",
                    priority=self.config.priority if direct_operator else 0,
                    hold_after_close_seconds=(
                        self.config.hold_after_close_seconds if direct_operator else None
                    ),
                    target=None,
                    preferred_view_id="",
                    event_at=float(packet.created_at or now),
                    received_at=now,
                )
                await self.controller.submit_intent(safe_close)
                self._event_types.pop(event_id, None)
                if event_was_active:
                    current = self.controller.status(profile_id=profile.id)
                    if current and current[0].state in {"ACQUIRING", "FOCUSED", "GRACE"}:
                        await self.controller.return_home(
                            profile.id,
                            reason="observer_binding_safety_interlock",
                        )
            return []
        subject = packet.payload.get("subject")
        if self.config.target_member_role and isinstance(subject, dict) and subject.get("type") == "event":
            await self.controller.observe_member(profile.id, context.pipeline_name, context.node_id, packet)
            return []
        if not event_id:
            self.controller.record_operator_rejection(
                profile_id=profile.id,
                pipeline_name=context.pipeline_name,
                node_id=context.node_id,
                event_id="",
                event_type=event_type,
                reason="event_id_missing",
            )
            return []
        if not event_type:
            self.controller.record_operator_rejection(
                profile_id=profile.id,
                pipeline_name=context.pipeline_name,
                node_id=context.node_id,
                event_id=event_id,
                event_type="",
                reason="event_type_missing",
            )
            return []

        if lifecycle == "open":
            if event_id not in self._event_types and len(self._event_types) >= 4096:
                self._event_types.pop(next(iter(self._event_types)))
            self._event_types[event_id] = event_type
        observation_packet = packet
        member = None
        capture_evidence = packet.payload.get("capture_evidence")
        if self.config.target_member_role and lifecycle in {"open", "update"}:
            member = _relation_member(packet, self.config.target_member_role)
            framing = observe_member_framing(packet, member) if member is not None else None
            target = None
            if framing is not None:
                try:
                    target = AttentionTarget(world_anchor=member.get("world_anchor"))
                except ValidationError:
                    framing = None
                capture_evidence = member.get("capture_evidence")
                # Pixels keep their original capture; an older member cannot seed current image flow.
                observation_packet = replace(packet, payload={**packet.payload, "mapping": member["mapping"]})
            group_members, group_framing = None, None
        else:
            target = _target_from_packet(packet, self.config) if lifecycle in {"open", "update"} else None
            framing = observe_framing(packet, _packet_value(packet, self.config.bbox01_field), target)
            group_members = declared_group_members(packet)
            group_framing = estimate_group_framing(packet, target)
        if lifecycle == "open" and target is None and not (profile.panorama_element_id and group_members is not None):
            self.controller.record_operator_rejection(
                profile_id=profile.id,
                pipeline_name=context.pipeline_name,
                node_id=context.node_id,
                event_id=event_id,
                event_type=event_type,
                reason="target_missing_or_invalid",
            )
            return []
        preferred_view_id = str(
            _packet_value(packet, self.config.preferred_view_id_field) or ""
        ).strip()
        now = time.time()
        ending = _event_end(packet, event_id, lifecycle)
        hold = (self.config.hold_after_border_seconds if ending.get("close_cause") == "border" else
            self.config.hold_after_interior_seconds if ending.get("close_cause") == "interior" else self.config.hold_after_close_seconds)
        if direct_operator and hold is None:
            hold = {"border": 3., "interior": 12.}.get(ending.get("close_cause"), 8.)
        intent = AttentionIntent(
            key=f"{profile.ptz_device_id}:{context.pipeline_name}:{context.node_id}:{event_id}",
            event_id=event_id,
            event_type=governance_event_type or event_type,
            profile_id=profile.id,
            ptz_device_id=profile.ptz_device_id,
            pipeline_name=context.pipeline_name,
            node_id=context.node_id,
            lifecycle=lifecycle,
            **ending,
            priority=self.config.priority if direct_operator else 0,
            hold_after_close_seconds=hold,
            target=target,
            framing_observation=framing,
            group_framing=group_framing,
            group_member_event_ids=group_members,
            target_member_event_id=member["event_id"] if member is not None else "",
            preferred_view_id=preferred_view_id,
            event_at=float(packet.created_at or now),
            received_at=now,
            event_evidence={**(packet.payload["spatial_relation_event"]
                if isinstance(packet.payload.get("spatial_relation_event"), dict) else {}),
                **({"stationary_event": packet.payload["stationary_event"],
                    "observer_camera_id": packet.payload.get("camera_id")}
                   if isinstance(packet.payload.get("stationary_event"), dict) else {})},
            capture_evidence=(capture_evidence if profile.follow_view_updates
                              and isinstance(capture_evidence, dict) else None),
        )
        await self.controller.submit_intent(intent, observation_packet=observation_packet)
        if lifecycle == "close":
            self._event_types.pop(event_id, None)
        return []

    async def _live_observer_binding_issue(
        self,
        profile: AttentionProfile,
        context: Any,
    ) -> str | None:
        if effective_mode(profile) not in {"live_preset", "live_panorama"}:
            return None
        get_config = getattr(self.dependencies.config_store, "get_config", None)
        if not callable(get_config):
            return "observer_binding_check_unavailable"
        try:
            app_config = await get_config()
        except Exception:
            return "observer_binding_check_unavailable"
        return live_observer_binding_issue(
            profile,
            attention_bindings(list(getattr(app_config, "pipelines", []) or [])),
            require_effective_binding=True,
        )


def register_pipeline_operators(
    registry: OperatorRegistry,
    controller: PtzAttentionController,
) -> None:
    if registry.get(OPERATOR_ID_REQUEST) is not None:
        return
    defaults = PtzAttentionRequestConfig(profile_id="attention_profile").model_dump(mode="json")
    registry.register_operator(
        operator_id=OPERATOR_ID_REQUEST,
        description="Focuses a calibrated PTZ camera on an active mapped event.",
        config_model=PtzAttentionRequestConfig,
        inputs=[{"name": "in", "required": True}],
        outputs=[],
        capabilities=["sink", "origin_only", "ptz", "lifecycle"],
        defaults=defaults,
        state_kind="external_side_effect",
        resource_kind="camera",
        pressure_behavior="block",
        default_key_path="payload.event_id",
        idempotency_key_hint="payload.event_id",
        share_strategy="never",
        ordering="strict",
        preserves_lifecycle=True,
        can_drop_updates=True,
        ui={
            "pipeline_group": "output",
            "pipeline_level": "basic",
            "pipeline_order": 45,
            "aliases": ["ptz", "focus", "event"],
        },
        expression_hints=[
            payload_path_hint(
                "payload.event_type",
                value_type="string",
                description="Event type governed by the profile policy.",
            ),
            payload_path_hint(
                "payload.world_envelope",
                value_type="object",
                description="World-space group envelope.",
            ),
            payload_path_hint(
                "payload.world_anchor",
                value_type="object",
                description="World-space target anchor.",
            ),
            payload_path_hint(
                "payload.subject.bbox01",
                value_type="array",
                description="Normalized target bounding box.",
            ),
            metadata_path_hint(
                "metadata.event_type",
                value_type="string",
                description="Optional event type source.",
            ),
        ],
        diagnostics_factory=_ptz_attention_diagnostics,
        owner=EXTENSION_ID,
        runtime_factory=lambda config, dependencies: PtzAttentionRequestRuntime(
            config,
            dependencies,
            controller,
        ),
    )
