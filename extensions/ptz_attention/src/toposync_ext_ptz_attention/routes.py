"""Contract between event arbitration and a pre-qualified round trip."""

from __future__ import annotations

import math
import re

from toposync.runtime.services import ServiceRegistry

from .models import AttentionIntent, AttentionProfile, FramingObservation, ResolvedTarget, RouteBinding, target_in_region

MAX_FRAME_AGE = 1.25
PHOTO_WINDOW = 10.0
# The route owns the two legs. Reserve the entire interval before departing.
ROUND_TRIP_TIMEOUT = 60.0


def reason_code(value: object, fallback: str) -> str:
    return value if isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,95}", value) else fallback


def verified_frame(profile: AttentionProfile, intent: AttentionIntent, now: float) -> FramingObservation | None:
    frame = intent.framing_observation
    capture = intent.capture_evidence or {}
    if (frame is None or intent.subject_category not in {"person", "car"} or intent.preferred_view_id
            or frame.camera_id != profile.camera_id or frame.source_id != profile.source_id
            or not 0 <= now - frame.published_at < MAX_FRAME_AGE
            or not 0 <= now - intent.event_at < MAX_FRAME_AGE
            or any(capture.get(key) != getattr(frame, key) for key in
                   ("capture_instance", "generation", "sequence", "published_at"))):
        return None
    return frame


def route_target(profile: AttentionProfile, intent: AttentionIntent, binding: RouteBinding, now: float) -> dict | None:
    frame = verified_frame(profile, intent, now)
    anchor = intent.target.world_anchor if intent.target else None
    if (anchor is None or not target_in_region(anchor, profile.attention_region)
            or frame is None or frame.panorama is None
            or frame.panorama.job_id != binding.job_id or frame.panorama.composition_id != profile.composition_id):
        return None
    return {"world_anchor": anchor.model_dump(exclude_none=True), "subject_type": intent.subject_category,
            "framing": frame.model_dump(mode="json")}


async def resolve_route(services: ServiceRegistry, profile: AttentionProfile, intent: AttentionIntent,
                        now: float) -> tuple[ResolvedTarget | None, str]:
    binding = next((p.route for p in profile.event_policies if p.enabled and p.event_type == intent.event_type), None)
    if binding is None:
        return None, "attention_route_missing"
    target = route_target(profile, intent, binding, now)
    if target is None:
        return None, "route_observation_unavailable"
    context = dict(camera_id=profile.camera_id, source_id=profile.source_id,
                   composition_id=profile.composition_id, element_id=profile.panorama_element_id,
                   revision=intent.framing_observation.panorama.revision, **binding.model_dump())
    try:
        raw = await services.call("cameras.panorama.resolve_attention_route", **context, target=target)
        if not isinstance(raw, dict):
            return None, "target_resolution_invalid"
        if raw.get("status") != "ready":
            return None, reason_code(raw.get("reason"), "attention_route_unavailable")
        if any(raw.get(k) != v for k, v in context.items()):
            return None, "panorama_target_binding_mismatch"
        if raw.get("attention_qualified") is not True:
            return None, "attention_physical_qualification_required"
        duration = raw["outbound_seconds"]
        if type(duration) not in (int, float) or not math.isfinite(duration) or duration <= 0:
            return None, "route_duration_unavailable"
        panorama = {k: v for k, v in context.items() if k not in ("route_id", "route_revision")}
        return ResolvedTarget(panorama=dict(panorama, ray=raw["ray"], framing=intent.framing_observation),
                              route=binding, outbound_seconds=duration, reason="attention_route_approved"), ""
    except Exception:
        return None, "target_resolution_failed"


def route_destination(resolved: ResolvedTarget) -> dict:
    """Only forward the approved binding. The camera rechecks geometry and gain at dispatch."""
    return {**resolved.panorama.model_dump(mode="json", exclude={"framing", "group_framing"}),
            **resolved.route.model_dump(), "status": "ready", "attention_qualified": True,
            "outbound_seconds": resolved.outbound_seconds}


def verified_receipt(result: object, command_id: str) -> bool:
    return (isinstance(result, dict) and result.get("command_id") == command_id
            and result.get("kind") != "optical_point"
            and result.get("status") in ("completed", "failed") and result.get("physical_state") == "stopped"
            and not result.get("recovery_required")
            and type(result.get("commands")) is int
            and ((result["status"] == "completed" and result["commands"] == 2
                  and result.get("return_verified") is True and result.get("arrival_verified") is True)
                 or (result["status"] == "failed" and result["commands"] == 0)))
