"""An optical visit uses an opaque observation owned by Cameras, never a client ray."""

from __future__ import annotations

from dataclasses import dataclass, field

from .models import (
    OPTICAL_COMMANDS_PER_LEG,
    AttentionIntent,
    AttentionProfile,
    OpticalDestination,
    ResolvedTarget,
    effective_mode,
)
from .routes import reason_code, verified_frame

CHECK = "cameras.panorama.check_optical_point"
RESOLVE = "cameras.panorama.resolve_optical_point"
RUN = "cameras.panorama.run_optical_point"
SERVICES = (CHECK, RESOLVE, RUN)
RETURN_FOCUS = "cameras.panorama.return_optical_focus"
ABANDON_FOCUS = "cameras.panorama.abandon_optical_focus"
ADOPT_FOCUS = "cameras.panorama.adopt_optical_focus"
FOCUS_SERVICES = (RETURN_FOCUS, ABANDON_FOCUS, ADOPT_FOCUS)
HELD = "optical_focus_held"
OUTSIDE = "optical_focus_outside"


def direct_options(profile: AttentionProfile) -> dict:
    areas = profile.event_focus.direct_area_ids if profile.event_focus else ()
    return {"direct_area_ids": tuple(areas)} if areas else {}


def context(profile: AttentionProfile) -> dict:
    return dict(camera_id=profile.camera_id, source_id=profile.source_id, **profile.optical_point.model_dump())


def ready(raw, binding: dict) -> bool:
    return (isinstance(raw, dict) and raw.get("status") == "ready" and type(raw.get("revision")) is int
            and all(raw.get(key) == value for key, value in binding.items()))


def qualification_progress(check: dict) -> dict | None:
    """Read optional counters from the bound camera without forwarding its internal evidence."""
    raw = check.get("qualification_progress")
    if not isinstance(raw, dict):
        return None
    required, repeats = raw.get("required_marks"), raw.get("repetitions")
    completed, counts = raw.get("completed_marks"), raw.get("passes")
    if (type(required) is not int or not 1 <= required <= 100
            or type(repeats) is not int or not 1 <= repeats <= 100
            or type(completed) is not int or completed < 0
            or not isinstance(counts, list) or len(counts) > required
            or any(type(value) is not int or not 1 <= value <= repeats for value in counts)
            or counts.count(repeats) != min(required, completed)):
        return None
    return dict(required_marks=required, repetitions=repeats, completed_marks=completed, passes=counts)


def same_subject(previous: AttentionIntent, current: AttentionIntent) -> bool:
    a = previous.target.optical_observation if previous.target else None
    b = current.target.optical_observation if current.target else None
    return bool(a and b and (a.subject_id, a.area_id, a.occupancy_id, a.subject_category)
                == (b.subject_id, b.area_id, b.occupancy_id, b.subject_category))


def target(profile: AttentionProfile, intent: AttentionIntent, now: float) -> dict | None:
    point = intent.target.optical_observation if intent.target else None
    frame = verified_frame(profile, intent, now)
    if (not point or not frame or frame.member_event_ids or frame.panorama or intent.group_framing
            or intent.group_member_event_ids is not None or intent.target_member_event_id
            or point.subject_category != intent.subject_category or point.occupancy_id != intent.occupancy_id
            or point.published_at != frame.published_at):
        return None
    return dict(**point.model_dump(), event_type=intent.event_type,
                capture_instance=frame.capture_instance, generation=frame.generation, sequence=frame.sequence,
                framing=frame.model_dump(mode="json", exclude_none=True))


async def resolve(services, profile: AttentionProfile, intent: AttentionIntent, now: float):
    observation = target(profile, intent, now)
    if not observation:
        return None, "optical_observation_unavailable"
    binding = context(profile)
    try:
        options = direct_options(profile)
        raw = await services.call(RESOLVE, **binding, target=observation, **options)
        if not isinstance(raw, dict) or raw.get("status") != "ready":
            return None, reason_code(raw.get("reason") if isinstance(raw, dict) else None, "optical_point_unavailable")
        if not ready(raw, binding) or raw.get("observation_id") != observation["observation_id"]:
            return None, "optical_point_binding_mismatch"
        # An arrived session can observe its subject away from the guard.
        # This result cannot authorize another departure.
        holding = (profile.event_focus and raw.get("decision") == "observe"
                   and raw.get("reason") in (HELD, OUTSIDE))
        if effective_mode(profile) != "shadow" and not holding and (
                raw.get("attention_qualified") is not True or raw.get("decision") == "observe"):
            return None, reason_code(raw.get("reason"), "attention_physical_qualification_required")
        point = OpticalDestination.model_validate({k: raw[k] for k in OpticalDestination.model_fields if k in raw})
        if point.expires_at <= now:
            return None, "optical_plan_expired"
        duration = raw.get("outbound_seconds")
        if type(duration) not in (float, int):
            return None, "optical_duration_unavailable"
        return ResolvedTarget(optical_point=point, outbound_seconds=duration,
                              reason=reason_code(raw.get("reason"), "optical_point_ready")), ""
    except Exception:
        return None, "optical_point_resolution_failed"


def details(resolved: ResolvedTarget) -> dict:
    return dict(kind="optical_point", outbound_seconds=resolved.outbound_seconds,
                **resolved.optical_point.model_dump(mode="json", exclude_none=True))


@dataclass
class Visit:
    """Bind the plan and persisted reservations to a single outbound observation."""
    resolved: ResolvedTarget
    reservations: list[int] = field(default_factory=list)
    outbound: int = 0
    returning: int = 0
    return_pending: bool = False
    departure_blocker: str = ""

    def reserve(self, store, session_id: str, profile: AttentionProfile, *, returning: bool):
        if not session_id or self.resolved.optical_point.decision != "move":
            return None
        if self.outbound + self.returning >= 2 * OPTICAL_COMMANDS_PER_LEG:
            return None
        if returning:
            if not self.outbound or self.returning >= OPTICAL_COMMANDS_PER_LEG:
                return None
        else:
            limit = 2 * OPTICAL_COMMANDS_PER_LEG - 1 if direct_options(profile) else OPTICAL_COMMANDS_PER_LEG
            if self.returning or self.outbound >= limit:
                return None
        if profile.campaign_command_budget or store.campaign_command_budget(profile):
            receipt = store.reserve_campaign_command(profile, returning=returning)
            if not receipt:
                return None
        else:
            receipt = {"command": len(self.reservations) + 1, "returning": returning}
        self.reservations.append(receipt["command"])
        self.outbound += int(not returning)
        self.returning += int(returning)
        store.update_session(session_id, details=self.counts(), arm_recovery=True)
        return receipt

    def counts(self) -> dict:
        return dict(outbound_commands=self.outbound, return_commands=self.returning,
                    commands=len(self.reservations), reservations=list(self.reservations))

    def refused(self, command_id: str) -> dict:
        return dict(kind="optical_point", command_id=command_id, status="failed", physical_state="stopped",
                    decision=self.resolved.optical_point.decision, reason="route_evidence_expired",
                    acknowledged_commands=0, movement_observed=False, arrival_verified=False, photo_verified=False,
                    return_verified=False, recovery_required=False, **self.counts())

    def _matches(self, result, command_id: str) -> bool:
        return (isinstance(result, dict) and result.get("command_id") == command_id
                and result.get("kind") == "optical_point"
                and result.get("decision") == self.resolved.optical_point.decision)

    def _acknowledged(self, result: dict) -> int | None:
        count = result.get("acknowledged_commands")
        return count if type(count) is int and 0 <= count <= len(self.reservations) else None

    def evidence(self, result, command_id: str) -> dict:
        """Record local reservations even if the camera receipt is missing or inconsistent."""
        evidence = dict(details(self.resolved), **self.counts())
        if self.departure_blocker:
            evidence["departure_blocker"] = self.departure_blocker
        if not self._matches(result, command_id):
            return evidence
        if (count := self._acknowledged(result)) is not None:
            evidence["acknowledged_commands"] = count
        for key in ("movement_observed", "arrival_verified", "photo_verified", "return_verified", "recovery_required"):
            if type(result.get(key)) is bool:
                evidence[key] = result[key]
        if result.get("departure_not_sent") is True:
            evidence["departure_not_sent"] = True
        if result.get("physical_state") in ("stopped", "moving", "unknown"):
            evidence["physical_state"] = result["physical_state"]
        for key in ("reason", "return_reason"):
            if code := reason_code(result.get(key), ""):
                evidence[key] = code
        return evidence

    def verified_arrival(self, result, command_id: str, session_id: str) -> bool:
        return bool(session_id and self._matches(result, command_id)
                    and result.get("event_focus_id") == session_id
                    and result.get("return_pending") is True and not self.return_pending
                    and result.get("status") == "completed" and self._counts_valid(result, self.counts())
                    and self.outbound and not self.returning and result["acknowledged_commands"]
                    and result["movement_observed"] and result["arrival_verified"] and not result["return_verified"])

    def verified_return(self, result, command_id: str, session_id: str) -> bool:
        counts = dict(commands=self.returning, return_commands=self.returning, outbound_commands=0,
                      reservations=self.reservations[self.outbound:])
        return bool(session_id and self.return_pending and isinstance(result, dict)
                    and result.get("command_id") == command_id and result.get("event_focus_id") == session_id
                    and result.get("kind") == "optical_point" and result.get("decision") == "return"
                    and result.get("status") == "completed" and self._counts_valid(result, counts)
                    and result["acknowledged_commands"] <= self.returning and result["return_verified"])

    def _counts_valid(self, result, counts: dict) -> bool:
        if (self._acknowledged(result) is None
                or (result.get("departure_not_sent") is True and result.get("status") != "failed")
                or result.get("physical_state") != "stopped" or result.get("recovery_required") is not False
                or any(result.get(k) != v for k, v in counts.items())
                or any(type(result[k]) is not int for k in ("commands", "outbound_commands", "return_commands"))
                or any(type(item) is not int for item in result["reservations"])
                or any(type(result.get(k)) is not bool for k in
                       ("movement_observed", "arrival_verified", "photo_verified", "return_verified"))):
            return False
        return True

    def observation_expired_before_dispatch(self, result) -> bool:
        if not self.reservations:
            return (result.get("reason") == "optical_observation_unavailable"
                    and self.departure_blocker in {"capture_expired", "observation_expired"})
        return result.get("departure_not_sent") is True and result.get("reason") == "route_evidence_expired"

    def verified_receipt(self, result, command_id: str, session_id: str = "") -> bool:
        decision = self.resolved.optical_point.decision
        if not self._matches(result, command_id) or not self._counts_valid(result, self.counts()):
            return False
        if result.get("departure_not_sent") is True:
            return (bool(session_id) and result.get("event_focus_id") == session_id
                    and decision == "move" and result.get("status") == "failed"
                    and self.outbound == 1 and not self.returning and not result["acknowledged_commands"]
                    and result.get("return_pending") is False and not result["movement_observed"]
                    and not result["arrival_verified"] and not result["photo_verified"] and not result["return_verified"])
        if self.reservations and not (self.returning and result["return_verified"]):
            return False
        if result.get("status") == "failed":
            # A failed photo after a confirmed return is different from losing the guard.
            return bool(self.reservations) or not result["movement_observed"]
        if result.get("status") != "completed" or not result["photo_verified"]:
            return False
        if decision == "guard":
            return not self.reservations and not result["movement_observed"]
        return bool(self.outbound and result["movement_observed"] and result["arrival_verified"])
