from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import re
import time
import uuid
from collections import deque
from copy import deepcopy
from dataclasses import dataclass, field, replace
from typing import Any, Callable

from pydantic import ValidationError

from toposync.runtime.notifications.events import EventBroadcaster
from toposync.runtime.services import ServiceRegistry
from toposync.runtime.pipelines.packet_contract import resolve_frame_freshness
from toposync.runtime.pipelines.inspection import frame_reference
from toposync.runtime.pipelines.runtime import Packet
from toposync_ext_cameras.panorama_navigation import MAXIMUM_LIVE_CENTER_ERROR_PIXELS
from toposync_ext_cameras.capture_service import navigation_capture_fps
from toposync_ext_cameras.ptz_controller import PtzControlError

from .models import (
    AttentionIntent,
    AttentionProfile,
    AttentionTarget,
    ControllerState,
    DeviceStatus,
    EventPolicy,
    PtzAttentionRequestConfig,
    ResolvedTarget,
    WorldAnchor,
    simple_region,
    effective_mode,
    operator_profile_id,
    target_in_region,
)
from .store import AttentionStore, ProfileNotFoundError
from . import bindings, event_focus, optical_point, routes
from .framing import FramingContinuity, framing_status, group_framing_status, observe_framing


_LIVE_SERVICES = (
    "cameras.views.resolve_target",
    "cameras.control.acquire",
    "cameras.control.renew",
    "cameras.control.submit",
    "cameras.control.release",
    "cameras.control.snapshot",
    "cameras.control.emergency_stop",
)
_MAX_EVENTS_PER_DEVICE = 4096
_RECOVERY_FAULT = "process_restarted_position_unknown"
_LOGGER = logging.getLogger(__name__)


class _LeaseOwnershipLostError(RuntimeError):
    pass


class _CommandOwnershipStaleError(RuntimeError):
    pass


class _CampaignExpiredError(RuntimeError):
    pass


class _ControlOccupiedError(RuntimeError):
    pass


class _AutomationNotReadyError(RuntimeError):
    pass


def _failure_details(error: Exception, stage: str) -> dict:
    detail = getattr(error, "detail", None)
    code = (detail.get("code") if isinstance(detail, dict) else getattr(error, "code", None))
    if isinstance(error, _AutomationNotReadyError):
        code = str(error)
    return {"failure_stage": stage, "cause_type": type(error).__name__,
            "cause_code": str(code or getattr(error, "failure_code", "unknown"))[:200]}


@dataclass(slots=True)
class _TrackedEvent:
    intent: AttentionIntent
    resolved: ResolvedTarget | None
    opened_monotonic: float
    last_seen_monotonic: float
    candidate_received_monotonic: float | None = None
    closed_monotonic: float | None = None
    following_view: ResolvedTarget | None = None
    following_since: float | None = None
    following_confirmed: bool = False
    following_invalid_reason: str = ""
    resolution_reason: str = ""
    observation_expired: bool = False
    expected_group_member_event_ids: tuple[str, ...] | None = None
    framing_continuity: FramingContinuity = field(default_factory=FramingContinuity)
    arrival_geometry: dict | None = None
    interest_started_monotonic: float | None = None
    qualification_closed_monotonic: float | None = None
    observation_hold_until: float | None = None

    def __post_init__(self) -> None:
        if self.interest_started_monotonic is None:
            self.interest_started_monotonic = self.opened_monotonic
        if self.expected_group_member_event_ids is None:
            self.expected_group_member_event_ids = self.intent.group_member_event_ids

    def invalidate_following(self, reason: str) -> None:
        # Keep the last qualified position for grace, never as a live fallback.
        self.following_view = None
        self.following_since = None
        self.following_confirmed = False
        self.following_invalid_reason = reason
        self.framing_continuity.interrupt(reason)

    @property
    def open(self) -> bool:
        return self.closed_monotonic is None


@dataclass(slots=True)
class _DeviceRuntime:
    ptz_device_id: str
    profile_id: str
    state: ControllerState = "IDLE"
    state_since: float = field(default_factory=time.time)
    events: dict[str, _TrackedEvent] = field(default_factory=dict)
    active_key: str = ""
    candidate_key: str = ""
    lease_id: str = ""
    fence: int | str | None = None
    lease_expires_at: float = 0.0
    next_renew_at: float = 0.0
    command_id: str = ""
    command_event_key: str = ""
    command_preset: str = ""
    command_target_key: str = ""
    command_started_monotonic: float | None = None
    automation_suspended: bool = False
    waiting_for_control: bool = False
    navigation_task: asyncio.Task | None = None
    optical_visit: optical_point.Visit | None = None
    focus_history: event_focus.FocusHistory = field(default_factory=event_focus.FocusHistory)
    navigation_progress: dict | None = None
    retargeting: bool = False
    target_image: tuple[str, Any] | None = None
    capture_owner_id: str = ""
    capture_open_task: asyncio.Task | None = None
    motion_epoch: int | str | None = None
    settle_deadline: float = 0.0
    focused_since: float | None = None
    focused_started_monotonic: float | None = None
    grace_deadline_monotonic: float | None = None
    cooldown_deadline_monotonic: float | None = None
    last_heartbeat_at: float | None = None
    movement_times: deque[float] = field(default_factory=deque)
    session_id: str = ""
    session_started_monotonic: float | None = None
    fault: str = ""
    last_rate_limit_key: str = ""
    recovery_required: bool = False
    campaign_deadline_monotonic: float | None = None
    campaign_expired: bool = False
    campaign_finishing: bool = False
    manual_return_deadline_monotonic: float | None = None


@dataclass(frozen=True, slots=True)
class _OperatorBinding:
    profile_id: str
    camera_id: str
    source_id: str
    composition_id: str
    priority: int
    hold_after_close_seconds: float
    hold_after_border_seconds: float
    hold_after_interior_seconds: float
    preview_follow_views: bool


class PtzAttentionController:
    """Global, in-memory arbiter for every pipeline targeting a PTZ device."""

    def __init__(
        self,
        *,
        store: AttentionStore,
        services: ServiceRegistry,
        config_store: Any = None,
        clock: Callable[[], float] = time.time,
        monotonic_clock: Callable[[], float] | None = None,
        tick_interval_seconds: float = 0.2,
    ) -> None:
        self.store = store
        self.config_store = config_store
        self.services = services
        self.events = EventBroadcaster(max_queue_size=250)
        self._clock = clock
        self._monotonic_clock = monotonic_clock or (time.monotonic if clock is time.time else clock)
        self._tick_interval_seconds = max(0.05, float(tick_interval_seconds))
        self._devices: dict[str, _DeviceRuntime] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._operator_bindings: dict[tuple[str, str, str], _OperatorBinding] = {}
        self._task: asyncio.Task[None] | None = None
        self._closed = False
        self._navigation_finished = asyncio.Event()
        self._preparations: dict[str, tuple[asyncio.Task, float]] = {}
        self._clock_scope = uuid.uuid4().hex

    def service_status(self, profile: AttentionProfile | None = None) -> dict[str, bool]:
        known = getattr(self.services, "_services", {})
        required = _LIVE_SERVICES
        if profile is not None and (profile.panorama_element_id or profile.optical_point):
            required = tuple(item for item in required if item != "cameras.views.resolve_target")
            required += optical_point.SERVICES if profile.optical_point else (
                "cameras.panorama.resolve_target", "cameras.panorama.navigate_attention")
            if profile.event_focus:
                required += optical_point.FOCUS_SERVICES
            if profile.uses_attention_routes:
                required += ("cameras.panorama.check_attention_route", "cameras.panorama.resolve_attention_route",
                             "cameras.panorama.run_attention_route")
            if profile.requires_round_trip:
                required += ("cameras.control.automation_suspension", "occurrences.capture_confirmed")
        return {service_id: service_id in known for service_id in required}

    def has_service(self, service_id: str) -> bool:
        return bool(
            self.service_status().get(
                service_id, service_id in getattr(self.services, "_services", {})
            )
        )

    def register_operator_binding(
        self,
        config: PtzAttentionRequestConfig,
        *,
        pipeline_name: str,
        node_id: str,
    ) -> str:
        """Register a declared pipeline policy; this never sends a camera command."""
        if not (
            config.camera_id
            and config.source_id
            and config.composition_id
            and (config.native_tracking_disabled_confirmed or config.preview_follow_views)
        ):
            raise ValueError("operator_live_requirements_not_met")
        key = (config.camera_id, str(pipeline_name or "").strip(), str(node_id or "").strip())
        if not key[1] or not key[2]:
            raise ValueError("operator_context_required")
        binding = _OperatorBinding(
            profile_id=operator_profile_id(config.camera_id),
            camera_id=config.camera_id,
            source_id=config.source_id,
            composition_id=config.composition_id,
            priority=config.priority,
            hold_after_close_seconds=(8. if config.hold_after_close_seconds is None else config.hold_after_close_seconds),
            hold_after_border_seconds=(3. if config.hold_after_border_seconds is None else config.hold_after_border_seconds),
            hold_after_interior_seconds=(12. if config.hold_after_interior_seconds is None else config.hold_after_interior_seconds),
            preview_follow_views=config.preview_follow_views,
        )
        if any(other_key != key and other_key[0] == config.camera_id
               and other.preview_follow_views != config.preview_follow_views
               for other_key, other in self._operator_bindings.items()):
            raise ValueError("camera_operator_mode_conflict")
        previous = self._operator_bindings.get(key)
        if previous is not None and previous != binding:
            runtime = self._devices.get(config.camera_id)
            if runtime is not None and (
                runtime.lease_id
                or runtime.state not in {"IDLE", "MANUAL_OVERRIDE", "FAULT"}
            ):
                raise ValueError("operator_binding_change_while_active")
        self._operator_bindings[key] = binding
        return f"operator:{key[1]}:{key[2]}"

    async def start(self) -> None:
        if self._closed:
            raise RuntimeError("controller is closed")
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="ptz-attention-controller")

    async def shutdown(self) -> None:
        self._closed = True
        for task, _ in self._preparations.values():
            task.cancel()
        await asyncio.gather(*(task for task, _ in self._preparations.values()), return_exceptions=True)
        self._preparations.clear()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        for device_id in list(self._devices):
            async with self._lock_for(device_id):
                runtime = self._devices[device_id]
                profile = self.store.get_profile(runtime.profile_id)
                position_unknown = self._position_may_require_recovery(
                    runtime,
                    profile=profile,
                )
                released = await self._stop_and_release(
                    runtime,
                    profile=profile,
                    emergency=True,
                )
                recovery_reason = _RECOVERY_FAULT if position_unknown else "shutdown_cleanup_failed"
                if position_unknown or not released:
                    self._mark_recovery_required(runtime, reason=recovery_reason)
                self._end_session(
                    runtime,
                    outcome="shutdown" if released else "shutdown_cleanup_failed",
                )
                runtime.events.clear()
                if position_unknown or not released:
                    runtime.fault = recovery_reason
                    self._set_state(runtime, "FAULT", self._clock())
                    if profile is not None:
                        self._record(
                            profile,
                            runtime,
                            action="fault",
                            reason=runtime.fault,
                            details={"cleanup_confirmed": released},
                        )

    async def _run(self) -> None:
        while True:
            try:
                await asyncio.wait_for(self._navigation_finished.wait(), self._tick_interval_seconds)
            except asyncio.TimeoutError:
                pass
            self._navigation_finished.clear()
            await self.tick_once()

    async def tick_once(self) -> None:
        for profile in self.store.list_profiles():
            runtime = self._runtime_for(profile)
            async with self._lock_for(profile.ptz_device_id):
                current = self.store.get_profile(profile.id)
                if current is None or current.ptz_device_id != profile.ptz_device_id:
                    continue
                profile, runtime = current, self._runtime_for(current)
                try:
                    await self._evaluate(profile, runtime, self._monotonic_clock())
                    await self._prepare_idle_camera(profile, runtime)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    _LOGGER.debug(
                        "PTZ Attention controller tick failed for profile=%s",
                        profile.id,
                        exc_info=True,
                    )
                    await self._fault(profile, runtime, "controller_tick_failed")

    async def _prepare_idle_camera(self, profile: AttentionProfile, runtime: _DeviceRuntime) -> None:
        previous = self._preparations.get(profile.ptz_device_id)
        service = ("cameras.panorama.prepare_optical_point" if profile.optical_point
                   else "cameras.panorama.prepare_attention")
        eligible = (not self._closed and profile.mode == "live_panorama" and runtime.state == "IDLE"
            and not runtime.lease_id and not runtime.campaign_finishing
            and bool(profile.optical_point or profile.panorama_element_id) and self.has_service(service))
        if not eligible:
            if previous is not None:
                previous[0].cancel()
                await asyncio.gather(previous[0], return_exceptions=True)
                self._preparations.pop(profile.ptz_device_id, None)
            return
        now = self._monotonic_clock()
        if previous is not None and (not previous[0].done() or now < previous[1]):
            return
        context = (optical_point.context(profile) if profile.optical_point else dict(
            camera_id=profile.camera_id, source_id=profile.source_id,
            composition_id=profile.composition_id, element_id=profile.panorama_element_id))
        task = asyncio.create_task(self.services.call(service, **context))
        task.add_done_callback(lambda result: None if result.cancelled() else result.exception())
        # Refresh before the adapter's 30-second metadata validity expires.
        self._preparations[profile.ptz_device_id] = (task, now + 15)

    async def observe_member(self, profile_id: str, pipeline_name: str, node_id: str, packet: Packet) -> None:
        """Update an already admitted participant; raw passages cannot open attention."""
        profile = self.store.get_profile(profile_id)
        subject = packet.payload.get("subject")
        reference = frame_reference(packet)
        if (profile is None or not profile.follow_view_updates or not profile.panorama_element_id
                or not isinstance(subject, dict) or subject.get("type") != "event"
                or not subject.get("id") or subject.get("id") != packet.payload.get("event_id")
                or reference is None):
            return
        runtime = self._runtime_for(profile)
        for tracked in list(runtime.events.values()):
            previous = tracked.intent.framing_observation
            if (tracked.resolved is None or previous is None
                    or tracked.intent.profile_id != profile.id
                    or tracked.intent.pipeline_name != pipeline_name or tracked.intent.node_id != node_id
                    or tracked.intent.target_member_event_id != subject["id"]
                    or (not tracked.open and not tracked.observation_expired)
                    or self._monotonic_clock() >= self._continuation_deadline(profile, tracked)
                    or any(reference[key] != value for key, value in (
                        ("device_id", previous.camera_id), ("source_id", previous.source_id),
                        ("capture_instance", previous.capture_instance), ("generation", previous.generation)))):
                continue
            participants = tracked.intent.event_evidence.get("matched_members", [])
            if any(member.get("id") == subject["id"] and member.get("label") != subject.get("category")
                   for member in participants if isinstance(member, dict)):
                continue
            # Merge delivery may lag behind the relation branch's newer observation.
            if reference["sequence"] < previous.sequence:
                continue
            try:
                target = AttentionTarget(world_anchor=packet.payload.get("world_anchor"))
            except ValidationError:
                target = None
            framing = observe_framing(packet, subject.get("bbox01"), target)
            if framing is None or framing.panorama is None:
                target = None
            intent = tracked.intent.model_copy(update={
                "lifecycle": "close" if packet.lifecycle.value == "close" else "update",
                "target": target, "framing_observation": framing,
                "capture_evidence": packet.payload.get("capture_evidence"),
                "event_at": packet.created_at, "received_at": self._clock(),
            })
            await self.submit_intent(intent, observation_packet=packet, member_observation=True)

    async def submit_intent(self, intent: AttentionIntent, *, observation_packet: Packet | None = None,
                            member_observation: bool = False) -> None:
        await self._submit_intent(intent, member_observation=member_observation)
        profile = self.store.get_profile(intent.profile_id)
        if profile is None or not profile.follow_view_updates:
            return
        runtime = self._runtime_for(profile)
        selected = runtime.events.get(runtime.active_key)
        if (observation_packet is None or selected is None or selected.intent.key != intent.key
                or runtime.state not in {"ACQUIRING", "FOLLOWING", "FOCUSED"}
                or selected.intent.framing_observation != intent.framing_observation
                or not selected.open or selected.following_invalid_reason):
            return
        from .framing import target_image_seed
        seed = target_image_seed(observation_packet, intent.framing_observation, now=self._clock())
        # One selected image per device, never one image per queued occurrence.
        runtime.target_image = (intent.key, seed) if seed is not None else None

    async def _submit_intent(self, intent: AttentionIntent, *, member_observation: bool = False) -> None:
        profile = self.store.get_profile(intent.profile_id)
        if profile is None:
            self._record_missing_profile(intent)
            return
        if profile.ptz_device_id != intent.ptz_device_id:
            self._record(
                profile,
                None,
                state="FAULT",
                action="intent_rejected",
                reason="intent_device_mismatch",
                intent=intent,
            )
            return

        runtime = self._runtime_for(profile)
        async with self._lock_for(profile.ptz_device_id):
            current = self.store.get_profile(profile.id)
            if current is None or current.ptz_device_id != profile.ptz_device_id:
                return
            profile, runtime = current, self._runtime_for(current)
            now = self._monotonic_clock()
            runtime.last_heartbeat_at = self._clock()
            if await self._expire_campaign(profile, runtime):
                return
            if await self._finish_campaign(profile, runtime):
                return
            if runtime.recovery_required:
                runtime.fault = runtime.fault or _RECOVERY_FAULT
                if runtime.state != "RETURNING":
                    self._set_state(runtime, "FAULT", now)
                self._record(
                    profile,
                    runtime,
                    action="intent_ignored",
                    reason="return_home_required_after_restart",
                    intent=intent,
                )
                return
            if profile.mode == "paused":
                if runtime.state != "RETURNING":
                    self._set_state(runtime, "MANUAL_OVERRIDE", now)
                self._record(
                    profile,
                    runtime,
                    action="intent_ignored",
                    reason="profile_paused",
                    intent=intent,
                )
                return
            if profile.mode == "disabled":
                self._record(
                    profile,
                    runtime,
                    action="intent_ignored",
                    reason="profile_disabled",
                    intent=intent,
                )
                return
            if runtime.state == "FAULT":
                self._record(
                    profile,
                    runtime,
                    action="intent_ignored",
                    reason="controller_fault",
                    intent=intent,
                )
                return
            if runtime.state == "MANUAL_OVERRIDE" and not runtime.automation_suspended:
                self._record(
                    profile,
                    runtime,
                    action="intent_ignored",
                    reason="manual_override",
                    intent=intent,
                )
                return

            operator_binding = self._operator_bindings.get(
                (profile.ptz_device_id, intent.pipeline_name, intent.node_id)
            )
            if profile.operator_managed and operator_binding is None:
                self._record(
                    profile,
                    runtime,
                    action="intent_rejected",
                    reason="operator_binding_missing",
                    intent=intent,
                )
                return
            if profile.operator_managed and (
                operator_binding.camera_id != profile.camera_id
                or operator_binding.source_id != profile.source_id
                or operator_binding.composition_id != profile.composition_id
            ):
                self._record(
                    profile,
                    runtime,
                    action="intent_rejected",
                    reason="operator_binding_mismatch",
                    intent=intent,
                )
                return
            if profile.operator_managed:
                governed = intent.model_copy(
                    update={
                        "priority": operator_binding.priority,
                        "hold_after_close_seconds": (operator_binding.hold_after_border_seconds if intent.close_cause == "border"
                            else operator_binding.hold_after_interior_seconds if intent.close_cause == "interior"
                            else operator_binding.hold_after_close_seconds),
                    }
                )
            else:
                policy = next(
                    (item for item in profile.event_policies if item.event_type == intent.event_type),
                    None,
                )
                if policy is None:
                    self._record(
                        profile,
                        runtime,
                        action="intent_rejected",
                        reason="event_policy_missing",
                        intent=intent,
                    )
                    return
                if not policy.enabled:
                    self._record(
                        profile,
                        runtime,
                        action="intent_ignored",
                        reason="event_policy_disabled",
                        intent=intent,
                    )
                    return
                governed = intent.model_copy(
                    update={
                        "priority": policy.priority,
                        "preferred_view_id": intent.preferred_view_id or policy.preferred_view_id,
                    }
                )

            existing = runtime.events.get(governed.key)
            if profile.event_focus and governed.lifecycle != "close":
                issue = await bindings.event_focus_binding_issue(self.config_store, profile, governed)
                if not issue and (event_focus.expiry(governed) <= self._clock() or (
                        existing and event_focus.expiry(governed) != event_focus.expiry(existing.intent))):
                    issue = "event_focus_expired"
                if issue:
                    self._record(profile, runtime, action="intent_rejected", reason=issue, intent=governed)
                    return
            if profile.requires_round_trip and governed.lifecycle != "close":
                same_member = event_focus.same_member if profile.event_focus else optical_point.same_subject
                if existing and (existing.intent.event_type != governed.event_type
                                 or existing.intent.occupancy_id != governed.occupancy_id
                                 or existing.intent.subject_category != governed.subject_category
                                 or (profile.optical_point and not same_member(existing.intent, governed))):
                    existing.invalidate_following("route_subject_changed")
                    self._record(profile, runtime, action="intent_rejected", reason="route_subject_changed", intent=governed)
                    return
                if existing is None and not profile.event_focus and self.store.route_attempted(governed, mode=effective_mode(profile)):
                    self._record(profile, runtime, action="intent_ignored", reason="route_already_attempted", intent=governed)
                    return
            if member_observation and (existing is None or existing.resolved is None
                    or not governed.target_member_event_id
                    or governed.target_member_event_id != existing.intent.target_member_event_id):
                return
            if existing and now >= self._continuation_deadline(profile, existing):
                await self._evaluate(profile, runtime, now)
                return
            if (existing and governed.lifecycle != "close" and existing.intent.target_member_event_id
                    and governed.target_member_event_id != existing.intent.target_member_event_id):
                existing.invalidate_following("target_member_changed")
                self._record(profile, runtime, action="intent_rejected", reason="target_member_changed", intent=governed)
                return
            if (existing and existing.qualification_closed_monotonic is not None
                    and not member_observation and governed.lifecycle != "close"):
                return
            if (existing and (existing.open or existing.observation_expired)
                    and existing.expected_group_member_event_ids is not None and governed.lifecycle != "close"):
                # Missing metadata or partial membership cannot downgrade a known group to a point request.
                previous_members = set(existing.expected_group_member_event_ids)
                incoming_members = set(governed.group_member_event_ids or ())
                governed = governed.model_copy(update={"group_member_event_ids": tuple(sorted(
                    incoming_members if previous_members.issubset(incoming_members) else previous_members))})
            observation_age = max(0.0, max(self._clock(), governed.received_at) - governed.event_at)
            if governed.framing_observation:
                observation_age = max(observation_age, self._clock() - governed.framing_observation.published_at)
            if governed.group_framing:
                observation_age = max(observation_age, self._clock() - governed.group_framing.oldest_published_at)
            if (profile.follow_view_updates or profile.requires_round_trip) and governed.lifecycle != "close":
                freshness = resolve_frame_freshness(
                    Packet.create(stream_id=governed.key, payload={"capture_evidence": governed.capture_evidence}),
                    now_unix=self._clock(),
                )
                capture = governed.capture_evidence or {}
                previous_capture = existing.intent.capture_evidence if existing else None
                reason = freshness.reason if freshness.age_seconds is None else ""
                if ((governed.target is None or governed.target.bbox01 is not None)
                        and not (profile.panorama_element_id and governed.group_member_event_ids is not None)):
                    reason = "mapped_target_required"
                if existing and not existing.open and not existing.observation_expired:
                    reason = "closed_tracking_event"
                if previous_capture and (
                    capture.get("capture_instance") != previous_capture.get("capture_instance")
                    or capture.get("generation") != previous_capture.get("generation")
                ):
                    reason = "tracking_capture_epoch_changed"
                elif (not reason and existing and existing.intent.target_member_event_id
                        and governed.framing_observation is not None
                        and existing.intent.framing_observation is not None
                        and governed.framing_observation.camera_id == existing.intent.framing_observation.camera_id
                        and governed.framing_observation.source_id == existing.intent.framing_observation.source_id
                        and previous_capture and capture["sequence"] < previous_capture["sequence"]
                        and capture["published_at"] <= previous_capture["published_at"]):
                    # The relation and raw participant branches can deliver out of order.
                    return
                elif (not reason and existing and governed.lifecycle == "update"
                        and governed.framing_observation is not None
                        and governed.framing_observation == existing.intent.framing_observation
                        and governed.target == existing.intent.target
                        and governed.group_member_event_ids == existing.intent.group_member_event_ids
                        and governed.group_framing == existing.intent.group_framing
                        and capture == previous_capture
                        and observation_age < self._observation_timeout(profile)):
                    # Another relation member may publish without a new observation of this target.
                    return
                elif previous_capture and not reason and capture["sequence"] <= previous_capture["sequence"]:
                    reason = "non_increasing_capture_sequence"
                elif previous_capture and not reason and capture["published_at"] <= previous_capture["published_at"]:
                    reason = "non_increasing_capture_timestamp"
                if reason:
                    if existing:
                        existing.invalidate_following(reason)
                    self._record(profile, runtime, action="intent_ignored", reason=reason, intent=governed)
                    return
                observation_age = max(observation_age, freshness.age_seconds)
            observed_monotonic = now - observation_age
            # A route's photo window starts at the first observation, including
            # time spent in the pipeline before the controller received it.
            interest_started = observed_monotonic if profile.requires_round_trip else now
            if existing is not None:
                interest_started = existing.interest_started_monotonic
            observation_timeout = self._observation_timeout(profile)
            if governed.lifecycle != "close" and observation_age >= observation_timeout:
                if existing and (profile.follow_view_updates or profile.requires_round_trip):
                    existing.invalidate_following("observation_expired")
                elif existing:
                    existing.framing_continuity.interrupt("observation_expired")
                elif (profile.follow_view_updates or profile.requires_round_trip) and governed.lifecycle == "open":
                    self._prune_events(runtime, now=now, stale_timeout=profile.stale_timeout_seconds)
                    if len(runtime.events) < _MAX_EVENTS_PER_DEVICE:
                        runtime.events[governed.key] = _TrackedEvent(
                            intent=governed, resolved=None, opened_monotonic=now,
                            last_seen_monotonic=observed_monotonic, closed_monotonic=now,
                            interest_started_monotonic=interest_started,
                            observation_expired=True)
                self._record(
                    profile,
                    runtime,
                    action="intent_ignored",
                    reason="observation_expired",
                    intent=governed,
                )
                return

            if existing and governed.lifecycle != "close" and governed.group_member_event_ids is not None:
                # Retain newly requested members without rewriting the last qualified position held in grace.
                existing.expected_group_member_event_ids = governed.group_member_event_ids
            group_lost = not governed.group_framing_complete
            if existing and existing.resolved is not None and existing.intent.group_framing and governed.lifecycle != "close":
                from toposync_ext_cameras.panorama_navigation import group_framing_update_valid
                group_lost = group_lost or not group_framing_update_valid(existing.intent.group_framing.model_dump(mode="json"),
                    governed.group_framing.model_dump(mode="json") if governed.group_framing else None)
            if (profile.follow_view_updates and governed.lifecycle != "close" and existing and existing.resolved is not None
                    and (existing.intent.group_framing is not None or (
                        existing.intent.framing_observation is not None and existing.intent.framing_observation.panorama is not None))
                    and (group_lost or (governed.group_framing is None
                        and (governed.framing_observation is None or governed.framing_observation.panorama is None)))):
                # Keep the last complete intent through grace; a ground point cannot reacquire a framed subject.
                existing.invalidate_following("following_framing_unavailable")
                if existing.open:
                    existing.closed_monotonic = now
                    existing.observation_expired = True
                self._record(profile, runtime, action="intent_rejected",
                             reason="following_framing_unavailable", intent=governed)
                await self._evaluate(profile, runtime, now)
                return

            if governed.lifecycle == "update":
                recovering_observation = bool((profile.follow_view_updates or profile.requires_round_trip)
                                             and existing and existing.observation_expired)
                if existing is None or (not existing.open and not recovering_observation):
                    self._record(
                        profile,
                        runtime,
                        action="intent_ignored",
                        reason="unknown_update",
                        intent=governed,
                    )
                    return
                if existing.resolved is None:
                    # An observed event can enter the valid region after its initial rejection.
                    if governed.target is None and not (profile.panorama_element_id and governed.group_member_event_ids is not None):
                        self._record(profile, runtime, action="intent_ignored",
                                     reason="target_missing_or_invalid", intent=governed)
                        return
                elif profile.follow_view_updates and not recovering_observation:
                    await self._follow_update(profile, runtime, existing, governed, observed_monotonic)
                    return
                elif not recovering_observation and not profile.requires_round_trip:
                    if profile.panorama_element_id and not governed.group_framing_complete:
                        self._record(profile, runtime, action="intent_rejected", reason="group_framing_unavailable", intent=governed)
                        return
                    existing.last_seen_monotonic = max(existing.last_seen_monotonic, observed_monotonic)
                    retained = {"target": existing.intent.target}
                    if existing.intent.group_member_event_ids is not None:
                        # With following disabled, updates keep the original qualified target and its evidence.
                        retained.update(group_member_event_ids=existing.intent.group_member_event_ids,
                            group_framing=existing.intent.group_framing, framing_observation=existing.intent.framing_observation)
                    existing.intent = governed.model_copy(update=retained)
                    existing.framing_continuity.observe(existing.intent.framing_observation, profile, self._clock())
                    return

            if governed.lifecycle == "close":
                if (not member_observation and profile.follow_view_updates and profile.panorama_element_id
                        and existing and existing.intent.target_member_event_id and existing.resolved is not None
                        and (existing.open or existing.observation_expired)):
                    if existing.qualification_closed_monotonic is None:
                        existing.qualification_closed_monotonic = now
                        self._record(profile, runtime, action="qualification_closed", reason="relation_ended",
                            intent=existing.intent, details={"continuation_seconds_remaining": max(0.,
                                self._continuation_deadline(profile, existing) - now)})
                    await self._evaluate(profile, runtime, now)
                    return
                if existing is not None:
                    existing.observation_expired = False
                if existing is None or not existing.open:
                    shadow_completed = (
                        profile.requires_round_trip
                        and effective_mode(profile) == "shadow"
                        and self.store.shadow_route_completed(profile, governed.key)
                    )
                    self._record(
                        profile,
                        runtime,
                        action="intent_ignored",
                        reason="route_shadow_completed" if shadow_completed else "unknown_close",
                        intent=governed,
                    )
                    return
                age = max(0., self._clock() - governed.event_at)
                # Parking closes the last emitted packet. Its age already
                # includes the observed gap reported by the selected member.
                unseen = (max(governed.unobserved_seconds, age) if profile.event_focus
                          else governed.unobserved_seconds + age)
                existing.intent = existing.intent.model_copy(update={
                    "close_cause": governed.close_cause,
                    "unobserved_seconds": unseen,
                    "hold_after_close_seconds": governed.hold_after_close_seconds})
                existing.closed_monotonic = now
                # A pending click may finish within the operator's existing
                # grace. Do not reopen the event or create a new departure.
                if (profile.event_focus and runtime.active_key == governed.key
                        and runtime.state == "ACQUIRING" and runtime.optical_visit
                        and not runtime.optical_visit.outbound and governed.close_cause != "border"
                        and governed.event_evidence.get("parking_observation_lost") is True):
                    existing.observation_hold_until = now + self._remaining_hold(profile, existing.intent)
                stationary = governed.event_evidence.get("stationary_event")
                if (effective_mode(profile) == "live_panorama" and not profile.follow_view_updates
                        and profile.same_head_observer_acknowledged
                        and governed.event_evidence.get("observer_camera_id") == profile.camera_id
                        and isinstance(stationary, dict)
                        and stationary.get("reason") in {"source_reset", "evidence_gap", "evidence_timeout", "unconfirmed"}
                        and governed.close_cause != "border" and self._remaining_hold(profile, existing.intent) > 0
                        and runtime.state == "ACQUIRING" and runtime.active_key == governed.key
                        and runtime.command_event_key == governed.key and runtime.lease_id
                        and runtime.navigation_task is not None and not runtime.navigation_task.done()):
                    # Preserve the fixed region through our own observation interruption, never object presence.
                    existing.observation_hold_until = min(runtime.settle_deadline,
                        existing.interest_started_monotonic + profile.max_focus_seconds)
                    self._record(profile, runtime, action="interest_retained", reason="own_motion_observation_lost",
                        intent=governed, details={"remaining_seconds": max(0., existing.observation_hold_until - now)})
                existing.framing_continuity.interrupt("event_closed")
                self._record(
                    profile,
                    runtime,
                    action="event_closed",
                    reason="close_received",
                    intent=governed,
                    details={"close_cause": governed.close_cause, "unobserved_seconds": unseen,
                             "remaining_hold_seconds": self._remaining_hold(profile, existing.intent)},
                )
                await self._evaluate(profile, runtime, now)
                return

            if existing is not None and existing.open and existing.resolved is not None and not profile.requires_round_trip:
                if profile.follow_view_updates and governed.group_framing is not None:
                    await self._follow_update(profile, runtime, existing, governed, observed_monotonic)
                    return
                existing.last_seen_monotonic = max(existing.last_seen_monotonic, observed_monotonic)
                return

            self._prune_events(runtime, now=now, stale_timeout=profile.stale_timeout_seconds)
            if governed.key not in runtime.events and len(runtime.events) >= _MAX_EVENTS_PER_DEVICE:
                self._record(
                    profile,
                    runtime,
                    action="intent_rejected",
                    reason="device_event_capacity_reached",
                    intent=governed,
                )
                return

            resolved, resolution_reason = await self._resolve(profile, governed)
            if resolved is None:
                reason = resolution_reason
                live = effective_mode(profile) in {"live_preset", "live_panorama"}
                outside_region = reason in {"target_outside_attention_region", "outside_validated_region"}
                if live and not profile.requires_round_trip and not outside_region and reason != "group_framing_unavailable":
                    await self._fault(profile, runtime, reason, intent=governed)
                else:
                    if existing is None or runtime.active_key != governed.key:
                        runtime.events[governed.key] = _TrackedEvent(
                            intent=governed, resolved=None, opened_monotonic=now,
                            last_seen_monotonic=observed_monotonic, resolution_reason=reason,
                            interest_started_monotonic=interest_started,
                            qualification_closed_monotonic=existing.qualification_closed_monotonic if existing else None,
                        )
                    if existing is None or existing.resolution_reason != reason:
                        self._record(
                            profile, runtime, action="intent_rejected" if live else "shadow_blocked",
                            reason=reason, intent=governed
                        )
                    if existing is not None and runtime.active_key == governed.key:
                        # Grace still refers to the last qualified position.
                        existing.resolution_reason = reason
                        if profile.requires_round_trip:
                            existing.invalidate_following(reason)
                return

            if not resolved.optical_point and resolved.panorama is None and resolved.view_id not in profile.eligible_view_ids:
                reason = "resolved_view_not_eligible"
                if effective_mode(profile) in {"live_preset", "live_panorama"}:
                    await self._fault(profile, runtime, reason, intent=governed)
                else:
                    self._record(
                        profile, runtime, action="shadow_blocked", reason=reason, intent=governed
                    )
                return
            if resolved.confidence < profile.minimum_target_confidence:
                self._record(
                    profile,
                    runtime,
                    action="intent_rejected",
                    reason="target_confidence_below_minimum",
                    intent=governed,
                    preset_token=resolved.preset_token,
                )
                return

            if profile.requires_round_trip and existing and existing.open and existing.resolved:
                pending_focus = profile.event_focus and runtime.active_key != governed.key
                if pending_focus and observed_monotonic - existing.last_seen_monotonic >= observation_timeout:
                    # A genuine gap between captures cannot count toward confirmation.
                    # Keep the original interest lifetime and the identity of the event.
                    existing.opened_monotonic = now
                existing.intent = governed
                existing.resolved = resolved
                existing.last_seen_monotonic = observed_monotonic
                existing.following_invalid_reason = ""
                existing.resolution_reason = ""
                if profile.event_focus and runtime.active_key == governed.key:
                    runtime.focus_history.reacquire_until = 0.
                elif pending_focus and runtime.state in {"IDLE", "CANDIDATE"}:
                    # A fresh update can be the first eligible frame after cooldown.
                    await self._evaluate(profile, runtime, self._monotonic_clock())
                return
            runtime.events[governed.key] = _TrackedEvent(
                intent=governed,
                resolved=resolved,
                opened_monotonic=now,
                last_seen_monotonic=observed_monotonic,
                candidate_received_monotonic=now,
                interest_started_monotonic=interest_started,
                qualification_closed_monotonic=existing.qualification_closed_monotonic if existing else None,
            )
            runtime.events[governed.key].framing_continuity.observe(governed.framing_observation, profile, self._clock())
            if existing and existing.observation_expired and runtime.active_key == governed.key and runtime.state == "GRACE":
                # Fresh reacquisition must pass confirmation again; being held
                # after a lost observation is not a verified arrival.
                runtime.active_key = ""
                runtime.grace_deadline_monotonic = None
                self._set_state(runtime, "CANDIDATE", now)
            self._record(
                profile,
                runtime,
                action="candidate_opened",
                reason="target_resolved",
                intent=governed,
                preset_token=resolved.preset_token,
                details={"view_id": resolved.view_id, "confidence": resolved.confidence},
            )
            await self._evaluate(profile, runtime, self._monotonic_clock())

    async def pause(self, profile_id: str) -> AttentionProfile:
        profile = self._require_profile(profile_id)
        runtime = self._runtime_for(profile)
        async with self._lock_for(profile.ptz_device_id):
            current = self._require_profile(profile_id)
            if current.ptz_device_id != profile.ptz_device_id:
                raise RuntimeError("profile_changed")
            profile, runtime = current, self._runtime_for(current)
            if runtime.state == "RETURNING" and (runtime.manual_return_deadline_monotonic is not None or runtime.campaign_finishing):
                await self._fault(profile, runtime, "manual_return_cancelled")
                return profile
            paused = profile
            if profile.mode != "paused":
                paused = profile.model_copy(update={"mode": "paused", "resume_mode": profile.mode})
                self.store.replace_profile(paused)
            if self._position_may_require_recovery(runtime, profile=profile):
                self._mark_recovery_required(runtime, reason="paused_before_return")
            released = await self._stop_and_release(runtime, profile=paused, emergency=True)
            if not released:
                self._mark_recovery_required(runtime, reason="pause_cleanup_failed")
            self._end_session(runtime, outcome="paused")
            runtime.events.clear()
            runtime.active_key = ""
            runtime.candidate_key = ""
            runtime.grace_deadline_monotonic = None
            runtime.cooldown_deadline_monotonic = None
            if released:
                self._clear_command(runtime)
                if runtime.recovery_required:
                    # Suspension never certifies home or clears the durable recovery debt.
                    runtime.fault = runtime.fault or _RECOVERY_FAULT
                    self._set_state(runtime, "FAULT", self._clock())
                    self._record(paused, runtime, action="paused", reason="return_home_required")
                else:
                    runtime.fault = ""
                    self._set_state(runtime, "MANUAL_OVERRIDE", self._clock())
                    self._record(paused, runtime, action="paused", reason="manual_override_requested")
            else:
                runtime.fault = "pause_cleanup_failed"
                self._set_state(runtime, "FAULT", self._clock())
                self._record(paused, runtime, action="fault", reason=runtime.fault)
                raise RuntimeError(runtime.fault)
        return paused

    async def resume(self, profile_id: str) -> AttentionProfile:
        profile = self._require_profile(profile_id)
        runtime = self._runtime_for(profile)
        async with self._lock_for(profile.ptz_device_id):
            current = self._require_profile(profile_id)
            if current.ptz_device_id != profile.ptz_device_id:
                raise RuntimeError("profile_changed")
            profile, runtime = current, self._runtime_for(current)
            if await self._expire_campaign(profile, runtime):
                raise RuntimeError("campaign_expired")
            if runtime.campaign_finishing or self._campaign_return_due(profile, runtime):
                raise RuntimeError("campaign_finishing")
            if profile.mode != "paused":
                return profile
            resumed = profile.model_copy(update={"mode": profile.resume_mode or "disabled", "resume_mode": None})
            if runtime.recovery_required:
                runtime.fault = runtime.fault or _RECOVERY_FAULT
                self._set_state(runtime, "FAULT", self._clock())
                raise RuntimeError("return_home_required")
            if runtime.lease_id:
                raise RuntimeError("pause_cleanup_failed")
            self.store.replace_profile(resumed)
            runtime.events.clear()
            runtime.active_key = ""
            runtime.candidate_key = ""
            runtime.grace_deadline_monotonic = None
            runtime.cooldown_deadline_monotonic = None
            runtime.fault = ""
            self._clear_command(runtime)
            self._set_state(runtime, "IDLE", self._clock())
            self._record(resumed, runtime, action="resumed", reason="fresh_runtime_started")
        return resumed

    async def optical_recovery_confirmed(
        self, *, camera_id: str, source_id: str, zoom_source_id: str, binding_id: str, revision: int,
        command_id: str, return_verified: bool, physical_state: str,
    ) -> bool:
        """Accept a supervised, stopped, two-lens proof from Cameras. Never move or unpause here."""
        if (return_verified is not True or physical_state != "stopped" or type(revision) is not int
                or not isinstance(command_id, str) or not command_id or not isinstance(camera_id, str)):
            return False
        async with self._lock_for(camera_id):
            profile = self.store.get_profile_by_device(camera_id)
            if not profile or not profile.optical_point or effective_mode(profile) != "live_panorama":
                return False
            if (optical_point.context(profile) != dict(camera_id=camera_id, source_id=source_id,
                    zoom_source_id=zoom_source_id, binding_id=binding_id, revision=revision)
                    or not self.store.matches_optical_recovery(profile, command_id)):
                return False
            runtime = self._runtime_for(profile)
            if runtime.lease_id or runtime.session_id or runtime.navigation_task is not None:
                return False
            if not runtime.recovery_required:
                return not self.store.is_recovery_required(camera_id)
            self.store.clear_recovery_required(camera_id)
            runtime.recovery_required = False
            runtime.fault = ""
            runtime.events.clear()
            runtime.active_key = runtime.candidate_key = ""
            self._clear_command(runtime)
            manual = profile.mode == "paused" or runtime.automation_suspended
            self._set_state(runtime, "MANUAL_OVERRIDE" if manual else "IDLE", self._clock())
            self._record(profile, runtime, action="returned_home", reason="optical_recovery_confirmed",
                         details=dict(kind="optical_point", command_id=command_id, binding_id=binding_id,
                                      revision=revision, return_verified=True, physical_state=physical_state,
                                      recovery_required=False))
            return True

    async def return_home(
        self,
        profile_id: str,
        *,
        reason: str = "manual_return_home",
        allow_expired_recovery: bool = False,
    ) -> bool:
        profile = self._require_profile(profile_id)
        runtime = self._runtime_for(profile)
        async with self._lock_for(profile.ptz_device_id):
            current = self._require_profile(profile_id)
            if current.ptz_device_id != profile.ptz_device_id:
                raise RuntimeError("profile_changed")
            profile, runtime = current, self._runtime_for(current)
            expired = await self._expire_campaign(profile, runtime)
            if profile.requires_round_trip:
                # The qualified pair owns its return. Even an expired campaign must not
                # replace an unverified origin with the generic panorama home target.
                self._record(profile, runtime, action="return_home_blocked",
                             reason="route_recovery_required" if runtime.recovery_required else "manual_view_preserved")
                return False
            if expired:
                if not allow_expired_recovery:
                    self._record(profile, runtime, action="return_home_blocked", reason="campaign_expired")
                    return False
                profile = self._require_profile(profile_id)
                if runtime.state == "RETURNING" and runtime.manual_return_deadline_monotonic is not None:
                    return True
                # An explicit recovery has its own bounded lease, never a renewed campaign.
                runtime.manual_return_deadline_monotonic = self._monotonic_clock() + profile.settle_timeout_seconds
            if runtime.recovery_required and effective_mode(profile) not in {"live_preset", "live_panorama"}:
                runtime.fault = runtime.fault or _RECOVERY_FAULT
                self._set_state(runtime, "FAULT", self._clock())
                self._record(
                    profile,
                    runtime,
                    action="return_home_blocked",
                    reason="recovery_requires_live_preset",
                )
                return False
            runtime.events.clear()
            runtime.active_key = ""
            runtime.candidate_key = ""
            runtime.grace_deadline_monotonic = None
            runtime.fault = ""
            return await self._begin_return(
                profile,
                runtime,
                self._monotonic_clock(),
                reason=reason,
                manual_recovery=expired,
            )

    def status(self, *, profile_id: str = "", ptz_device_id: str = "") -> list[DeviceStatus]:
        profiles = self.store.list_profiles()
        result: list[DeviceStatus] = []
        monotonic_now = self._monotonic_clock()
        wall_now = self._clock()
        for profile in profiles:
            if profile_id and profile.id != profile_id:
                continue
            if ptz_device_id and profile.ptz_device_id != ptz_device_id:
                continue
            runtime = self._runtime_for(profile)
            self._trim_movements(runtime, monotonic_now)
            active = runtime.events.get(runtime.active_key)
            candidate = runtime.events.get(runtime.candidate_key)
            result.append(
                DeviceStatus(
                    follow_view_updates=profile.follow_view_updates,
                    ptz_device_id=profile.ptz_device_id,
                    profile_id=profile.id,
                    state=runtime.state,
                    state_since=runtime.state_since,
                    active_event_key=runtime.active_key,
                    event_focus=(runtime.focus_history.marker(
                        active.intent, active.resolved, now=monotonic_now, wall=wall_now,
                        stale=(not active.open or bool(active.following_invalid_reason)
                               or runtime.state in {"RETURNING", "ACQUIRING", "FAULT"}),
                        reason=active.resolution_reason or runtime.fault)
                        if profile.event_focus and active else None),
                    active_preset_token=(
                        active.resolved.preset_token
                        if active and active.resolved
                        else runtime.command_preset
                    ),
                    active_view_id=(active.resolved.view_id if active and active.resolved else ""),
                    active_target=(active.resolved.panorama.model_dump(mode="json") if active and active.resolved and active.resolved.panorama else None),
                    observed_framing=framing_status(active.intent.framing_observation if active else None, profile, wall_now,
                        continuity=active.framing_continuity if active else None,
                        arrival_geometry=active.arrival_geometry if (active and active.open
                            and not active.observation_expired and runtime.state == "FOCUSED"
                            and profile.mode == "live_panorama"
                            and (active.expected_group_member_event_ids is None or (
                                active.intent.framing_observation is not None
                                and active.expected_group_member_event_ids == active.intent.framing_observation.member_event_ids))) else None),
                    following_framing=self._following_framing(runtime, wall_now),
                    estimated_group_framing=group_framing_status(active.intent.group_framing if active else None, wall_now),
                    active_priority=(active.intent.priority if active else None),
                    candidate_event_key=runtime.candidate_key,
                    candidate_preset_token=(
                        candidate.resolved.preset_token if candidate and candidate.resolved else ""
                    ),
                    candidate_view_id=(
                        candidate.resolved.view_id if candidate and candidate.resolved else ""
                    ),
                    pending_events=sum(1 for item in runtime.events.values() if item.open),
                    lease_id=runtime.lease_id,
                    fence=runtime.fence,
                    focused_since=runtime.focused_since,
                    grace_until=self._public_deadline(
                        runtime.grace_deadline_monotonic,
                        monotonic_now=monotonic_now,
                        wall_now=wall_now,
                    ),
                    cooldown_until=self._public_deadline(
                        runtime.cooldown_deadline_monotonic,
                        monotonic_now=monotonic_now,
                        wall_now=wall_now,
                    ),
                    last_heartbeat_at=runtime.last_heartbeat_at,
                    movements_last_minute=len(runtime.movement_times),
                    paused=profile.mode == "paused",
                    campaign_command_budget=self.store.campaign_command_budget(profile),
                    campaign_expired=runtime.campaign_expired or (
                        profile.campaign_ends_at is not None and self._campaign_remaining(profile, runtime) <= 0),
                    campaign_finishing=runtime.campaign_finishing or (
                        profile.mode == "paused" and self._campaign_return_due(profile, runtime)),
                    fault=runtime.fault,
                )
            )
        return result

    def is_profile_active(self, profile_id: str) -> bool:
        profile = self.store.get_profile(profile_id)
        if profile is None:
            return False
        runtime = self._devices.get(profile.ptz_device_id)
        return bool(
            runtime
            and (runtime.lease_id or runtime.state not in {"IDLE", "MANUAL_OVERRIDE", "FAULT"})
        )

    async def ensure_operator_profile(
        self, config: PtzAttentionRequestConfig, *, operator_event_type: str
    ) -> AttentionProfile:
        """Create a live profile only after the camera proves the operator is safe."""
        governed_event_type = str(operator_event_type or "").strip()
        if not (
            config.camera_id
            and config.source_id
            and config.composition_id
            and (config.native_tracking_disabled_confirmed or config.preview_follow_views)
            and governed_event_type
        ):
            raise ValueError("operator_live_requirements_not_met")
        if not all(self.has_service(name) for name in ("cameras.control.snapshot", "cameras.panorama.get_active")):
            raise ValueError("operator_live_services_unavailable")
        device_id = config.camera_id
        async with self._lock_for(device_id):
            panorama = None
            home = None
            try:
                snapshot = await self.services.call(
                    "cameras.control.snapshot", camera_id=config.camera_id, source_id=config.source_id,
                    ptz_device_id=config.camera_id, refresh_physical=False)
                active = await self.services.call("cameras.panorama.get_active", camera_id=config.camera_id,
                    source_id=config.source_id, composition_id=config.composition_id)
                if active.get("applies") is True:
                    public = active.get("job") or {}
                    attention = public.get("attention") or {}
                    solution = public.get("solution") or {}
                    if (any(public.get(key) != value for key, value in {
                            "camera_id": config.camera_id, "source_id": config.source_id,
                            "composition_id": config.composition_id}.items())
                            or not public.get("element_id") or not public.get("source_panorama")
                            or solution.get("type") != "panorama_ray_plane_v1"
                            or attention.get("qualified") is not True):
                        raise ValueError("Panorama attention is not qualified")
                    home_target = WorldAnchor.model_validate(attention.get("home_target"))
                    region = [WorldAnchor(x=x, z=z) for x, z in solution["support_polygon"]]
                    if not simple_region(region) or not target_in_region(home_target, region):
                        raise ValueError("Qualified home is outside the mapped region")
                    panorama = {"panorama_element_id": public["element_id"],
                                "home_target": home_target, "attention_region": region}
                elif active.get("applies") is not False:
                    raise ValueError("Panorama mapping is unavailable")
                if panorama is None:
                    home_raw = await self.services.call(
                        "cameras.views.resolve_target", camera_id=config.camera_id, source_id=config.source_id,
                        ptz_device_id=config.camera_id, composition_id=config.composition_id,
                        target={"home": True}, preferred_view_id=None, eligible_view_ids=None)
                    home = ResolvedTarget.model_validate(home_raw)
            except Exception as error:
                raise ValueError("operator_mapping_or_camera_not_ready") from error
            if (
                not isinstance(snapshot, dict)
                or (not config.preview_follow_views and snapshot.get("automation_ready") is not True)
                or str(snapshot.get("ptz_device_id") or "") != config.camera_id
                or (panorama is None and (home is None or not home.eligible_view_ids))
            ):
                raise ValueError("operator_mapping_or_camera_not_ready")
            existing = self.store.get_profile_by_device(device_id)
            if existing is not None and existing.requires_round_trip:
                raise ValueError("camera_operator_mapping_conflict")
            runtime = self._devices.get(device_id)
            if (existing is not None and existing.campaign_ends_at is not None
                    and await self._expire_campaign(existing, self._runtime_for(existing))):
                return self._require_profile(existing.id)
            if existing is not None and existing.operator_managed:
                if (
                    existing.source_id != config.source_id
                    or existing.composition_id != config.composition_id
                ):
                    raise ValueError("camera_operator_mapping_conflict")
                if runtime is not None and (
                    runtime.lease_id
                    or runtime.state not in {"IDLE", "MANUAL_OVERRIDE", "FAULT"}
                ):
                    if (existing.follow_view_updates != config.preview_follow_views
                            or existing.panorama_element_id != (panorama or {}).get("panorama_element_id", "")):
                        raise ValueError("camera_operator_profile_busy")
                    return existing
                if existing.mode == "paused":
                    return existing
            if runtime is not None and (
                runtime.lease_id
                or runtime.state not in {"IDLE", "MANUAL_OVERRIDE", "FAULT"}
            ):
                raise ValueError("camera_operator_profile_busy")
            existing_policies = list(existing.event_policies) if existing and existing.operator_managed else []
            event_policies = [
                policy
                for policy in existing_policies
                if policy.event_type != governed_event_type
            ]
            event_policies.append(
                EventPolicy(
                    event_type=governed_event_type,
                    enabled=True,
                    priority=config.priority,
                )
            )
            desired = AttentionProfile(
                id=existing.id if existing is not None else operator_profile_id(config.camera_id),
                name=f"PTZ operator {config.camera_id}",
                mode="shadow" if config.preview_follow_views else "live_panorama" if panorama else "live_preset",
                follow_view_updates=config.preview_follow_views,
                campaign_ends_at=existing.campaign_ends_at if existing else None,
                campaign_command_budget=existing.campaign_command_budget if existing else None,
                camera_id=config.camera_id,
                source_id=config.source_id,
                ptz_device_id=config.camera_id,
                operator_managed=True,
                same_head_observer_acknowledged=True,
                composition_id=config.composition_id,
                **(panorama if panorama is not None else {
                    "home_view_id": home.view_id, "eligible_view_ids": home.eligible_view_ids}),
                event_policies=event_policies,
                equal_priority_policy=existing.equal_priority_policy if existing else "newest_confirmed",
                candidate_confirm_seconds=1.0 if config.preview_follow_views else 0.0,
                min_focus_seconds=2.0 if config.preview_follow_views else 0.0,
                max_focus_seconds=120.0,
                close_grace_seconds=0.0,
                cooldown_seconds=10.0,
                stale_timeout_seconds=15.0,
                settle_timeout_seconds=8.0,
                lease_ttl_seconds=15.0,
                max_movements_per_minute=6,
                minimum_target_confidence=0.0,
            )
            if existing is None:
                self.store.create_profile(desired)
            elif existing.operator_managed and (
                existing.source_id != desired.source_id
                or existing.composition_id != desired.composition_id
            ):
                raise ValueError("camera_operator_mapping_conflict")
            else:
                self.store.replace_profile(desired)
            if runtime is not None:
                runtime.profile_id = desired.id
            return desired

    async def synchronize_profile(
        self,
        previous: AttentionProfile | None,
        current: AttentionProfile | None,
    ) -> None:
        """Discard non-durable runtime state after profile mutations."""
        profiles_by_device = {
            profile.ptz_device_id: profile for profile in (previous, current) if profile is not None
        }
        for device_id in sorted(profiles_by_device):
            async with self._lock_for(device_id):
                runtime = self._devices.get(device_id)
                if runtime is None:
                    continue
                if runtime.lease_id or runtime.capture_owner_id:
                    released = await self._stop_and_release(
                        runtime,
                        profile=profiles_by_device[device_id],
                        emergency=True,
                    )
                    if not released:
                        self._mark_recovery_required(
                            runtime,
                            reason="profile_change_cleanup_failed",
                        )
                        runtime.fault = "profile_change_cleanup_failed"
                        self._set_state(runtime, "FAULT", self._clock())
                        raise RuntimeError(runtime.fault)
                self._end_session(runtime, outcome="profile_changed")
                self._devices.pop(device_id, None)

    def record_operator_rejection(
        self,
        *,
        profile_id: str,
        pipeline_name: str,
        node_id: str,
        event_id: str,
        event_type: str,
        reason: str,
    ) -> None:
        profile = self.store.get_profile(profile_id)
        device_id = profile.ptz_device_id if profile is not None else ""
        state: ControllerState = "FAULT" if profile is None else self._runtime_for(profile).state
        record = self.store.record_decision(
            ptz_device_id=device_id,
            profile_id=profile_id,
            state=state,
            action="intent_rejected",
            reason=reason,
            event_key="" if profile and profile.event_focus else event_id,
            pipeline_name=pipeline_name,
            details={"node_id": node_id, "event_type": event_type},
            now=self._clock(),
        )
        self.events.publish({"type": "decision", "decision": record.public_payload()})

    def _command_budget_options(self, profile: AttentionProfile, *, returning: bool) -> dict:
        if profile.campaign_command_budget is None and self.store.campaign_command_budget(profile) is None:
            return {}
        return {"command_reservation": lambda: self.store.reserve_campaign_command(profile, returning=returning)}

    def _campaign_remaining(self, profile: AttentionProfile, runtime: _DeviceRuntime) -> float | None:
        if profile.campaign_ends_at is None:
            return None
        remaining = profile.campaign_ends_at - self._clock()
        if runtime.campaign_deadline_monotonic is None:
            runtime.campaign_deadline_monotonic = self._monotonic_clock() + max(0.0, remaining)
        return min(remaining, runtime.campaign_deadline_monotonic - self._monotonic_clock())

    async def _expire_campaign(self, profile: AttentionProfile, runtime: _DeviceRuntime) -> bool:
        remaining = self._campaign_remaining(profile, runtime)
        if remaining is None or remaining > 0:
            return False
        if runtime.campaign_expired:
            return True
        paused = profile
        if profile.mode != "paused":
            paused = profile.model_copy(update={"mode": "paused", "resume_mode": profile.mode})
            self.store.replace_profile(paused)
        runtime.campaign_expired = True
        position_unknown = self._position_may_require_recovery(runtime, profile=profile)
        if position_unknown:
            self._mark_recovery_required(runtime, reason="campaign_expired_recovery_required")
        released = await self._stop_and_release(runtime, profile=paused, emergency=True)
        if not released and not position_unknown:
            self._mark_recovery_required(runtime, reason="campaign_expired_recovery_required")
        self._end_session(runtime, outcome="campaign_expired")
        runtime.events.clear()
        runtime.active_key = runtime.candidate_key = ""
        runtime.grace_deadline_monotonic = runtime.cooldown_deadline_monotonic = None
        if released:
            self._clear_command(runtime)
        runtime.fault = "campaign_expired_recovery_required" if runtime.recovery_required else ""
        self._set_state(runtime, "FAULT" if runtime.recovery_required else "MANUAL_OVERRIDE", self._clock())
        self._record(paused, runtime, action="campaign_expired", reason="campaign_expired",
            details={"campaign_ends_at": profile.campaign_ends_at, "cleanup_confirmed": released,
                     "recovery_required": runtime.recovery_required})
        return True

    def _campaign_return_due(self, profile: AttentionProfile, runtime: _DeviceRuntime) -> bool:
        remaining = self._campaign_remaining(profile, runtime)
        reserve = routes.ROUND_TRIP_TIMEOUT if profile.requires_round_trip else profile.settle_timeout_seconds
        return remaining is not None and 0 < remaining <= reserve + self._tick_interval_seconds

    async def _finish_campaign(self, profile: AttentionProfile, runtime: _DeviceRuntime) -> bool:
        if profile.requires_round_trip and runtime.navigation_task is not None:
            # The in-flight task owns the reserved return. Never start a competing return.
            return False
        budget = self.store.campaign_command_budget(profile)
        exhausted = bool(budget and budget["consumed"] >= budget["maximum_commands"] - budget["return_commands_reserved"])
        if (profile.mode in {"paused", "disabled"} or runtime.state in {"FAULT", "MANUAL_OVERRIDE"}
                or not (exhausted or self._campaign_return_due(profile, runtime))):
            return False
        paused = profile.model_copy(update={"mode": "paused", "resume_mode": profile.mode})
        self.store.replace_profile(paused)
        runtime.campaign_finishing = True
        runtime.events.clear()
        runtime.candidate_key = ""
        self._record(paused, runtime, action="campaign_finishing",
            reason="campaign_return_budget" if exhausted else "campaign_return_window",
            details={"campaign_ends_at": profile.campaign_ends_at,
                     "remaining_seconds": self._campaign_remaining(profile, runtime)})
        if runtime.state == "RETURNING":
            return True
        if runtime.session_id or runtime.state in {"ACQUIRING", "FOLLOWING", "FOCUSED", "GRACE"}:
            await self._begin_return(paused, runtime, self._monotonic_clock(), reason="campaign_return_window")
        else:
            released = await self._stop_and_release(runtime, profile=paused, emergency=True)
            runtime.active_key = ""
            if released:
                self._clear_command(runtime)
                self._set_state(runtime, "MANUAL_OVERRIDE", self._clock())
            else:
                self._mark_recovery_required(runtime, reason="campaign_finish_cleanup_failed")
                runtime.fault = "campaign_finish_cleanup_failed"
                self._set_state(runtime, "FAULT", self._clock())
                self._record(paused, runtime, action="fault", reason=runtime.fault)
        return True

    async def _evaluate(
        self, profile: AttentionProfile, runtime: _DeviceRuntime, now: float
    ) -> None:
        for tracked in runtime.events.values():
            if (tracked.open or tracked.observation_expired) and now >= self._continuation_deadline(profile, tracked):
                tracked.closed_monotonic = self._continuation_deadline(profile, tracked)
                tracked.observation_expired = False
                tracked.invalidate_following("attention_continuation_expired")
                self._record(profile, runtime, action="event_closed", reason="attention_continuation_expired", intent=tracked.intent)
        if runtime.target_image is not None and (runtime.target_image[0] != runtime.active_key
                or not 0 <= self._clock()-runtime.target_image[1].framing["published_at"] <= 1):
            runtime.target_image = None
        if self.has_service("cameras.control.automation_suspension") and profile.mode in {"live_panorama", "live_preset"}:
            suspension = await self.services.call("cameras.control.automation_suspension", camera_id=profile.camera_id)
            if suspension.get("mode") != "active":
                if not runtime.automation_suspended:
                    runtime.automation_suspended = True
                    if profile.requires_round_trip and runtime.navigation_task is not None:
                        if runtime.navigation_task.done():
                            await self._observe_route(profile, runtime, now)
                        elif self._position_may_require_recovery(runtime, profile=profile):
                            self._mark_recovery_required(runtime, reason="route_interrupted_by_operator")
                            runtime.fault = "route_interrupted_by_operator"
                            self._set_state(runtime, "FAULT", now)
                    task, runtime.navigation_task = runtime.navigation_task, None
                    if task is not None:
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                    if runtime.lease_id:
                        # Cleanup remains fenced to our old lease; never stop the new manual owner.
                        if not await self._stop_and_release(runtime, profile=profile, emergency=True):
                            self._mark_recovery_required(runtime, reason="pause_cleanup_failed")
                            runtime.fault = "pause_cleanup_failed"
                            self._set_state(runtime, "FAULT", self._clock())
                    if profile.requires_round_trip:
                        self._end_session(runtime, outcome="manual_interruption")
                        runtime.events.clear()
                    runtime.active_key = ""
                    runtime.candidate_key = ""
                    self._clear_command(runtime)
                    if runtime.state != "FAULT":
                        self._set_state(runtime, "MANUAL_OVERRIDE", self._clock())
                return
            if profile.requires_round_trip and runtime.automation_suspended:
                runtime.automation_suspended = False
                runtime.events.clear()
                if not runtime.recovery_required and runtime.state != "FAULT":
                    self._set_state(runtime, "IDLE", now)
                self._record(profile, runtime, action="route_blocked", reason="manual_view_preserved")
                return
            if (not profile.requires_round_trip and runtime.recovery_required
                    and runtime.state == "FAULT" and runtime.fault == _RECOVERY_FAULT
                    and suspension.get("reason") == "manual_pause_ended"):
                runtime.automation_suspended = False
                await self._begin_return(profile, runtime, now, reason="manual_pause_restart_recovery")
                return
            if runtime.automation_suspended:
                runtime.automation_suspended = False
                if runtime.state == "FAULT":
                    return
                runtime.fault = ""
                self._set_state(runtime, "IDLE", self._clock())
                if runtime.recovery_required or self._best_event(runtime, profile, now) is None:
                    await self._begin_return(profile, runtime, now, reason="manual_pause_ended")
                    return
        if runtime.state == "RETURNING" and runtime.manual_return_deadline_monotonic is not None:
            if now >= runtime.manual_return_deadline_monotonic:
                await self._fault(profile, runtime, "manual_return_timeout")
                return
        elif await self._expire_campaign(profile, runtime):
            return
        if runtime.state == "FAULT":
            if runtime.retargeting and runtime.navigation_task is not None and runtime.navigation_task.done():
                await self._fault(profile, runtime, runtime.fault)
            return
        if await self._finish_campaign(profile, runtime):
            return
        if profile.mode == "paused":
            if runtime.state == "RETURNING":
                await self._renew_if_due(profile, runtime, now)
                if runtime.state == "RETURNING":
                    if profile.event_focus:
                        await self._observe_route(profile, runtime, now)
                    else:
                        await self._observe_move(profile, runtime, now)
                return
            self._set_state(runtime, "MANUAL_OVERRIDE", now)
            return
        if runtime.state == "MANUAL_OVERRIDE":
            return
        if profile.mode == "disabled":
            if runtime.lease_id:
                released = await self._stop_and_release(runtime, profile=profile, emergency=False)
                if not released:
                    self._mark_recovery_required(runtime, reason="lease_release_failed")
                    runtime.fault = "lease_release_failed"
                    self._set_state(runtime, "FAULT", now)
                    return
            runtime.events.clear()
            runtime.active_key = ""
            runtime.candidate_key = ""
            self._set_state(runtime, "IDLE", now)
            return
        if profile.panorama_element_id and runtime.active_key and not profile.requires_round_trip:
            active = runtime.events.get(runtime.active_key)
            current, _ = await self._resolve(profile, active.intent) if active else (None, "")
            if (current is None or active.resolved is None or current.panorama is None or active.resolved.panorama is None
                    or current.panorama.model_dump(exclude={"ray", "framing", "group_framing"}) != active.resolved.panorama.model_dump(exclude={"ray", "framing", "group_framing"})):
                await self._fault(profile, runtime, "panorama_reference_changed")
                return
        if profile.follow_view_updates and effective_mode(profile) == "shadow":
            try:
                snapshot = await self.services.call(
                    "cameras.control.snapshot", ptz_device_id=profile.ptz_device_id,
                    refresh_physical=False,
                )
            except Exception:
                await self._fault(profile, runtime, "control_snapshot_unavailable")
                return
            if not isinstance(snapshot, dict) or snapshot.get("ptz_device_id") != profile.ptz_device_id:
                await self._fault(profile, runtime, "control_snapshot_invalid")
                return
            if snapshot.get("active_lease") is not None or snapshot.get("state") == "manual_override":
                await self._enter_manual_override(profile, runtime, "other_controller_active", now=now)
                return
        if effective_mode(profile) in {"live_preset", "live_panorama"} and runtime.lease_id:
            await self._renew_if_due(profile, runtime, now)
            if runtime.state in {"FAULT", "MANUAL_OVERRIDE"}:
                return
        if profile.requires_round_trip and runtime.command_event_key != "__return_home__" and runtime.navigation_task is not None:
            await self._observe_route(profile, runtime, now)
            return
        if runtime.retargeting:
            best = self._best_event(runtime, profile, now)
            runtime.candidate_key = best.intent.key if best is not None else ""
            if runtime.navigation_task is not None and not runtime.navigation_task.done():
                if now >= runtime.settle_deadline:
                    # Keep cleanup owned until it finishes; timeout never permits another movement.
                    runtime.fault = "following_stop_unconfirmed"
                    self._mark_recovery_required(runtime, reason=runtime.fault)
                    self._set_state(runtime, "FAULT", now)
                    self._record(profile, runtime, action="fault", reason=runtime.fault,
                        details={"cleanup_confirmed": False})
                return
            runtime.retargeting = False
            if not await self._stop_following_move(profile, runtime, now):
                return
            self._end_session(runtime, outcome="preempted")
            runtime.active_key = ""
            self._clear_command(runtime)
            self._set_state(runtime, "CANDIDATE", now)
            # Admit queued events before selecting the next destination.
            self._navigation_finished.set()
            return
        if runtime.state in {"ACQUIRING", "FOLLOWING", "RETURNING"}:
            ordinary_return = (runtime.state == "RETURNING" and runtime.manual_return_deadline_monotonic is None
                and not runtime.recovery_required and not runtime.campaign_finishing
                and runtime.command_event_key == "__return_home__")
            if effective_mode(profile) == "live_panorama" and (runtime.state != "RETURNING" or ordinary_return):
                active = runtime.events.get(runtime.active_key)
                best = self._best_event(runtime, profile, now)
                expired = not ordinary_return and (active is None or (
                    (not active.open or now - active.last_seen_monotonic >= profile.follow_observation_timeout_seconds)
                    if profile.follow_view_updates else now >= self._fixed_interest_deadline(profile, active)))
                preemption_reason = ("event_during_return" if ordinary_return and best is not None else
                    self._preemption_reason(profile, runtime, active, best, now))
                preempt = bool(preemption_reason and now - best.opened_monotonic >= profile.candidate_confirm_seconds
                    and self._focus_rate_allowed(profile, runtime, best, now))
                if preempt:
                    if runtime.navigation_task is None:
                        await self._fault(profile, runtime, "panorama_navigation_missing")
                        return
                    runtime.retargeting = True
                    runtime.candidate_key = best.intent.key
                    cancelled_command = runtime.command_id
                    runtime.command_id = ""
                    runtime.navigation_task.cancel()
                    self._record(profile, runtime, action="move_cancel_requested", reason=preemption_reason,
                        intent=best.intent, details={"cancelled_command_id": cancelled_command})
                    return
                if expired:
                    if not await self._stop_following_move(profile, runtime, now):
                        return
                    if profile.follow_view_updates:
                        await self._expire_following_observation(profile, runtime, now)
                    else:
                        await self._begin_return(profile, runtime, now, reason="attention_interest_expired")
                    return
            if effective_mode(profile) in {"live_preset", "live_panorama"}:
                await self._observe_move(profile, runtime, now)
            return
        if (
            runtime.focused_started_monotonic is not None
            and runtime.active_key
            and now >= runtime.focused_started_monotonic + profile.max_focus_seconds
        ):
            active_at_limit = runtime.events.get(runtime.active_key)
            if active_at_limit is not None:
                self._record(
                    profile,
                    runtime,
                    action="focus_hard_timeout",
                    reason="max_focus_seconds_elapsed",
                    intent=active_at_limit.intent,
                    preset_token=(
                        active_at_limit.resolved.preset_token
                        if active_at_limit.resolved is not None
                        else ""
                    ),
                )
            await self._begin_return(profile, runtime, now, reason="max_focus_seconds_elapsed")
            return

        if (profile.mode == "live_panorama" and profile.follow_view_updates
                and runtime.state in {"IDLE", "CANDIDATE"}
                and self.has_service("cameras.panorama.attention_response_status")):
            try:
                response = await self.services.call("cameras.panorama.attention_response_status",
                    camera_id=profile.camera_id, source_id=profile.source_id,
                    composition_id=profile.composition_id, element_id=profile.panorama_element_id,
                    home_target=profile.home_target.model_dump())
                if response.get("preparation_required") is True:
                    self._trim_movements(runtime, now)
                    if len(runtime.movement_times) < profile.max_movements_per_minute:
                        runtime.movement_times.append(now)
                        await self._begin_return(profile, runtime, now,
                            reason="tracking_response_preparation", prepare_response=True)
                    return
            except Exception:
                await self._fault(profile, runtime, "response_preparation_unavailable")
                return

        if profile.event_focus and runtime.active_key:
            active = runtime.events.get(runtime.active_key)
            if active and event_focus.expiry(active.intent) <= self._clock():
                await self._begin_return(profile, runtime, now, reason="event_focus_expired")
                return

        for tracked in runtime.events.values():
            timeout = self._observation_timeout(profile)
            if profile.event_focus:
                if tracked.intent.key == runtime.active_key and now < runtime.focus_history.reacquire_until:
                    continue
                # Expire the interest on its heartbeat. _best_event separately
                # excludes stale frames, even when the interest is still open.
                timeout = profile.stale_timeout_seconds
            if tracked.open and now - tracked.last_seen_monotonic >= timeout:
                tracked.closed_monotonic = now
                tracked.intent = tracked.intent.model_copy(update={"close_cause": "unknown",
                    "unobserved_seconds": max(0., now - tracked.last_seen_monotonic)})
                tracked.observation_expired = True
                tracked.framing_continuity.interrupt("observation_expired")
                self._record(
                    profile,
                    runtime,
                    action="event_stale",
                    reason="heartbeat_timeout",
                    intent=tracked.intent,
                    preset_token=tracked.resolved.preset_token if tracked.resolved else "",
                )

        active = runtime.events.get(runtime.active_key)
        if active is not None and not active.open:
            replacement = self._best_event(
                runtime, profile, now, target_key=active.resolved.target_key if active.resolved else ""
            )
            if profile.event_focus:
                # A plan id is scoped to one frame. Reuse an arrived view only
                # when a fresh observation actually fits there.
                candidate = self._best_event(runtime, profile, now)
                replacement = None
                if (candidate and candidate.resolved.reason == optical_point.HELD
                        and runtime.optical_visit and runtime.optical_visit.return_pending
                        and now - candidate.opened_monotonic >= profile.candidate_confirm_seconds
                        and await self._adopt_focus(profile, runtime, candidate, now)):
                    return
            if replacement is not None and (profile.equal_priority_policy != "newest_confirmed"
                    or now - replacement.opened_monotonic >= profile.candidate_confirm_seconds):
                old_key = runtime.active_key
                runtime.active_key = replacement.intent.key
                runtime.grace_deadline_monotonic = None
                self._set_state(runtime, "FOCUSED", now)
                self._record(
                    profile,
                    runtime,
                    action="focus_coalesced",
                    reason="same_preset_event_remains",
                    intent=replacement.intent,
                    preset_token=replacement.resolved.preset_token if replacement.resolved else "",
                    details={"replaced_event_key": old_key},
                )
                active = replacement
            else:
                if runtime.state != "GRACE":
                    min_until = (
                        runtime.focused_started_monotonic or now
                    ) + profile.min_focus_seconds
                    runtime.grace_deadline_monotonic = max(
                        min_until,
                        self._fixed_interest_deadline(profile, active),
                    )
                    runtime.grace_deadline_monotonic = min(runtime.grace_deadline_monotonic,
                        self._continuation_deadline(profile, active))
                    self._set_state(runtime, "GRACE", now)
                    self._record(
                        profile,
                        runtime,
                        action="grace_started",
                        reason="active_event_ended",
                        intent=active.intent,
                        preset_token=active.resolved.preset_token if active.resolved else "",
                        details={"close_cause": active.intent.close_cause,
                            "unobserved_seconds": active.intent.unobserved_seconds,
                            "remaining_seconds": max(0., runtime.grace_deadline_monotonic - now)},
                    )

        best = self._best_event(runtime, profile, now)
        active = runtime.events.get(runtime.active_key)
        if active is not None and active.open and best is not None:
            if best.intent.key == active.intent.key:
                if (profile.event_focus and runtime.optical_visit and not runtime.optical_visit.outbound
                        and active.resolved.optical_point.decision == "move"):
                    await self._begin_focus(profile, runtime, active, now, reason="guard_coverage_lost")
                    return
                if (
                    active.following_view is not None and active.following_confirmed
                    and (not runtime.movement_times or now - runtime.movement_times[-1] >= (
                        profile.follow_interval_seconds if effective_mode(profile) == "live_panorama"
                        else profile.min_focus_seconds))
                ):
                    replacement = replace(active, resolved=active.following_view,
                        following_view=None, following_since=None, following_confirmed=False)
                    started = runtime.focused_started_monotonic
                    focused_since = runtime.focused_since
                    await self._begin_focus(profile, runtime, replacement, now, reason="follow_view_confirmed")
                    if runtime.command_target_key == replacement.resolved.target_key:
                        runtime.events[active.intent.key] = replacement
                        runtime.focused_started_monotonic = started
                        runtime.focused_since = focused_since
                runtime.candidate_key = ""
                return
            preemption_reason = self._preemption_reason(profile, runtime, active, best, now)
            if (
                best.resolved
                and active.resolved
                and not profile.event_focus
                and best.resolved.target_key == active.resolved.target_key
            ):
                if preemption_reason:
                    runtime.active_key = best.intent.key
                    self._record(
                        profile,
                        runtime,
                        action="focus_coalesced",
                        reason=preemption_reason + "_same_preset",
                        intent=best.intent,
                        preset_token=best.resolved.preset_token,
                    )
                return
            if not preemption_reason:
                return
            if now - best.opened_monotonic < profile.candidate_confirm_seconds:
                runtime.candidate_key = best.intent.key
                return
            await self._begin_focus(
                profile, runtime, best, now, reason=preemption_reason + "_preemption"
            )
            return

        if runtime.state == "GRACE":
            preemption_reason = self._preemption_reason(profile, runtime, active, best, now)
            if preemption_reason:
                if now - best.opened_monotonic >= profile.candidate_confirm_seconds:
                    await self._begin_focus(
                        profile, runtime, best, now, reason=preemption_reason + "_preemption"
                    )
                return
            if (
                runtime.grace_deadline_monotonic is not None
                and now >= runtime.grace_deadline_monotonic
            ):
                if (
                    best is not None
                    and now - best.opened_monotonic >= profile.candidate_confirm_seconds
                ):
                    await self._begin_focus(
                        profile, runtime, best, now, reason="next_event_after_grace"
                    )
                else:
                    await self._begin_return(profile, runtime, now, reason="grace_elapsed")
            return

        if active is None or not active.open:
            if best is None:
                runtime.waiting_for_control = False
                if runtime.state == "CANDIDATE" and runtime.lease_id:
                    await self._begin_return(profile, runtime, now, reason="retarget_interest_ended")
                    return
                if runtime.state == "CANDIDATE":
                    self._set_state(runtime, "IDLE", now)
                runtime.candidate_key = ""
                return
            if (
                runtime.cooldown_deadline_monotonic is not None
                and now < runtime.cooldown_deadline_monotonic
            ):
                runtime.candidate_key = best.intent.key
                self._set_state(runtime, "IDLE", now)
                return
            runtime.cooldown_deadline_monotonic = None
            runtime.candidate_key = best.intent.key
            if runtime.state != "CANDIDATE":
                self._set_state(runtime, "CANDIDATE", now)
            if now - best.opened_monotonic >= profile.candidate_confirm_seconds:
                await self._begin_focus(profile, runtime, best, now, reason="candidate_confirmed")

    async def _follow_update(
        self, profile: AttentionProfile, runtime: _DeviceRuntime, tracked: _TrackedEvent,
        intent: AttentionIntent, observed_monotonic: float,
    ) -> None:
        resolved, resolution_reason = await self._resolve(profile, intent)
        now = self._monotonic_clock()
        if (
            resolved is None or (resolved.panorama is None and resolved.view_id not in profile.eligible_view_ids)
            or resolved.confidence < profile.minimum_target_confidence
            or now - observed_monotonic >= profile.stale_timeout_seconds
        ):
            tracked.invalidate_following(resolution_reason or "following_target_unqualified")
            self._record(profile, runtime,
                         action="intent_rejected" if effective_mode(profile) == "live_panorama" else "shadow_blocked",
                         reason=resolution_reason or "following_target_unqualified", intent=intent)
            return
        tracked.following_invalid_reason = ""
        tracked.last_seen_monotonic = (observed_monotonic if intent.group_framing
            else max(tracked.last_seen_monotonic, observed_monotonic))
        tracked.intent = intent
        tracked.framing_continuity.observe(intent.framing_observation, profile, self._clock())

        def same_reference(previous: ResolvedTarget | None) -> bool:
            return bool(
                previous and previous.panorama and resolved.panorama
                and previous.panorama.model_dump(exclude={"ray", "framing", "group_framing"}) == resolved.panorama.model_dump(exclude={"ray", "framing", "group_framing"})
            )

        if runtime.active_key != intent.key:
            if not same_reference(tracked.resolved) and (
                tracked.resolved is None or tracked.resolved.target_key != resolved.target_key
            ):
                tracked.opened_monotonic = now
            tracked.resolved = resolved
            await self._evaluate(profile, runtime, now)
            return
        if tracked.resolved and resolved.target_key == tracked.resolved.target_key:
            tracked.resolved = resolved
            tracked.following_view = None
            tracked.following_since = None
            tracked.following_confirmed = False
        elif same_reference(tracked.following_view):
            # A moving world target changes its ray every frame, not its calibrated reference.
            tracked.following_view = resolved
            tracked.following_confirmed = now - tracked.following_since >= profile.candidate_confirm_seconds
        elif not tracked.following_view or tracked.following_view.target_key != resolved.target_key:
            tracked.following_view = resolved
            tracked.following_since = now
            tracked.following_confirmed = False
            self._record(profile, runtime, action="following_candidate", reason="following_view_observed", intent=intent,
                         details={"target": resolved.panorama.model_dump(mode="json")} if resolved.panorama else {"view_id": resolved.view_id})
        else:
            tracked.following_confirmed = now - tracked.following_since >= profile.candidate_confirm_seconds
        await self._evaluate(profile, runtime, now)

    async def _stop_following_move(self, profile: AttentionProfile, runtime: _DeviceRuntime, now: float) -> bool:
        task, runtime.navigation_task = runtime.navigation_task, None
        runtime.navigation_progress = None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        try:
            for attempt in range(6):
                snapshot = await self.services.call("cameras.control.snapshot", camera_id=profile.camera_id,
                    source_id=profile.source_id, refresh_physical=True)
                if self._snapshot_confirms_other_owner(runtime, snapshot):
                    await self._enter_manual_override(profile, runtime, "lease_lost", now=now)
                    return False
                if not self._snapshot_owns_lease(runtime, snapshot) or snapshot.get("automation_ready") is not True:
                    raise ValueError("following ownership not verified")
                if snapshot.get("geometry_safe") is True and snapshot.get("motion_state") == "stable":
                    return True
                if attempt < 5:
                    await asyncio.sleep(.25)
            raise ValueError("following stop not verified")
        except Exception:
            await self._fault(profile, runtime, "following_stop_unconfirmed")
            return False
        return True

    async def _expire_following_observation(self, profile: AttentionProfile, runtime: _DeviceRuntime, now: float) -> None:
        now = self._monotonic_clock()
        active = runtime.events.get(runtime.active_key)
        if (active is not None and active.open and active.resolved is not None
                and not active.following_invalid_reason
                and runtime.command_started_monotonic is not None
                and active.last_seen_monotonic > runtime.command_started_monotonic
                and 0 <= now - active.last_seen_monotonic < self._observation_timeout(profile)
                and now < self._continuation_deadline(profile, active)):
            # Navigator cleanup can finish after a newer qualified observation.
            active.resolved = active.following_view or active.resolved
            active.following_view = None
            active.following_since = None
            active.following_confirmed = False
            active.arrival_geometry = None
            active.opened_monotonic = now
            runtime.active_key = ""
            runtime.candidate_key = active.intent.key
            self._clear_command(runtime)
            self._set_state(runtime, "CANDIDATE", now)
            self._record(profile, runtime, action="candidate_opened", reason="following_view_observed",
                         intent=active.intent)
            return
        if active is not None and active.open:
            active.closed_monotonic = now
            active.observation_expired = True
            active.framing_continuity.interrupt("observation_expired")
            self._record(profile, runtime, action="event_stale", reason="following_observation_expired",
                         intent=active.intent)
        # Enter grace from a verified stopped position without claiming arrival.
        self._set_state(runtime, "FOCUSED", now)
        await self._evaluate(profile, runtime, now)

    def _focus_rate_allowed(self, profile: AttentionProfile, runtime: _DeviceRuntime,
                            tracked: _TrackedEvent, now: float) -> bool:
        self._trim_movements(runtime, now)
        if len(runtime.movement_times) < profile.max_movements_per_minute:
            runtime.last_rate_limit_key = ""
            return True
        if runtime.last_rate_limit_key != tracked.intent.key:
            runtime.last_rate_limit_key = tracked.intent.key
            self._record(profile, runtime, action="movement_blocked", reason="movement_rate_limit",
                intent=tracked.intent, preset_token=tracked.resolved.preset_token if tracked.resolved else "")
        return False

    async def _begin_focus(
        self,
        profile: AttentionProfile,
        runtime: _DeviceRuntime,
        tracked: _TrackedEvent,
        now: float,
        *,
        reason: str,
    ) -> None:
        if await self._expire_campaign(profile, runtime):
            return
        if await self._finish_campaign(profile, runtime):
            return
        if tracked.resolved is None:
            return
        point = tracked.resolved.optical_point
        if profile.event_focus:
            if issue := await bindings.event_focus_binding_issue(self.config_store, profile, tracked.intent):
                self._record(profile, runtime, action="route_blocked", reason=issue, intent=tracked.intent)
                tracked.closed_monotonic = now
                return
            if runtime.optical_visit and runtime.optical_visit.return_pending:
                if tracked.resolved.reason == optical_point.HELD:
                    await self._adopt_focus(profile, runtime, tracked, now)
                elif tracked.resolved.reason == optical_point.OUTSIDE:
                    # A route approved from the guard says nothing about A -> B.
                    runtime.candidate_key = tracked.intent.key
                    await self._begin_return(profile, runtime, now, reason="event_focus_rebase")
                return
            if point.decision == "observe" and profile.mode != "shadow":
                return
            if point.decision == "move" and runtime.focus_history.remaining(tracked.intent, now) > 0:
                runtime.candidate_key = tracked.intent.key
                return
        if (not point or point.decision == "move") and not self._focus_rate_allowed(profile, runtime, tracked, now):
            return
        if profile.requires_round_trip:
            bound = tracked.resolved.route
            veto = None
            if profile.event_focus and (self._clock() >= point.expires_at
                                        or now - tracked.last_seen_monotonic >= routes.MAX_FRAME_AGE):
                # The next update can furnish a new plan for this interest.
                return
            if point and self._clock() >= point.expires_at:
                veto = "optical_plan_expired"
            elif not bound and not point:
                veto = "attention_route_missing"
            elif not profile.event_focus and self.store.route_attempted(tracked.intent, mode=effective_mode(profile)):
                veto = "route_already_attempted"
            # Live clicks use the measured duration for diagnostics only. A
            # different destination's travel time cannot price the current trip.
            elif (not (point and optical_point.direct_options(profile))
                  and now - self._photo_start(profile, tracked) + tracked.resolved.outbound_seconds > routes.PHOTO_WINDOW):
                veto = "route_photo_window_elapsed"
            if veto:
                tracked.closed_monotonic = now
                self._record(profile, runtime, action="route_blocked", reason=veto, intent=tracked.intent)
                return
            if profile.mode == "live_panorama":
                from .route_capture import original_confirmed
                if not await original_confirmed(self.services, tracked.intent):
                    if tracked.resolution_reason != "original_capture_pending":
                        tracked.resolution_reason = "original_capture_pending"
                        self._record(profile, runtime, action="route_blocked", reason=tracked.resolution_reason,
                                     intent=tracked.intent)
                    return
                if point:
                    if optical_point.target(profile, tracked.intent, self._clock()) is None:
                        return
                elif routes.route_target(profile, tracked.intent, bound, self._clock()) is None:
                    return
        runtime.fault = ""
        previous = runtime.events.get(runtime.active_key)
        if (
            previous is not None
            and previous.resolved
            and runtime.state in {"FOCUSED", "GRACE"}
            and not profile.event_focus
            and previous.resolved.target_key == tracked.resolved.target_key
        ):
            tracked.arrival_geometry = deepcopy(previous.arrival_geometry) if runtime.state == "FOCUSED" else None
            runtime.active_key = tracked.intent.key
            runtime.candidate_key = ""
            self._set_state(runtime, "FOCUSED", now)
            self._record(
                profile,
                runtime,
                action="focus_coalesced",
                reason="same_preset",
                intent=tracked.intent,
                preset_token=tracked.resolved.preset_token,
            )
            return

        self._end_session(runtime, outcome="preempted" if previous is not None else "replaced")
        runtime.active_key = tracked.intent.key
        runtime.candidate_key = ""
        runtime.grace_deadline_monotonic = None
        if reason != "follow_view_confirmed":
            runtime.focused_since = None
            runtime.focused_started_monotonic = None
        runtime.command_preset = tracked.resolved.preset_token
        runtime.command_target_key = tracked.resolved.target_key
        tracked.arrival_geometry = None

        if effective_mode(profile) == "shadow":
            if not point:
                runtime.movement_times.append(now)
            runtime.focused_since = self._clock()
            runtime.focused_started_monotonic = now
            self._set_state(runtime, "FOCUSED", now)
            self._start_session(profile, runtime, tracked.resolved, tracked=tracked)
            self._record(
                profile,
                runtime,
                action="shadow_focus",
                reason=tracked.resolved.reason if point else reason,
                intent=tracked.intent,
                preset_token=tracked.resolved.preset_token,
            )
            if profile.requires_round_trip and not profile.event_focus:
                tracked.closed_monotonic = now
                self._end_session(runtime, outcome="shadow_route")
                runtime.active_key = ""
                runtime.focused_since = runtime.focused_started_monotonic = None
                self._set_state(runtime, "IDLE", now)
            return

        missing = [
            service_id for service_id, available in self.service_status(profile).items() if not available
        ]
        if missing:
            await self._fault(
                profile,
                runtime,
                f"live_services_missing: {', '.join(missing)}",
                intent=tracked.intent,
            )
            return
        failure_stage = "acquire_control"
        try:
            await self._ensure_lease(profile, runtime, now)
            runtime.waiting_for_control = False
            failure_stage = "submit_focus"
            if await self._finish_campaign(profile, runtime):
                return
            if not point:
                runtime.movement_times.append(now)
            runtime.command_id = f"ptz_attention_{uuid.uuid4().hex}"
            runtime.command_event_key = tracked.intent.key
            runtime.command_started_monotonic = None
            runtime.navigation_progress = None
            self._start_session(profile, runtime, tracked.resolved, tracked=tracked)
            runtime.command_started_monotonic = self._monotonic_clock()
            if profile.requires_round_trip:
                self._start_route(profile, runtime, tracked, reason)
                return
            if tracked.resolved.panorama is not None:
                options = self._command_budget_options(profile, returning=False)
                if profile.follow_view_updates or tracked.resolved.panorama.framing is not None:
                    options["observation_timeout_seconds"] = profile.follow_observation_timeout_seconds
                if not profile.follow_view_updates:
                    submitted_command = runtime.command_id
                    fixed_destination = tracked.resolved.panorama.model_dump(mode="json")
                    def fixed_target():
                        current = runtime.events.get(tracked.intent.key)
                        if (current is None or runtime.command_id != submitted_command
                                or runtime.active_key != tracked.intent.key
                                or self._monotonic_clock() >= self._fixed_interest_deadline(profile, current)):
                            raise RuntimeError("attention_interest_expired")
                        return fixed_destination
                    options["target_provider"] = fixed_target
                if profile.follow_view_updates:
                    options["follow_target_updates"] = True
                    def latest_target():
                        current = runtime.events.get(tracked.intent.key)
                        if (current is None or not current.open or runtime.command_id != submitted_command
                                or self._monotonic_clock() >= self._continuation_deadline(profile, current)
                                or self._monotonic_clock() - current.last_seen_monotonic
                                > profile.follow_observation_timeout_seconds):
                            raise RuntimeError("following_observation_expired")
                        if current.following_invalid_reason:
                            raise RuntimeError("following_target_unqualified")
                        destination = current.following_view or current.resolved
                        if destination is None or destination.panorama is None:
                            raise RuntimeError("following_target_unqualified")
                        return destination.panorama.model_dump(mode="json")
                    options["target_provider"] = latest_target
                    def latest_image():
                        target = latest_target()
                        retained = runtime.target_image
                        if (retained is None or retained[0] != tracked.intent.key
                                or runtime.active_key != tracked.intent.key
                                or retained[1].framing != target.get("framing")
                                or not 0 <= self._clock()-retained[1].framing["published_at"] <= 1):
                            runtime.target_image = None
                            return None
                        return retained[1]
                    options["target_image_provider"] = latest_image
                    submitted_command = runtime.command_id
                    def progress_observer(value):
                        if runtime.command_id == submitted_command and runtime.command_event_key == tracked.intent.key:
                            if not isinstance(value, dict) or self._following_framing(runtime, self._clock(), value) is None:
                                return
                            previous = (runtime.navigation_progress or {}).get("evidence", {}).get("capture_evidence")
                            capture = value["evidence"]["capture_evidence"]
                            if previous and (any(capture.get(key) != previous.get(key) for key in ("capture_instance", "generation"))
                                    or capture.get("sequence", 0) <= previous.get("sequence", 0)):
                                return
                            runtime.navigation_progress = deepcopy(value)
                            self._navigation_finished.set()
                    options["progress_observer"] = progress_observer
                runtime.navigation_task = asyncio.create_task(self.services.call(
                    "cameras.panorama.navigate_attention", destination=tracked.resolved.panorama.model_dump(mode="json"),
                    lease_id=runtime.lease_id, fence=runtime.fence, command_id=runtime.command_id, **options))
                runtime.navigation_task.add_done_callback(lambda _: self._navigation_finished.set())
                runtime.settle_deadline = now + profile.settle_timeout_seconds
                self._set_state(runtime, "ACQUIRING", now)
                self._record(profile, runtime, action="move_submitted", reason=reason, intent=tracked.intent,
                    details={"target": tracked.resolved.panorama.model_dump(mode="json")})
                return
            response = await self.services.call(
                "cameras.control.submit",
                lease_id=runtime.lease_id,
                fence=runtime.fence,
                command_id=runtime.command_id,
                command={"kind": "goto_preset", "preset_token": tracked.resolved.preset_token},
            )
            self._validate_submit_receipt(profile, runtime, response)
            runtime.motion_epoch = (
                response.get("motion_epoch") if isinstance(response, dict) else None
            )
            runtime.settle_deadline = now + profile.settle_timeout_seconds
            self._set_state(runtime, "ACQUIRING", now)
            self._record(
                profile,
                runtime,
                action="move_submitted",
                reason=reason,
                intent=tracked.intent,
                preset_token=tracked.resolved.preset_token,
                details={"command_id": runtime.command_id},
            )
        except _ControlOccupiedError:
            runtime.active_key = ""
            runtime.candidate_key = tracked.intent.key
            runtime.cooldown_deadline_monotonic = now + 1
            self._set_state(runtime, "CANDIDATE", now)
            if not runtime.waiting_for_control:
                self._record(profile, runtime, action="focus_deferred", reason="control_occupied", intent=tracked.intent)
            runtime.waiting_for_control = True
        except _CampaignExpiredError:
            await self._expire_campaign(profile, runtime)
        except _CommandOwnershipStaleError:
            await self._reconcile_stale_command_ownership(
                profile,
                runtime,
                now=now,
            )
        except _LeaseOwnershipLostError:
            await self._enter_manual_override(
                profile,
                runtime,
                "lease_lost_before_move",
                now=now,
            )
        except Exception as error:
            if await self._expire_campaign(profile, runtime):
                return
            _LOGGER.debug(
                "PTZ Attention focus move failed for profile=%s",
                profile.id,
                exc_info=True,
            )
            await self._fault(profile, runtime, "focus_move_failed", intent=tracked.intent,
                details=_failure_details(error, failure_stage))

    @staticmethod
    def _photo_start(profile: AttentionProfile, tracked: _TrackedEvent) -> float:
        # An interest can wait minutes in the queue. A new order still needs
        # a fresh, bounded frame-to-photo window of its own.
        return tracked.last_seen_monotonic if profile.event_focus else tracked.interest_started_monotonic

    def _start_route(self, profile: AttentionProfile, runtime: _DeviceRuntime,
                     tracked: _TrackedEvent, reason: str) -> None:
        resolved = tracked.resolved
        initial, command = tracked.intent, runtime.command_id
        point = resolved.optical_point
        visit = runtime.optical_visit = optical_point.Visit(resolved) if point else None
        photo_deadline_monotonic = self._photo_start(profile, tracked) + routes.PHOTO_WINDOW
        session = runtime.session_id
        if visit:
            destination = dict(**point.model_dump(mode="json", exclude_none=True), status="ready",
                               attention_qualified=True, outbound_seconds=resolved.outbound_seconds)
        else:
            destination = routes.route_destination(resolved)

        accepted_target = None

        def decline(reason):
            if visit:
                visit.departure_blocker = reason
            return None

        def latest_target(*, preflight=False):
            # Pin a direct click on the first read by Cameras, never on
            # preflight. Updates still have to qualify for this same event.
            nonlocal accepted_target
            now = self._monotonic_clock()
            current = self._best_event(runtime, profile, now, accepted_event=tracked if accepted_target else None)
            if runtime.command_id != command or runtime.active_key != initial.key:
                return decline("command_superseded")
            if not tracked.open and current is not tracked:
                return decline("event_closed")
            if tracked.following_invalid_reason:
                return decline(tracked.following_invalid_reason)
            if current is None:
                return decline("observation_expired")
            if (current.intent.key != initial.key or current.intent.original_capture != initial.original_capture
                    or current.resolved.route != resolved.route):
                return decline("target_changed")
            if point:
                # Cameras prices only the work remaining after its optical preparation.
                if now >= photo_deadline_monotonic or self._clock() >= point.expires_at:
                    return decline("optical_plan_expired")
                if (not current.resolved.optical_point or not optical_point.same_subject(initial, current.intent)
                        or current.resolved.optical_point.decision != point.decision):
                    return decline("optical_target_changed")
                if accepted_target:
                    frame = current.intent.framing_observation
                    if (current is not tracked or not frame
                            or frame.capture_instance != accepted_target["capture_instance"]
                            or frame.generation != accepted_target["generation"]
                            or frame.sequence < accepted_target["sequence"]):
                        return decline("tracking_capture_epoch_changed")
                    return accepted_target
                target = optical_point.target(profile, current.intent, self._clock())
                if not target:
                    return decline("optical_observation_unavailable")
                if (not preflight and point.decision == "move" and profile.event_focus
                        and target["area_id"] in profile.event_focus.direct_area_ids):
                    accepted_target = target
                return target
            if (now - tracked.interest_started_monotonic + resolved.outbound_seconds > routes.PHOTO_WINDOW
                    or current.resolved.panorama.revision != resolved.panorama.revision):
                return None
            return routes.route_target(profile, current.intent, resolved.route, self._clock())

        confirmed_while_open = False

        async def original_valid():
            nonlocal confirmed_while_open
            from .route_capture import original_confirmed
            if profile.event_focus and await bindings.event_focus_binding_issue(self.config_store, profile, initial):
                return False
            if not tracked.open:
                # Only recheck a receipt for the same pending direct click. Arbitration
                # owns the observation gap deadline. Never start or extend a visit here.
                if (not confirmed_while_open or accepted_target is None or not visit or visit.outbound
                        or runtime.optical_visit is not visit or runtime.session_id != session
                        or runtime.automation_suspended or latest_target() is not accepted_target):
                    return False
                return await original_confirmed(self.services, initial, closed_member=True)
            confirmed_while_open = await original_confirmed(self.services, initial)
            return confirmed_while_open

        if visit:
            def reserve(returning):
                if (runtime.command_id != command or runtime.session_id != session
                        or runtime.optical_visit is not visit or runtime.automation_suspended):
                    return None
                if not returning and not visit.outbound and latest_target() is None:
                    return None
                receipt = visit.reserve(self.store, session, profile, returning=returning)
                # The focus rate counts trips. The campaign budget counts individual pulses.
                if receipt and not returning and visit.outbound == 1:
                    sent = self._monotonic_clock()
                    runtime.movement_times.append(sent)
                    if profile.event_focus:
                        runtime.focus_history.sent(profile, initial, sent)
                return receipt

            options = {"original": initial.original_capture.model_dump(mode="json"),
                       "photo_deadline_monotonic": photo_deadline_monotonic,
                       "command_reservation": lambda: reserve(False),
                       "return_command_reservation": lambda: reserve(True)}
            if profile.event_focus:
                options.update(event_focus_id=session, event_focus_binding=bindings.event_focus_binding(initial))
        else:
            options = self._command_budget_options(profile, returning=False)
            reserve_return = self._command_budget_options(profile, returning=True)
            if reserve_return:
                options["return_command_reservation"] = reserve_return["command_reservation"]

        async def execute():
            if latest_target(preflight=True) is None:
                if visit:
                    return visit.refused(command)
                return {"status": "failed", "command_id": command, "commands": 0,
                        "physical_state": "stopped", "reason": "route_evidence_expired"}
            return await self.services.call(optical_point.RUN if visit else "cameras.panorama.run_attention_route",
                destination=destination, lease_id=runtime.lease_id, fence=runtime.fence,
                command_id=command, target_provider=latest_target, original_valid=original_valid, **options)

        runtime.navigation_task = asyncio.create_task(execute())
        runtime.navigation_task.add_done_callback(lambda _: self._navigation_finished.set())
        now = self._monotonic_clock()
        runtime.settle_deadline = now + routes.ROUND_TRIP_TIMEOUT
        self._set_state(runtime, "ACQUIRING", now)
        self._record(profile, runtime, action="route_preparing", reason=reason, intent=initial,
            details={"command_id": command, "session_id": runtime.session_id,
                     **(optical_point.details(resolved) if point else resolved.route.model_dump()),
                     "frame_age_ms": (self._clock() - initial.framing_observation.published_at) * 1000})

    @staticmethod
    def _verified_receipt(runtime: _DeviceRuntime, result: object) -> bool:
        if runtime.optical_visit:
            return runtime.optical_visit.verified_receipt(result, runtime.command_id)
        return routes.verified_receipt(result, runtime.command_id)

    async def _observe_route(self, profile: AttentionProfile, runtime: _DeviceRuntime, now: float) -> None:
        task = runtime.navigation_task
        if not task.done():
            if now >= runtime.settle_deadline:
                await self._fault(profile, runtime, "route_timeout")
            return
        if task.cancelled() or task.exception() is not None:
            await self._fault(profile, runtime, "route_interrupted")
            return
        result = task.result()
        visit = runtime.optical_visit
        details = {"command_id": runtime.command_id, "session_id": runtime.session_id}
        if visit:
            details.update(visit.evidence(result, runtime.command_id))
        if profile.event_focus and visit:
            if runtime.state == "RETURNING":
                await self._finish_focus_return(profile, runtime, now, result)
                return
            if visit.verified_arrival(result, runtime.command_id, runtime.session_id):
                visit.return_pending = True
                details.update(return_pending=True, photo_reason=routes.reason_code(result.get("photo_reason"), ""))
                self._hold_event(profile, runtime, now, details)
                return
            if (not visit.outbound and visit.verified_receipt(result, runtime.command_id)
                    and result["status"] == "completed"):
                if not await self._stop_and_release(runtime, profile=profile, emergency=False):
                    await self._fault(profile, runtime, "route_release_failed", details=details)
                    return
                self._hold_event(profile, runtime, now, details)
                return
        if not self._verified_receipt(runtime, result):
            await self._fault(profile, runtime, "route_unconfirmed", details=details)
            return
        completed = result["status"] == "completed"
        event = runtime.events.get(runtime.command_event_key)
        if not visit:
            details.update(commands=result["commands"], arrival_verified=result.get("arrival_verified") is True,
                           return_verified=result.get("return_verified") is True)
            if event and event.resolved and event.resolved.route:
                details.update(event.resolved.route.model_dump())
        if not await self._stop_and_release(runtime, profile=profile, emergency=False):
            await self._fault(profile, runtime, "route_release_failed", details=details)
            return
        action = "route_completed" if completed else "route_blocked"
        reason = "route_return_verified" if completed else routes.reason_code(result.get("reason"), "route_unavailable")
        if completed and visit and not visit.outbound:
            reason = "guard_photo_verified"
        self.store.update_session(runtime.session_id, details=details)
        self._record(profile, runtime, action=action, reason=reason, details=details,
                     intent=event.intent if event else None)
        self._end_session(runtime, outcome=action)
        if event:
            # A stale frame can veto a departure without ending the live occurrence.
            # Reuse observation recovery: only a new, qualified frame can open a new plan.
            if (profile.event_focus and event.open and visit and not visit.reservations
                    and visit.resolved.optical_point.decision == "move"
                    and reason == "optical_observation_unavailable"
                    and visit.departure_blocker in {"capture_expired", "observation_expired"}
                    and event.intent.target.optical_observation.area_id in profile.event_focus.direct_area_ids):
                event.observation_expired = True
            event.closed_monotonic = now
        self._clear_command(runtime)
        runtime.active_key = runtime.candidate_key = ""
        if completed:
            if not visit:
                runtime.movement_times.append(now)
            self._set_cooldown(runtime, now=now, seconds=profile.cooldown_seconds)
        self._set_state(runtime, "IDLE", now)

    async def _adopt_focus(self, profile: AttentionProfile, runtime: _DeviceRuntime,
                           tracked: _TrackedEvent, now: float) -> bool:
        from .route_capture import original_confirmed
        intent = tracked.intent
        if not await original_confirmed(self.services, intent):
            return False
        target = optical_point.target(profile, intent, self._clock())
        if not target or await bindings.event_focus_binding_issue(self.config_store, profile, intent):
            return False
        adopted = await self.services.call(
            optical_point.ADOPT_FOCUS, **optical_point.context(profile), event_focus_id=runtime.session_id,
            lease_id=runtime.lease_id, fence=runtime.fence, target=target, event_id=intent.event_id,
            event_focus_binding=bindings.event_focus_binding(intent))
        if adopted is not True:
            return False
        previous = runtime.active_key
        runtime.active_key = intent.key
        runtime.candidate_key = ""
        runtime.grace_deadline_monotonic = None
        runtime.focus_history.reacquire_until = 0.
        self._set_state(runtime, "FOCUSED", now)
        self.store.update_session(runtime.session_id, details={"active_event_key": intent.key})
        self._record(profile, runtime, action="focus_coalesced", reason="event_focus_in_view",
                     intent=intent, details={"replaced_event_key": previous, "session_id": runtime.session_id})
        return True

    def _hold_event(self, profile: AttentionProfile, runtime: _DeviceRuntime, now: float, details: dict) -> None:
        """A stopped head has no outstanding navigation task. Its return is still owed."""
        runtime.navigation_task = None
        runtime.focused_since = self._clock()
        runtime.focused_started_monotonic = runtime.session_started_monotonic
        runtime.focus_history.reacquire_until = now + profile.stale_timeout_seconds if runtime.optical_visit.return_pending else 0.
        event = runtime.events.get(runtime.active_key)
        self._set_state(runtime, "FOCUSED", now)
        self.store.update_session(runtime.session_id, details=details)
        self._record(profile, runtime, action="focus_acquired",
                     reason="event_focus_arrived" if runtime.optical_visit.return_pending else "guard_photo_verified",
                     intent=event.intent if event else None, details=details)

    async def _return_event_focus(self, profile: AttentionProfile, runtime: _DeviceRuntime,
                                  now: float, reason: str) -> bool:
        visit = runtime.optical_visit
        if runtime.navigation_task is not None:
            return False
        if not visit or not visit.return_pending:
            self._close_focus(profile, runtime, now, reason=reason)
            return True
        if not runtime.lease_id or runtime.fence is None or runtime.automation_suspended:
            await self._fault(profile, runtime, "event_focus_control_lost")
            return False
        session = runtime.session_id
        command = runtime.command_id = f"ptz_attention_return_{uuid.uuid4().hex}"
        runtime.command_started_monotonic = now
        runtime.command_event_key = runtime.active_key
        runtime.settle_deadline = now + routes.ROUND_TRIP_TIMEOUT
        self._set_state(runtime, "RETURNING", now)

        def reserve():
            if (runtime.command_id != command or runtime.session_id != session or runtime.optical_visit is not visit
                    or runtime.automation_suspended or runtime.state != "RETURNING"):
                return None
            return visit.reserve(self.store, session, profile, returning=True)

        self.store.update_session(session, details={"return_command_id": command, "return_trigger": reason})
        runtime.navigation_task = asyncio.create_task(self.services.call(
            optical_point.RETURN_FOCUS, **optical_point.context(profile),
            event_focus_id=session, lease_id=runtime.lease_id, fence=runtime.fence,
            command_id=command, return_command_reservation=reserve))
        runtime.navigation_task.add_done_callback(lambda _: self._navigation_finished.set())
        active = runtime.events.get(runtime.active_key)
        self._record(profile, runtime, action="return_home_submitted", reason=reason,
                     intent=active.intent if active else None)
        return True

    async def _finish_focus_return(self, profile: AttentionProfile, runtime: _DeviceRuntime,
                                   now: float, result: object) -> None:
        visit = runtime.optical_visit
        if not visit.verified_return(result, runtime.command_id, runtime.session_id):
            reason = routes.reason_code(result.get("reason") if isinstance(result, dict) else "", "route_unconfirmed")
            await self._fault(profile, runtime, reason)
            return
        visit.return_pending = False
        details = dict(visit.counts(), return_pending=False, return_verified=True,
                       return_acknowledged_commands=result["acknowledged_commands"],
                       session_id=runtime.session_id, return_command_id=runtime.command_id)
        self.store.update_session(runtime.session_id, details=details)
        if not await self._stop_and_release(runtime, profile=profile, emergency=False):
            await self._fault(profile, runtime, "route_release_failed", details=details)
            return
        self._close_focus(profile, runtime, now, reason="route_return_verified", details=details)

    def _close_focus(self, profile: AttentionProfile, runtime: _DeviceRuntime, now: float,
                     *, reason: str, details: dict | None = None) -> None:
        active = runtime.events.get(runtime.active_key)
        if active:
            active.closed_monotonic = now
            active.observation_expired = False
        self._record(profile, runtime, action="focus_ended", reason=reason,
                     intent=active.intent if active else None, details=details)
        self._end_session(runtime, outcome=reason)
        self._clear_command(runtime)
        # A candidate seen before the return cannot authorize a trip from a new pose.
        for item in runtime.events.values():
            if item.open:
                item.resolved = None
        if not runtime.candidate_key:
            self._set_cooldown(runtime, now=now, seconds=profile.cooldown_seconds)
        runtime.active_key = runtime.candidate_key = ""
        runtime.focused_since = runtime.focused_started_monotonic = None
        runtime.grace_deadline_monotonic = None
        self._set_state(runtime, "MANUAL_OVERRIDE" if profile.mode == "paused" else "IDLE", now)

    async def _abandon_focus(self, profile: AttentionProfile | None, runtime: _DeviceRuntime) -> None:
        if not (profile and profile.event_focus and runtime.session_id and runtime.optical_visit
                and runtime.optical_visit.outbound):
            return
        # Never drive over an operator. Cameras keeps its durable recovery record.
        self._mark_recovery_required(runtime, reason="event_focus_interrupted")
        try:
            await self.services.call(optical_point.ABANDON_FOCUS, **optical_point.context(profile),
                                     event_focus_id=runtime.session_id)
        except Exception:
            _LOGGER.warning("Event focus cleanup pending for profile %s", profile.id, exc_info=True)

    async def _begin_return(
        self,
        profile: AttentionProfile,
        runtime: _DeviceRuntime,
        now: float,
        *,
        reason: str,
        manual_recovery: bool = False,
        prepare_response: bool = False,
    ) -> bool:
        if profile.event_focus and runtime.session_id:
            return await self._return_event_focus(profile, runtime, now, reason)
        if profile.requires_round_trip:
            self._record(profile, runtime, action="route_blocked", reason="manual_view_preserved")
            return False
        if not manual_recovery and await self._expire_campaign(profile, runtime):
            return False
        task, runtime.navigation_task = runtime.navigation_task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        runtime.active_key = ""
        runtime.candidate_key = ""
        runtime.focused_since = None
        runtime.focused_started_monotonic = None
        runtime.grace_deadline_monotonic = None
        mode = effective_mode(profile)
        if mode == "disabled":
            released = await self._stop_and_release(runtime, profile=profile, emergency=False)
            if not released:
                self._mark_recovery_required(runtime, reason="lease_release_failed")
                runtime.fault = "lease_release_failed"
                self._set_state(runtime, "FAULT", now)
                return False
            self._end_session(runtime, outcome="returned_home")
            self._set_cooldown(runtime, now=now, seconds=profile.cooldown_seconds)
            runtime.fault = ""
            self._clear_command(runtime)
            self._set_state(runtime, "MANUAL_OVERRIDE" if profile.mode == "paused" else "IDLE", now)
            return True
        resolved = await self._resolve_home(profile)
        if mode == "shadow":
            if resolved is None:
                self._record(
                    profile, runtime, action="shadow_blocked", reason="home_target_unresolved"
                )
                self._end_session(runtime, outcome="return_home_failed")
            else:
                self._record(
                    profile,
                    runtime,
                    action="shadow_return_home",
                    reason=reason,
                    preset_token=resolved.preset_token,
                    details={"target": resolved.panorama.model_dump(mode="json")} if resolved.panorama else {"view_id": resolved.view_id},
                )
                self._end_session(runtime, outcome="returned_home")
            released = await self._stop_and_release(runtime, profile=profile, emergency=False)
            if not released:
                self._mark_recovery_required(runtime, reason="lease_release_failed")
                runtime.fault = "lease_release_failed"
                self._set_state(runtime, "FAULT", now)
                return False
            self._set_cooldown(runtime, now=now, seconds=profile.cooldown_seconds)
            runtime.fault = ""
            self._clear_command(runtime)
            self._set_state(runtime, "MANUAL_OVERRIDE" if profile.mode == "paused" else "IDLE", now)
            return resolved is not None
        if resolved is None:
            await self._fault(profile, runtime, "home_target_unresolved")
            return False
        missing = [
            service_id for service_id, available in self.service_status(profile).items() if not available
        ]
        if missing:
            await self._fault(profile, runtime, f"live_services_missing: {', '.join(missing)}")
            return False
        try:
            await self._ensure_lease(profile, runtime, now, manual_recovery=manual_recovery)
            runtime.command_id = f"ptz_attention_{uuid.uuid4().hex}"
            runtime.command_event_key = "__prepare_response__" if prepare_response else "__return_home__"
            runtime.command_started_monotonic = None
            if not runtime.session_id:
                self._start_session(profile, runtime, resolved)
            runtime.command_started_monotonic = self._monotonic_clock()
            runtime.command_preset = resolved.preset_token
            runtime.command_target_key = resolved.target_key
            if resolved.panorama is not None:
                runtime.navigation_task = asyncio.create_task(self.services.call(
                    "cameras.panorama.navigate_attention", destination=resolved.panorama.model_dump(mode="json"),
                    lease_id=runtime.lease_id, fence=runtime.fence, command_id=runtime.command_id, returning=True,
                    **({"prepare_response": True} if prepare_response else {}),
                    **self._command_budget_options(profile, returning=not prepare_response)))
                runtime.navigation_task.add_done_callback(lambda _: self._navigation_finished.set())
                runtime.settle_deadline = now + profile.settle_timeout_seconds
                self._set_state(runtime, "RETURNING", now)
                self._record(profile, runtime, action="return_home_submitted", reason=reason,
                    details={"target": resolved.panorama.model_dump(mode="json")})
                return True
            response = await self.services.call(
                "cameras.control.submit",
                lease_id=runtime.lease_id,
                fence=runtime.fence,
                command_id=runtime.command_id,
                command={"kind": "goto_preset", "preset_token": resolved.preset_token},
            )
            self._validate_submit_receipt(profile, runtime, response)
            runtime.motion_epoch = (
                response.get("motion_epoch") if isinstance(response, dict) else None
            )
            runtime.settle_deadline = now + profile.settle_timeout_seconds
            self._set_state(runtime, "RETURNING", now)
            self._record(
                profile,
                runtime,
                action="return_home_submitted",
                reason=reason,
                preset_token=resolved.preset_token,
                details={"view_id": resolved.view_id, "command_id": runtime.command_id},
            )
            return True
        except _CampaignExpiredError:
            if manual_recovery:
                await self._fault(profile, runtime, "manual_return_timeout")
            else:
                await self._expire_campaign(profile, runtime)
            return False
        except _CommandOwnershipStaleError:
            await self._reconcile_stale_command_ownership(
                profile,
                runtime,
                now=now,
            )
            return False
        except _LeaseOwnershipLostError:
            await self._enter_manual_override(
                profile,
                runtime,
                "lease_lost_before_return",
                now=now,
            )
            return False
        except Exception as error:
            if not manual_recovery and await self._expire_campaign(profile, runtime):
                return False
            _LOGGER.debug(
                "PTZ Attention return home failed for profile=%s",
                profile.id,
                exc_info=True,
            )
            await self._fault(profile, runtime, "return_home_failed", details=_failure_details(error, "return_home"))
            return False

    async def _observe_move(
        self, profile: AttentionProfile, runtime: _DeviceRuntime, now: float
    ) -> None:
        if now >= runtime.settle_deadline:
            await self._fault(profile, runtime, "movement_settle_timeout")
            return
        if profile.panorama_element_id:
            await self._observe_panorama_move(profile, runtime, now)
            return
        try:
            snapshot = await self.services.call(
                "cameras.control.snapshot",
                camera_id=profile.camera_id,
                source_id=profile.source_id,
                ptz_device_id=profile.ptz_device_id,
                refresh_physical=True,
            )
        except Exception:
            _LOGGER.debug(
                "PTZ Attention physical snapshot failed for profile=%s",
                profile.id,
                exc_info=True,
            )
            await self._fault(profile, runtime, "snapshot_failed")
            return
        if not isinstance(snapshot, dict):
            await self._fault(profile, runtime, "snapshot_invalid")
            return
        if snapshot.get("fault"):
            _LOGGER.debug(
                "PTZ Attention camera fault for profile=%s: %r",
                profile.id,
                snapshot.get("fault"),
            )
            await self._fault(profile, runtime, "camera_fault")
            return
        if not self._snapshot_owns_lease(runtime, snapshot):
            if self._snapshot_confirms_other_owner(runtime, snapshot):
                await self._enter_manual_override(profile, runtime, "lease_lost", now=now)
            elif self._snapshot_confirms_not_owned(runtime, snapshot):
                await self._fault(profile, runtime, "lease_lost_without_owner")
            return
        if snapshot.get("automation_ready") is not True:
            if snapshot.get("automation_ready") is False:
                await self._automation_readiness_lost(
                    profile,
                    runtime,
                    str(
                        snapshot.get("automation_ready_reason")
                        or "automation_exclusive_control_not_confirmed"
                    ),
                    now=now,
                )
            return
        last_command = snapshot.get("last_command")
        if not isinstance(last_command, dict):
            return
        seen_command = str(last_command.get("command_id") or "")
        if not seen_command or seen_command != runtime.command_id:
            return
        snapshot_epoch = snapshot.get("motion_epoch")
        if runtime.motion_epoch is None and snapshot_epoch is not None:
            runtime.motion_epoch = snapshot_epoch
        if runtime.motion_epoch is None or snapshot_epoch is None:
            return
        if str(snapshot_epoch) != str(runtime.motion_epoch):
            return
        if snapshot.get("geometry_safe") is not True:
            return
        if str(snapshot.get("motion_state") or "").strip().lower() != "stable":
            return
        await self._complete_move(profile, runtime, now)

    async def _complete_move(self, profile: AttentionProfile, runtime: _DeviceRuntime, now: float,
                             *, visual_evidence: dict | None = None) -> None:
        if runtime.state == "RETURNING":
            released = await self._stop_and_release(runtime, profile=profile, emergency=False)
            if not released:
                self._mark_recovery_required(runtime, reason="lease_release_failed")
                self._end_session(runtime, outcome="fault")
                runtime.fault = "lease_release_failed"
                self._set_state(runtime, "FAULT", now)
                self._record(
                    profile,
                    runtime,
                    action="fault",
                    reason=runtime.fault,
                    details={"cleanup_confirmed": False},
                )
                return
            if runtime.session_id:
                self.store.update_session(runtime.session_id, details={"return_verified": True})
            if runtime.command_event_key == "__prepare_response__":
                self._record(profile, runtime, action="response_prepared", reason="local_probe_and_return_verified",
                    details={"response": visual_evidence.get("response_preparation"),
                             "return_measurement": visual_evidence.get("measurement"),
                             "image_url": visual_evidence.get("image_url")})
            self._end_session(runtime, outcome="returned_home")
            self._clear_command(runtime)
            self._set_cooldown(runtime, now=now, seconds=profile.cooldown_seconds)
            runtime.fault = ""
            if runtime.recovery_required:
                self.store.clear_recovery_required(profile.ptz_device_id)
                runtime.recovery_required = False
            self._set_state(runtime, "MANUAL_OVERRIDE" if profile.mode == "paused" else "IDLE", now)
            self._record(profile, runtime, action="returned_home", reason="camera_settled")
            return
        tracked = runtime.events.get(runtime.active_key)
        if tracked is None or tracked.resolved is None:
            await self._fault(profile, runtime, "active_event_missing_after_move")
            return
        if runtime.focused_started_monotonic is None:
            runtime.focused_since = self._clock()
            runtime.focused_started_monotonic = now
        if tracked.observation_hold_until is not None:
            tracked.observation_hold_until = min(now + self._remaining_hold(profile, tracked.intent),
                tracked.interest_started_monotonic + profile.max_focus_seconds)
        geometry = visual_evidence.get("frame_geometry") if visual_evidence else None
        tracked.arrival_geometry = deepcopy(geometry) if (isinstance(geometry, dict)
            and geometry.get("capture_evidence") == visual_evidence.get("capture_evidence")) else None
        self._set_state(runtime, "FOCUSED", now)
        if not runtime.session_id:
            await self._fault(profile, runtime, "focus_session_missing_after_move")
            return
        self._record(
            profile,
            runtime,
            action="focus_acquired",
            reason="command_accepted_and_camera_settled",
            intent=tracked.intent,
            preset_token=tracked.resolved.preset_token,
            details={
                "command_to_arrival_ms": (
                    max(0.0, now - runtime.command_started_monotonic) * 1000
                    if runtime.command_started_monotonic is not None else None
                ),
                "arrival_source_id": profile.source_id,
                "arrival_evidence": "visual" if tracked.resolved.panorama else "preset_pose",
                **({"framing_projection": visual_evidence.get("framing_projection"),
                    "group_framing_projection": visual_evidence.get("group_framing_projection"),
                    "arrival_image_url": visual_evidence.get("image_url")} if visual_evidence is not None else {}),
            },
        )

    def _following_framing(self, runtime: _DeviceRuntime, wall_now: float, value: dict | None = None) -> dict | None:
        value = runtime.navigation_progress if value is None else value
        if (runtime.state not in {"ACQUIRING", "FOLLOWING"} or runtime.navigation_task is None
                or not isinstance(value, dict) or value.get("command_id") != runtime.command_id
                or value.get("lease_id") != runtime.lease_id or value.get("fence") != runtime.fence):
            return None
        evidence = value.get("evidence", {})
        if not isinstance(evidence, dict) or not isinstance(evidence.get("measurement"), dict):
            return None
        capture = evidence.get("capture_evidence")
        freshness = resolve_frame_freshness(Packet.create(stream_id=runtime.command_id,
            payload={"capture_evidence": capture}), now_unix=wall_now)
        error = evidence.get("measurement", {}).get("center_error_pixels")
        geometry = evidence.get("frame_geometry")
        if (evidence.get("kind") != "visual_following_progress" or evidence.get("arrival_verified") is not False
                or evidence.get("stop_confirmed") is not False or evidence.get("subject_visibility_verified") is not False
                or freshness.age_seconds is None or not 0 <= freshness.age_seconds <= 1
                or not isinstance(geometry, dict) or not capture or geometry.get("capture_evidence") != capture
                or type(error) not in (float, int) or not math.isfinite(error) or error < 0):
            return None
        tracked = runtime.events.get(runtime.active_key)
        if tracked is None or not tracked.open or tracked.resolved is None or tracked.resolved.panorama is None:
            return None
        destination = value.get("destination", {})
        if not isinstance(destination, dict):
            return None
        expected = tracked.resolved.panorama.model_dump(exclude={"ray", "framing", "group_framing"})
        if any(destination.get(key) != val for key, val in expected.items()):
            return None
        return {"kind": "projected_framing_during_command", "source_id": destination.get("source_id"),
            "center_error_pixels": error, "within_center_tolerance": error <= MAXIMUM_LIVE_CENTER_ERROR_PIXELS,
            "observation_age_seconds": freshness.age_seconds, "capture_evidence": deepcopy(capture),
            "arrival_verified": False, "stop_confirmed": False, "subject_visibility_verified": False}

    def _observe_following_progress(self, profile: AttentionProfile, runtime: _DeviceRuntime, now: float) -> None:
        progress = self._following_framing(runtime, self._clock())
        framed = progress is not None and progress["within_center_tolerance"]
        if framed and runtime.state != "FOLLOWING":
            # The original acquisition deadline remains in force. This does not
            # renew a physical window or replace terminal Stop/arrival checks.
            self._set_state(runtime, "FOLLOWING", now)
            self._record(profile, runtime, action="following_framed", reason="projected_during_command",
                details={**progress, "command_to_progress_ms": max(0., now - runtime.command_started_monotonic) * 1000
                    if runtime.command_started_monotonic is not None else None})
        elif not framed and runtime.state == "FOLLOWING":
            self._set_state(runtime, "ACQUIRING", now)

    async def _observe_panorama_move(self, profile: AttentionProfile, runtime: _DeviceRuntime, now: float) -> None:
        task = runtime.navigation_task
        if task is None:
            await self._fault(profile, runtime, "panorama_navigation_missing")
            return
        if not task.done():
            try:
                snapshot = await self.services.call("cameras.control.snapshot", camera_id=profile.camera_id,
                    source_id=profile.source_id, ptz_device_id=profile.ptz_device_id, refresh_physical=False)
                if self._snapshot_confirms_other_owner(runtime, snapshot):
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    runtime.navigation_task = None
                    await self._enter_manual_override(profile, runtime, "lease_lost", now=now)
                elif not self._snapshot_owns_lease(runtime, snapshot) or snapshot.get("automation_ready") is not True:
                    await self._fault(profile, runtime, "panorama_control_lost")
                elif runtime.state != "RETURNING":
                    self._observe_following_progress(profile, runtime, now)
            except Exception:
                await self._fault(profile, runtime, "control_snapshot_unavailable")
            return
        try:
            response = task.result()
            evidence = response["evidence"]
            measurement = evidence["measurement"]
            error = measurement["center_error_pixels"]
            freshness = resolve_frame_freshness(Packet.create(stream_id=runtime.command_id,
                payload={"capture_evidence": evidence.get("capture_evidence")}), now_unix=self._clock())
            destination = ResolvedTarget(panorama=response["destination"])
            returning = runtime.state == "RETURNING"
            if freshness.age_seconds is None or not 0 <= freshness.age_seconds <= 1:
                self._record(profile, runtime, action="arrival_rejected", reason="arrival_observation_expired",
                    details={"observation_age_seconds": freshness.age_seconds, "freshness_reason": freshness.reason})
                raise ValueError("arrival_observation_expired")
            if (response.get("command_id") != runtime.command_id
                    or response.get("lease_id") != runtime.lease_id or response.get("fence") != runtime.fence
                    or response.get("stop_confirmed") is not True or response.get("returning") is not returning
                    or ((not profile.follow_view_updates or returning) and destination.target_key != runtime.command_target_key)
                    or evidence.get("verified") is not True or evidence.get("kind") != "visual_aim_verified"
                    or type(error) not in (int, float) or not 0 <= error <= MAXIMUM_LIVE_CENTER_ERROR_PIXELS):
                raise ValueError("unconfirmed visual arrival")
            if runtime.command_event_key == "__prepare_response__":
                prepared = evidence.get("response_preparation", {})
                if (prepared.get("response_qualified") is not True
                        or not 1 <= prepared.get("following_pulse_limit_seconds", 0) <= 1.2):
                    raise ValueError("response_preparation_unconfirmed")
            snapshot = await self.services.call("cameras.control.snapshot", camera_id=profile.camera_id,
                source_id=profile.source_id, ptz_device_id=profile.ptz_device_id, refresh_physical=False)
            if self._snapshot_confirms_other_owner(runtime, snapshot):
                await self._enter_manual_override(profile, runtime, "lease_lost", now=now)
                return
            if (not self._snapshot_owns_lease(runtime, snapshot) or snapshot.get("automation_ready") is not True
                    or snapshot.get("geometry_safe") is not True or snapshot.get("motion_state") != "stable"
                    or response.get("motion_epoch") is None or snapshot.get("motion_epoch") != response["motion_epoch"]):
                self._record(profile, runtime, action="arrival_rejected", reason="arrival_control_not_stopped",
                    details={key: snapshot.get(key) for key in ("geometry_safe", "motion_state", "motion_epoch", "automation_ready")})
                raise ValueError("visual arrival no longer owns stopped control")
            if profile.follow_view_updates and not returning:
                tracked = runtime.events.get(runtime.active_key)
                if (tracked is None or tracked.resolved is None
                        or tracked.resolved.panorama.model_dump(exclude={"ray", "framing", "group_framing"})
                        != destination.panorama.model_dump(exclude={"ray", "framing", "group_framing"})):
                    raise ValueError("following reference changed")
                tracked.resolved = destination
                runtime.command_target_key = destination.target_key
        except asyncio.CancelledError:
            await self._fault(profile, runtime, "panorama_navigation_cancelled")
            return
        except Exception as failure:
            detail = getattr(failure, "detail", None)
            code = detail.get("code") if isinstance(detail, dict) else getattr(failure, "code", None)
            if (code == "following_observation_expired"
                    and profile.follow_view_updates and runtime.state in {"ACQUIRING", "FOLLOWING"}):
                # The navigator can observe expiry between controller ticks.
                if await self._stop_following_move(profile, runtime, now):
                    await self._expire_following_observation(profile, runtime, now)
                return
            if (code == "attention_interest_expired" and not profile.follow_view_updates
                    and runtime.state == "ACQUIRING"):
                if await self._stop_following_move(profile, runtime, now):
                    await self._begin_return(profile, runtime, now, reason=code)
                return
            if isinstance(code, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,95}", code):
                self._record(profile, runtime, action="arrival_rejected",
                    reason=code)
            await self._fault(profile, runtime, "panorama_arrival_unconfirmed",
                details=_failure_details(failure, "verify_arrival"))
            return
        runtime.navigation_task = None
        await self._complete_move(profile, runtime, now, visual_evidence=evidence)

    async def _resolve(
        self, profile: AttentionProfile, intent: AttentionIntent
    ) -> tuple[ResolvedTarget | None, str]:
        if profile.optical_point:
            return await optical_point.resolve(self.services, profile, intent, self._clock())
        if intent.target and intent.target.optical_observation:
            return None, "optical_profile_required"
        if profile.panorama_element_id and not intent.group_framing_complete:
            return None, "group_framing_unavailable"
        if intent.target is None:
            return None, "target_missing_or_invalid"
        if profile.panorama_element_id:
            if intent.preferred_view_id:
                return None, "panorama_preset_target_incompatible"
            anchor = intent.target.world_anchor or (intent.target.world_envelope.center if intent.target.world_envelope else None)
            radius = intent.target.world_envelope.radius_meters if intent.target.world_envelope else 0
            if anchor is None:
                return None, "mapped_target_required"
            if not target_in_region(anchor, profile.attention_region, radius):
                return None, "target_outside_attention_region"
            if profile.uses_attention_routes:
                return await routes.resolve_route(self.services, profile, intent, self._clock())
            target = intent.target.service_payload()
            if intent.group_framing:
                if intent.target.world_envelope is None or intent.target.world_envelope.member_count != len(intent.group_framing.members):
                    return None, "group_member_count_mismatch"
                target["group_framing"] = intent.group_framing.model_dump(mode="json")
            elif intent.framing_observation and intent.framing_observation.panorama:
                target["framing"] = intent.framing_observation.model_dump(mode="json")
            return await self._resolve_panorama(profile, target)
        if not self.has_service("cameras.views.resolve_target"):
            return None, "target_resolver_unavailable"
        try:
            raw = await self.services.call(
                "cameras.views.resolve_target",
                camera_id=profile.camera_id,
                source_id=profile.source_id,
                ptz_device_id=profile.ptz_device_id,
                composition_id=profile.composition_id,
                target=intent.target.service_payload(),
                preferred_view_id=intent.preferred_view_id or None,
                eligible_view_ids=profile.eligible_view_ids,
            )
            return ResolvedTarget.model_validate(raw), ""
        except Exception:
            return None, "target_resolution_failed"

    async def _resolve_panorama(self, profile: AttentionProfile, target: dict) -> tuple[ResolvedTarget | None, str]:
        if not self.has_service("cameras.panorama.resolve_target"):
            return None, "target_resolver_unavailable"
        try:
            raw = await self.services.call("cameras.panorama.resolve_target", camera_id=profile.camera_id,
                source_id=profile.source_id, composition_id=profile.composition_id,
                element_id=profile.panorama_element_id, target=target)
            if not isinstance(raw, dict):
                return None, "target_resolution_invalid"
            if raw.get("status") != "ready":
                reason = raw.get("reason")
                # Service codes are useful diagnostics; arbitrary error text may contain credentials.
                if isinstance(reason, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,95}", reason):
                    return None, reason
                return None, "panorama_target_unavailable"
            if any(raw.get(key) != value for key, value in {
                "camera_id": profile.camera_id, "source_id": profile.source_id,
                "composition_id": profile.composition_id, "element_id": profile.panorama_element_id,
            }.items()):
                return None, "panorama_target_binding_mismatch"
            if effective_mode(profile) == "live_panorama" and raw.get("attention_qualified") is not True:
                return None, "attention_physical_qualification_required"
            return ResolvedTarget(panorama={key: raw[key] for key in (
                "camera_id", "source_id", "composition_id", "element_id", "job_id", "revision")}
                | {"ray": raw["target"]["ray"], "framing": raw["target"].get("framing"),
                    "group_framing": raw["target"].get("group_framing")}, confidence=0, reason="panorama_mapped"), ""
        except Exception:
            return None, "target_resolution_failed"

    async def _resolve_home(self, profile: AttentionProfile) -> ResolvedTarget | None:
        if profile.panorama_element_id:
            home = profile.home_target.model_dump(exclude_none=True)
            context = None
            if profile.operator_managed:
                try:
                    active = await self.services.call("cameras.panorama.get_active", camera_id=profile.camera_id,
                        source_id=profile.source_id, composition_id=profile.composition_id,
                        element_id=profile.panorama_element_id)
                    context = active.get("job") or {}
                    if (active.get("applies") is not True or context.get("attention", {}).get("qualified") is not True
                            or context["attention"].get("home_target") != home):
                        return None
                except Exception:
                    return None
            resolved, _ = await self._resolve_panorama(profile, {"world_anchor": home})
            if context is not None and (resolved is None or resolved.panorama is None
                    or resolved.panorama.job_id != context.get("id")
                    or resolved.panorama.revision != context.get("revision")):
                return None
            return resolved
        if not profile.home_view_id or not self.has_service("cameras.views.resolve_target"):
            return None
        try:
            raw = await self.services.call(
                "cameras.views.resolve_target",
                camera_id=profile.camera_id,
                source_id=profile.source_id,
                ptz_device_id=profile.ptz_device_id,
                composition_id=profile.composition_id,
                target={"bbox01": [0.0, 0.0, 1.0, 1.0]},
                preferred_view_id=profile.home_view_id,
                eligible_view_ids=profile.eligible_view_ids,
            )
            resolved = ResolvedTarget.model_validate(raw)
            if resolved.view_id != profile.home_view_id:
                return None
            return resolved
        except Exception:
            return None

    async def _ensure_lease(
        self, profile: AttentionProfile, runtime: _DeviceRuntime, now: float, *, manual_recovery: bool = False,
    ) -> None:
        def budget_remaining():
            if manual_recovery and runtime.manual_return_deadline_monotonic is not None:
                return runtime.manual_return_deadline_monotonic - self._monotonic_clock()
            return self._campaign_remaining(profile, runtime)
        remaining = budget_remaining()
        if remaining is not None and remaining <= 0:
            raise _CampaignExpiredError("campaign_expired")
        readiness = await self.services.call(
            "cameras.control.snapshot",
            camera_id=profile.camera_id,
            source_id=profile.source_id,
            ptz_device_id=profile.ptz_device_id,
        )
        remaining = budget_remaining()
        if remaining is not None and remaining <= 0:
            raise _CampaignExpiredError("campaign_expired")
        if not isinstance(readiness, dict):
            raise RuntimeError("invalid automation readiness snapshot")
        if str(readiness.get("ptz_device_id") or "") != profile.ptz_device_id:
            raise RuntimeError("automation readiness snapshot device mismatch")
        if not runtime.lease_id and readiness.get("active_lease") and not readiness.get("fault"):
            raise _ControlOccupiedError("control_occupied")
        if readiness.get("automation_ready") is not True:
            reason = str(
                readiness.get("automation_ready_reason")
                or readiness.get("reason")
                or "automation_exclusive_control_not_confirmed"
            )
            raise _AutomationNotReadyError(reason)
        if runtime.lease_id:
            if self._snapshot_owns_lease(runtime, readiness):
                return
            if self._snapshot_confirms_other_owner(runtime, readiness):
                raise _LeaseOwnershipLostError("automation lease ownership changed")
            raise RuntimeError("automation lease ownership is unknown")
        if runtime.capture_owner_id:
            if not await self._release_session_capture(runtime):
                raise RuntimeError("previous session capture cleanup failed")
            remaining = budget_remaining()
            if remaining is not None and remaining <= 0:
                raise _CampaignExpiredError("campaign_expired")
        try:
            raw = await self.services.call(
                "cameras.control.acquire",
                camera_id=profile.camera_id,
                source_id=profile.source_id,
                owner_id=f"ptz_attention:{profile.id}",
                owner_kind="automation",
                ttl_s=profile.lease_ttl_seconds,
                automation_tracking_disabled_confirmed=(
                    profile.same_head_observer_acknowledged
                ),
                **({"maximum_duration_s": remaining} if remaining is not None else {}),
            )
        except PtzControlError as error:
            # A competing acquisition may win after the snapshot; it has sent no command for us.
            if str(error) == "PTZ control is busy":
                raise _ControlOccupiedError("control_occupied") from error
            raise
        if not isinstance(raw, dict):
            raise RuntimeError("invalid lease response")
        device_id = str(raw.get("ptz_device_id") or "")
        lease_id = str(raw.get("lease_id") or "")
        if device_id != profile.ptz_device_id or not lease_id or raw.get("fence") is None:
            raise RuntimeError("lease response does not match profile")
        runtime.lease_id = lease_id
        runtime.fence = raw.get("fence")
        runtime.lease_expires_at = float(
            raw.get("expires_at") or self._clock() + profile.lease_ttl_seconds
        )
        runtime.next_renew_at = self._renew_deadline(
            now_monotonic=now,
            expires_at_epoch=runtime.lease_expires_at,
            lease_ttl_seconds=profile.lease_ttl_seconds,
        )
        remaining = budget_remaining()
        if remaining is not None and remaining <= 0:
            raise _CampaignExpiredError("campaign_expired")

        if effective_mode(profile) == "live_panorama" and not runtime.capture_owner_id and all(
            self.has_service(service) for service in ("cameras.capture.resolve", "cameras.capture.open", "cameras.capture.release_owner")
        ):
            runtime.capture_owner_id = f"ptz_attention_capture:{lease_id}:{runtime.fence}"
            runtime.capture_open_task = asyncio.create_task(
                self._open_session_capture(profile, runtime.capture_owner_id),
                name=f"ptz-attention-capture:{profile.id}",
            )

    async def _open_session_capture(self, profile: AttentionProfile, owner_id: str) -> None:
        try:
            resolved = await self.services.call("cameras.capture.resolve",
                camera_id=profile.camera_id, source_id=profile.source_id)
            if (not isinstance(resolved, dict) or resolved.get("camera_id") != profile.camera_id
                    or resolved.get("source_id") != profile.source_id):
                raise RuntimeError("Session capture source binding changed")
            # Match panorama navigation demand so closing a move does not restart the decoder.
            await self.services.call(
                "cameras.capture.open", owner_id=owner_id,
                camera_id=profile.camera_id, source_id=profile.source_id,
                fps=navigation_capture_fps(resolved.get("fps")),
            )
        except Exception:
            _LOGGER.warning("PTZ attention capture warmup failed for profile=%s", profile.id, exc_info=True)

    async def _release_session_capture(self, runtime: _DeviceRuntime) -> bool:
        task, runtime.capture_open_task = runtime.capture_open_task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if not runtime.capture_owner_id:
            return True
        try:
            result = await self.services.call("cameras.capture.release_owner", owner_id=runtime.capture_owner_id)
            if not isinstance(result, dict) or result.get("ok") is not True:
                raise RuntimeError("capture release was not acknowledged")
        except Exception:
            _LOGGER.warning("PTZ attention capture cleanup failed for device=%s", runtime.ptz_device_id, exc_info=True)
            return False
        runtime.capture_owner_id = ""
        return True

    async def _renew_if_due(
        self, profile: AttentionProfile, runtime: _DeviceRuntime, now: float
    ) -> None:
        if not runtime.lease_id or now < runtime.next_renew_at:
            return
        try:
            raw = await self.services.call(
                "cameras.control.renew",
                lease_id=runtime.lease_id,
                fence=runtime.fence,
                ttl_s=profile.lease_ttl_seconds,
            )
            if not isinstance(raw, dict):
                raise RuntimeError("invalid lease renewal response")
            if str(raw.get("ptz_device_id") or "") != profile.ptz_device_id:
                raise RuntimeError("lease renewal device changed")
            if str(raw.get("lease_id") or "") != runtime.lease_id:
                raise RuntimeError("lease renewal id changed")
            if raw.get("fence") is None or str(raw.get("fence")) != str(runtime.fence):
                raise RuntimeError("lease renewal fence changed")
            runtime.lease_expires_at = float(
                raw.get("expires_at") or self._clock() + profile.lease_ttl_seconds
            )
            runtime.next_renew_at = self._renew_deadline(
                now_monotonic=now,
                expires_at_epoch=runtime.lease_expires_at,
                lease_ttl_seconds=profile.lease_ttl_seconds,
            )
        except Exception:
            _LOGGER.debug(
                "PTZ Attention lease renewal failed for profile=%s",
                profile.id,
                exc_info=True,
            )
            try:
                ownership_snapshot = await self.services.call(
                    "cameras.control.snapshot",
                    camera_id=profile.camera_id,
                    source_id=profile.source_id,
                    ptz_device_id=profile.ptz_device_id,
                )
            except Exception:
                _LOGGER.debug(
                    "PTZ Attention lease ownership reconciliation failed for profile=%s",
                    profile.id,
                    exc_info=True,
                )
                await self._fault(profile, runtime, "lease_renew_failed")
                return
            if not isinstance(ownership_snapshot, dict):
                await self._fault(profile, runtime, "lease_renew_failed")
                return
            if not self._snapshot_owns_lease(runtime, ownership_snapshot):
                if self._snapshot_confirms_other_owner(runtime, ownership_snapshot):
                    await self._enter_manual_override(
                        profile,
                        runtime,
                        "lease_lost",
                        now=now,
                    )
                elif self._snapshot_confirms_not_owned(runtime, ownership_snapshot):
                    await self._fault(
                        profile,
                        runtime,
                        "lease_lost_without_owner",
                    )
                else:
                    await self._fault(
                        profile,
                        runtime,
                        "lease_renew_ownership_unknown",
                    )
                return
            await self._fault(profile, runtime, "lease_renew_failed")
            return

        try:
            snapshot = await self.services.call(
                "cameras.control.snapshot",
                camera_id=profile.camera_id,
                source_id=profile.source_id,
                ptz_device_id=profile.ptz_device_id,
            )
        except Exception:
            _LOGGER.debug(
                "PTZ Attention post-renew snapshot failed for profile=%s",
                profile.id,
                exc_info=True,
            )
            await self._fault(profile, runtime, "renew_snapshot_failed")
            return
        if not isinstance(snapshot, dict):
            await self._fault(profile, runtime, "renew_snapshot_invalid")
            return
        if not self._snapshot_owns_lease(runtime, snapshot):
            if self._snapshot_confirms_other_owner(runtime, snapshot):
                await self._enter_manual_override(profile, runtime, "lease_lost", now=now)
            elif self._snapshot_confirms_not_owned(runtime, snapshot):
                await self._fault(profile, runtime, "lease_lost_without_owner")
            else:
                await self._fault(profile, runtime, "renew_snapshot_ownership_unknown")
            return
        if snapshot.get("automation_ready") is not True:
            await self._automation_readiness_lost(
                profile,
                runtime,
                str(
                    snapshot.get("automation_ready_reason")
                    or "automation_exclusive_control_not_confirmed"
                ),
                now=now,
            )

    async def _stop_and_release(
        self,
        runtime: _DeviceRuntime,
        *,
        profile: AttentionProfile | None,
        emergency: bool,
    ) -> bool:
        try:
            released = await self._stop_and_release_control(runtime, profile=profile, emergency=emergency)
        finally:
            # Stop is attempted before waiting for capture startup or decoder cleanup.
            capture_released = await self._release_session_capture(runtime)
        return released and capture_released

    async def _stop_and_release_control(
        self,
        runtime: _DeviceRuntime,
        *,
        profile: AttentionProfile | None,
        emergency: bool,
    ) -> bool:
        runtime.retargeting = False
        task, runtime.navigation_task = runtime.navigation_task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if emergency:
            await self._abandon_focus(profile, runtime)
        if not runtime.lease_id:
            return True
        if runtime.fence is None:
            return await self._clear_if_control_gone(runtime)
        if emergency:
            if not self.has_service("cameras.control.submit"):
                return await self._guarded_emergency_stop(runtime, profile=profile)
            stop_command_id = f"ptz_attention_stop_{uuid.uuid4().hex}"
            try:
                response = await self.services.call(
                    "cameras.control.submit",
                    lease_id=runtime.lease_id,
                    fence=runtime.fence,
                    command_id=stop_command_id,
                    command={"kind": "stop", "pan_tilt": True, "zoom": True},
                )
                self._validate_command_receipt(runtime, response, stop_command_id)
            except Exception:
                return await self._guarded_emergency_stop(runtime, profile=profile)
        if not self.has_service("cameras.control.release"):
            return await self._clear_if_control_gone(runtime)
        lease_id = runtime.lease_id
        try:
            response = await self.services.call(
                "cameras.control.release",
                lease_id=runtime.lease_id,
                fence=runtime.fence,
            )
            if not isinstance(response, dict) or response.get("ok") is not True:
                raise RuntimeError("lease release was not acknowledged")
            response_device = str(response.get("ptz_device_id") or "")
            if response_device and response_device != runtime.ptz_device_id:
                raise RuntimeError("lease release device mismatch")
            response_lease = str(response.get("lease_id") or "")
            if response_lease and response_lease != lease_id:
                raise RuntimeError("lease release id mismatch")
        except Exception:
            return await self._clear_if_control_gone(runtime)
        self._clear_lease(runtime)
        return True

    async def _guarded_emergency_stop(
        self,
        runtime: _DeviceRuntime,
        *,
        profile: AttentionProfile | None,
    ) -> bool:
        if (
            profile is None
            or not runtime.lease_id
            or runtime.fence is None
            or not self.has_service("cameras.control.emergency_stop")
        ):
            return False
        lease_id = runtime.lease_id
        try:
            fence = int(runtime.fence)
        except (TypeError, ValueError):
            return False
        try:
            response = await self.services.call(
                "cameras.control.emergency_stop",
                camera_id=profile.camera_id,
                source_id=profile.source_id,
                expected_lease_id=lease_id,
                expected_fence=fence,
            )
        except Exception:
            _LOGGER.debug(
                "PTZ Attention guarded emergency stop failed for profile=%s",
                profile.id,
                exc_info=True,
            )
            # An expired lease cannot authorize Stop; reconcile only a confirmed idle device without an owner.
            return await self._clear_if_control_gone(runtime, require_unowned=True)
        if not isinstance(response, dict) or response.get("ok") is not True:
            return False
        if str(response.get("ptz_device_id") or "") != runtime.ptz_device_id:
            return False
        if response.get("state_published") is not True:
            return False
        try:
            response_fence = int(response.get("fence"))
        except (TypeError, ValueError):
            return False
        if response_fence <= fence:
            return False
        self._clear_lease(runtime)
        return True

    async def _fault(
        self,
        profile: AttentionProfile,
        runtime: _DeviceRuntime,
        reason: str,
        *,
        intent: AttentionIntent | None = None,
        details: dict | None = None,
    ) -> None:
        position_unknown = self._position_may_require_recovery(
            runtime,
            profile=profile,
        )
        released = await self._stop_and_release(runtime, profile=profile, emergency=True)
        if position_unknown or not released:
            self._mark_recovery_required(runtime, reason=reason)
        if runtime.optical_visit:
            details = dict(runtime.optical_visit.evidence(None, runtime.command_id), **(details or {}))
            details.update(command_id=runtime.command_id, session_id=runtime.session_id,
                           recovery_required=runtime.recovery_required)
            self.store.update_session(runtime.session_id, details=details)
        self._end_session(runtime, outcome="fault")
        runtime.fault = str(reason)
        active = runtime.events.get(runtime.active_key)
        self._set_state(runtime, "FAULT", self._clock())
        try:
            self._record(
                profile,
                runtime,
                action="fault",
                reason=str(reason),
                intent=intent or (active.intent if active is not None else None),
                details={**(details or {}), "cleanup_confirmed": released},
            )
        finally:
            runtime.events.clear()
            runtime.active_key = ""
            runtime.candidate_key = ""
            runtime.grace_deadline_monotonic = None
            runtime.focused_since = None
            runtime.focused_started_monotonic = None
            if released:
                self._clear_command(runtime)

    async def _enter_manual_override(
        self,
        profile: AttentionProfile,
        runtime: _DeviceRuntime,
        reason: str,
        *,
        now: float,
    ) -> None:
        if profile.requires_round_trip and runtime.navigation_task is not None:
            task, runtime.navigation_task = runtime.navigation_task, None
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            if self._position_may_require_recovery(runtime, profile=profile) and (
                    task.cancelled() or task.exception() is not None or not self._verified_receipt(runtime, task.result())):
                self._mark_recovery_required(runtime, reason="route_ownership_lost")
        await self._abandon_focus(profile, runtime)
        self._end_session(runtime, outcome="lease_lost")
        self._clear_lease(runtime)
        runtime.events.clear()
        runtime.active_key = ""
        runtime.candidate_key = ""
        runtime.grace_deadline_monotonic = None
        runtime.focused_since = None
        runtime.focused_started_monotonic = None
        runtime.fault = str(reason)
        self._clear_command(runtime)
        self._set_state(runtime, "MANUAL_OVERRIDE", now)
        capture_released = await self._release_session_capture(runtime)
        self._record(profile, runtime, action="manual_override", reason=str(reason),
                     details={"capture_cleanup_confirmed": capture_released})

    async def _automation_readiness_lost(
        self,
        profile: AttentionProfile,
        runtime: _DeviceRuntime,
        reason: str,
        *,
        now: float,
    ) -> None:
        position_unknown = self._position_may_require_recovery(
            runtime,
            profile=profile,
        )
        released = await self._stop_and_release(runtime, profile=profile, emergency=True)
        if position_unknown or not released:
            self._mark_recovery_required(runtime, reason=_RECOVERY_FAULT)
        self._end_session(runtime, outcome="automation_not_ready")
        runtime.events.clear()
        runtime.active_key = ""
        runtime.candidate_key = ""
        runtime.grace_deadline_monotonic = None
        runtime.focused_since = None
        runtime.focused_started_monotonic = None
        _LOGGER.debug(
            "PTZ Attention automation readiness lost for profile=%s: %s",
            profile.id,
            reason,
        )
        runtime.fault = "automation_not_ready"
        if released and not position_unknown:
            self._clear_command(runtime)
            self._set_state(runtime, "MANUAL_OVERRIDE", now)
            self._record(
                profile,
                runtime,
                action="manual_override",
                reason=runtime.fault,
            )
        else:
            self._set_state(runtime, "FAULT", now)
            self._record(
                profile,
                runtime,
                action="fault",
                reason=runtime.fault,
                details={"cleanup_confirmed": False},
            )

    async def _clear_if_control_gone(self, runtime: _DeviceRuntime, *, require_unowned: bool = False) -> bool:
        if not self.has_service("cameras.control.snapshot"):
            return False
        try:
            snapshot = await self.services.call(
                "cameras.control.snapshot",
                ptz_device_id=runtime.ptz_device_id,
            )
        except Exception:
            return False
        if not isinstance(snapshot, dict):
            return False
        if require_unowned and snapshot.get("active_lease") is not None:
            return False
        if self._snapshot_confirms_other_owner(runtime, snapshot):
            self._clear_lease(runtime)
            return True
        if not self._snapshot_confirms_not_owned(runtime, snapshot):
            return False
        if (
            snapshot.get("active_lease") is not None
            or str(snapshot.get("state") or "").strip().lower() != "idle"
            or snapshot.get("fault")
            or str(snapshot.get("motion_state") or "").strip().lower() != "stable"
            or snapshot.get("geometry_safe") is not True
        ):
            return False
        self._clear_lease(runtime)
        return True

    async def _reconcile_stale_command_ownership(
        self,
        profile: AttentionProfile,
        runtime: _DeviceRuntime,
        *,
        now: float,
    ) -> None:
        try:
            snapshot = await self.services.call(
                "cameras.control.snapshot",
                camera_id=profile.camera_id,
                source_id=profile.source_id,
                ptz_device_id=profile.ptz_device_id,
            )
        except Exception:
            _LOGGER.debug(
                "PTZ Attention stale command reconciliation failed for profile=%s",
                profile.id,
                exc_info=True,
            )
            await self._fault(profile, runtime, "command_ownership_lost")
            return
        if isinstance(snapshot, dict) and self._snapshot_confirms_other_owner(
            runtime,
            snapshot,
        ):
            await self._enter_manual_override(
                profile,
                runtime,
                "lease_lost_during_command",
                now=now,
            )
            return
        await self._fault(profile, runtime, "command_ownership_lost")

    def _mark_recovery_required(self, runtime: _DeviceRuntime, *, reason: str) -> None:
        self.store.mark_recovery_required(
            runtime.ptz_device_id,
            reason=reason,
            now=self._clock(),
        )
        runtime.recovery_required = True

    @staticmethod
    def _position_may_require_recovery(
        runtime: _DeviceRuntime,
        *,
        profile: AttentionProfile | None,
    ) -> bool:
        if runtime.recovery_required:
            return True
        if runtime.optical_visit is not None:
            return bool(runtime.optical_visit.reservations)
        if profile is not None and effective_mode(profile) not in {"live_preset", "live_panorama"}:
            return False
        return bool(
            runtime.session_id or runtime.state in {"ACQUIRING", "FOLLOWING", "FOCUSED", "GRACE", "RETURNING"}
        )

    @staticmethod
    def _validate_command_receipt(
        runtime: _DeviceRuntime,
        response: Any,
        command_id: str,
    ) -> None:
        if not isinstance(response, dict):
            raise RuntimeError("invalid command response")
        if response.get("ok") is not True or response.get("accepted") is not True:
            reason = str(response.get("error") or response.get("reason") or "command rejected")
            raise RuntimeError(reason)
        if str(response.get("ptz_device_id") or "") != runtime.ptz_device_id:
            raise RuntimeError("command response device mismatch")
        if str(response.get("lease_id") or "") != runtime.lease_id:
            raise RuntimeError("command response lease mismatch")
        if response.get("fence") is None or str(response.get("fence")) != str(runtime.fence):
            raise RuntimeError("command response fence mismatch")
        if str(response.get("command_id") or "") != command_id:
            raise RuntimeError("command response id mismatch")
        if response.get("stale_after_execution") is not False:
            raise _CommandOwnershipStaleError("command ownership expired during execution")

    @classmethod
    def _validate_submit_receipt(
        cls,
        profile: AttentionProfile,
        runtime: _DeviceRuntime,
        response: Any,
    ) -> None:
        if runtime.ptz_device_id != profile.ptz_device_id:
            raise RuntimeError("runtime device does not match profile")
        cls._validate_command_receipt(runtime, response, runtime.command_id)

    @staticmethod
    def _snapshot_owns_lease(runtime: _DeviceRuntime, snapshot: dict[str, Any]) -> bool:
        if str(snapshot.get("ptz_device_id") or "") != runtime.ptz_device_id:
            return False
        active = snapshot.get("active_lease")
        if not isinstance(active, dict) or runtime.fence is None or not runtime.lease_id:
            return False
        lease_id = str(active.get("lease_id") or "")
        fence = active.get("fence")
        return bool(
            lease_id
            and fence is not None
            and lease_id == runtime.lease_id
            and str(fence) == str(runtime.fence)
        )

    @staticmethod
    def _snapshot_confirms_not_owned(runtime: _DeviceRuntime, snapshot: dict[str, Any]) -> bool:
        if str(snapshot.get("ptz_device_id") or "") != runtime.ptz_device_id:
            return False
        active = snapshot.get("active_lease")
        if active is None:
            return True
        if not isinstance(active, dict):
            return False
        lease_id = str(active.get("lease_id") or "")
        fence = active.get("fence")
        if not lease_id or fence is None:
            return False
        return lease_id != runtime.lease_id or str(fence) != str(runtime.fence)

    @staticmethod
    def _snapshot_confirms_other_owner(
        runtime: _DeviceRuntime,
        snapshot: dict[str, Any],
    ) -> bool:
        if str(snapshot.get("ptz_device_id") or "") != runtime.ptz_device_id:
            return False
        active = snapshot.get("active_lease")
        if not isinstance(active, dict):
            return False
        lease_id = str(active.get("lease_id") or "")
        fence = active.get("fence")
        return bool(
            lease_id
            and fence is not None
            and (lease_id != runtime.lease_id or str(fence) != str(runtime.fence))
        )

    @staticmethod
    def _preemption_reason(profile: AttentionProfile, runtime: _DeviceRuntime,
                           active: _TrackedEvent | None, candidate: _TrackedEvent | None, now: float) -> str | None:
        if active is None or candidate is None or candidate.intent.key == active.intent.key:
            return None
        if candidate.intent.priority > active.intent.priority:
            return "higher_priority"
        if (profile.equal_priority_policy == "newest_confirmed"
                and candidate.intent.priority == active.intent.priority
                and candidate.interest_started_monotonic > active.interest_started_monotonic
                and now - candidate.opened_monotonic >= profile.candidate_confirm_seconds):
            return "newer_equal_priority"
        return None

    @staticmethod
    def _remaining_hold(profile: AttentionProfile, intent: AttentionIntent) -> float:
        hold = (intent.hold_after_close_seconds if intent.hold_after_close_seconds is not None else
            profile.border_grace_seconds if intent.close_cause == "border" else
            profile.interior_grace_seconds if intent.close_cause == "interior" else profile.close_grace_seconds)
        return max(0., hold - intent.unobserved_seconds)

    @staticmethod
    def _fixed_interest_deadline(profile: AttentionProfile, tracked: _TrackedEvent) -> float:
        remaining = PtzAttentionController._remaining_hold(profile, tracked.intent)
        if tracked.closed_monotonic is not None:
            return max(tracked.closed_monotonic + remaining, tracked.observation_hold_until or -math.inf)
        return tracked.last_seen_monotonic + max(profile.stale_timeout_seconds, remaining)

    @staticmethod
    def _continuation_deadline(profile: AttentionProfile, tracked: _TrackedEvent) -> float:
        if not profile.follow_view_updates or not tracked.intent.target_member_event_id:
            return math.inf
        deadline = tracked.interest_started_monotonic + profile.max_focus_seconds
        if tracked.qualification_closed_monotonic is None:
            return deadline
        hold = (tracked.intent.hold_after_close_seconds if tracked.intent.hold_after_close_seconds is not None
                else profile.close_grace_seconds)
        return min(tracked.qualification_closed_monotonic + hold, deadline)

    @staticmethod
    def _observation_timeout(profile: AttentionProfile) -> float:
        if profile.requires_round_trip:
            return min(profile.stale_timeout_seconds, routes.MAX_FRAME_AGE)
        return (min(profile.stale_timeout_seconds, profile.follow_observation_timeout_seconds)
                if profile.follow_view_updates and effective_mode(profile) == "live_panorama"
                else profile.stale_timeout_seconds)

    def _best_event(self, runtime: _DeviceRuntime, profile: AttentionProfile, now: float,
                    *, target_key: str = "", accepted_event: _TrackedEvent | None = None) -> _TrackedEvent | None:
        # Moving-state arbitration runs before the idle-state expiry sweep.
        timeout = self._observation_timeout(profile)
        candidates = [
            item
            for item in runtime.events.values()
            if (item.open or (item is accepted_event and item.observation_hold_until is not None
                              and now < item.observation_hold_until))
            and now < self._continuation_deadline(profile, item)
            and (not profile.event_focus or event_focus.expiry(item.intent) > self._clock())
            and item.resolved is not None
            and not item.following_invalid_reason
            and 0 <= now - item.last_seen_monotonic < (
                profile.stale_timeout_seconds if item is accepted_event else timeout)
            and (not target_key or item.resolved.target_key == target_key)
        ]
        if not candidates:
            return None
        if profile.equal_priority_policy == "newest_confirmed":
            priority = max(item.intent.priority for item in candidates)
            candidates = [item for item in candidates if item.intent.priority == priority]
            confirmed = [item for item in candidates if now - item.opened_monotonic >= profile.candidate_confirm_seconds]
            # An arriving stream of new candidates must not starve a confirmed interest.
            return min(confirmed or candidates, key=lambda item: (-item.interest_started_monotonic, item.intent.key))
        return min(
            candidates,
            key=lambda item: (
                -item.intent.priority,
                bool(profile.optical_point and item.intent.key != (runtime.active_key or runtime.candidate_key)),
                item.opened_monotonic,
                item.intent.key,
            ),
        )

    def _runtime_for(self, profile: AttentionProfile) -> _DeviceRuntime:
        runtime = self._devices.get(profile.ptz_device_id)
        if runtime is None:
            recovery_required = bool(
                effective_mode(profile) in {"live_preset", "live_panorama"}
                and self.store.is_recovery_required(profile.ptz_device_id)
            )
            state: ControllerState = (
                "FAULT"
                if recovery_required
                else "MANUAL_OVERRIDE"
                if profile.mode == "paused"
                else "IDLE"
            )
            runtime = _DeviceRuntime(
                ptz_device_id=profile.ptz_device_id,
                profile_id=profile.id,
                state=state,
                state_since=self._clock(),
                fault=_RECOVERY_FAULT if recovery_required else "",
                recovery_required=recovery_required,
                campaign_deadline_monotonic=(self._monotonic_clock() + max(0.0, profile.campaign_ends_at - self._clock())
                    if profile.campaign_ends_at is not None else None),
            )
            self._devices[profile.ptz_device_id] = runtime
            if recovery_required:
                self._record(
                    profile,
                    runtime,
                    action="recovery_required",
                    reason=_RECOVERY_FAULT,
                )
        runtime.profile_id = profile.id
        return runtime

    def _lock_for(self, ptz_device_id: str) -> asyncio.Lock:
        return self._locks.setdefault(ptz_device_id, asyncio.Lock())

    def _set_state(
        self,
        runtime: _DeviceRuntime,
        state: ControllerState,
        _duration_now: float,
    ) -> None:
        if state not in {"ACQUIRING", "FOLLOWING", "FOCUSED"}:
            runtime.target_image = None
        if runtime.state != state:
            runtime.state = state
            runtime.state_since = self._clock()

    @staticmethod
    def _public_deadline(
        deadline_monotonic: float | None,
        *,
        monotonic_now: float,
        wall_now: float,
    ) -> float | None:
        if deadline_monotonic is None:
            return None
        return wall_now + max(0.0, deadline_monotonic - monotonic_now)

    def _set_cooldown(
        self,
        runtime: _DeviceRuntime,
        *,
        now: float,
        seconds: float,
    ) -> None:
        runtime.cooldown_deadline_monotonic = now + seconds

    def _renew_deadline(
        self,
        *,
        now_monotonic: float,
        expires_at_epoch: float,
        lease_ttl_seconds: float,
    ) -> float:
        remaining_seconds = max(0.0, expires_at_epoch - self._clock())
        delay_seconds = max(
            0.0,
            min(lease_ttl_seconds / 2.0, remaining_seconds - 0.5),
        )
        return now_monotonic + delay_seconds

    @staticmethod
    def _trim_movements(runtime: _DeviceRuntime, now: float) -> None:
        while runtime.movement_times and runtime.movement_times[0] <= now - 60.0:
            runtime.movement_times.popleft()

    @staticmethod
    def _clear_command(runtime: _DeviceRuntime) -> None:
        runtime.optical_visit = None
        runtime.focus_history.reacquire_until = 0.
        runtime.retargeting = False
        if runtime.navigation_task is not None:
            runtime.navigation_task.cancel()
            runtime.navigation_task = None
        runtime.navigation_progress = None
        runtime.command_id = ""
        runtime.command_event_key = ""
        runtime.command_preset = ""
        runtime.command_target_key = ""
        runtime.command_started_monotonic = None
        runtime.motion_epoch = None
        runtime.settle_deadline = 0.0
        runtime.manual_return_deadline_monotonic = None

    @staticmethod
    def _clear_lease(runtime: _DeviceRuntime) -> None:
        runtime.lease_id = ""
        runtime.fence = None
        runtime.lease_expires_at = 0.0
        runtime.next_renew_at = 0.0

    @staticmethod
    def _prune_events(
        runtime: _DeviceRuntime,
        *,
        now: float,
        stale_timeout: float,
    ) -> None:
        retention = max(60.0, float(stale_timeout) * 2.0)
        removable = sorted(
            (
                item
                for item in runtime.events.values()
                if not item.open
                and item.intent.key not in {runtime.active_key, runtime.candidate_key}
            ),
            key=lambda item: item.closed_monotonic or item.last_seen_monotonic,
        )
        for item in removable:
            if (
                len(runtime.events) < _MAX_EVENTS_PER_DEVICE
                and (item.closed_monotonic or now) > now - retention
            ):
                break
            runtime.events.pop(item.intent.key, None)

    def _start_session(
        self, profile: AttentionProfile, runtime: _DeviceRuntime, target: ResolvedTarget,
        *, tracked: _TrackedEvent | None = None,
    ) -> None:
        now = self._monotonic_clock()
        mode = effective_mode(profile)
        details = {"mode": mode, "source_id": profile.source_id, "clock_scope": self._clock_scope,
                   "timing_clock": "controller_monotonic", "arrival_verified": False, "return_verified": False,
                   "campaign_ends_at": profile.campaign_ends_at,
                   "candidate_confirm_seconds": profile.candidate_confirm_seconds}
        if target.panorama is not None:
            details["panorama"] = target.panorama.model_dump(mode="json")
        if target.route or target.optical_point:
            details.update(optical_point.details(target) if target.optical_point else target.route.model_dump())
            if tracked is not None:
                if tracked.intent.subject_category == "car":
                    details["occupancy_id"] = tracked.intent.occupancy_id
                if tracked.intent.original_capture:
                    details["occurrence_reference"] = tracked.intent.original_capture.reference.model_dump(mode="json")
        if mode != "shadow":
            details["initial_command_id"] = runtime.command_id
        if tracked is not None:
            details["initial_event_at"] = tracked.intent.event_at
            details["initial_received_at"] = tracked.intent.received_at
            details["initial_capture_evidence"] = tracked.intent.capture_evidence
            if tracked.candidate_received_monotonic is not None:
                details["candidate_before_session_ms"] = max(0.0, now - tracked.candidate_received_monotonic) * 1000
        runtime.session_id = self.store.start_session(
            ptz_device_id=profile.ptz_device_id, profile_id=profile.id,
            event_key=tracked.intent.key if tracked is not None else "__return_home__",
            preset_token=target.preset_token, priority=tracked.intent.priority if tracked is not None else 0,
            # An optical visit arms recovery atomically with its first reservation, before dispatch.
            recovery_on_restart=mode != "shadow" and not target.optical_point, details=details, now=self._clock(),
        )
        runtime.session_started_monotonic = now

    def _end_session(self, runtime: _DeviceRuntime, *, outcome: str) -> None:
        if runtime.session_id:
            details = {"state_before_close": runtime.state, "recovery_required": runtime.recovery_required}
            if runtime.session_started_monotonic is not None:
                details["session_elapsed_ms"] = max(0.0,
                    self._monotonic_clock() - runtime.session_started_monotonic) * 1000
            self.store.end_session(runtime.session_id, outcome=outcome, details=details, now=self._clock())
            runtime.session_id = ""
            runtime.session_started_monotonic = None

    def _record_missing_profile(self, intent: AttentionIntent) -> None:
        record = self.store.record_decision(
            ptz_device_id=intent.ptz_device_id,
            profile_id=intent.profile_id,
            state="FAULT",
            action="intent_rejected",
            reason="profile_not_found",
            event_key=intent.key,
            pipeline_name=intent.pipeline_name,
            priority=intent.priority,
            details={"event_type": intent.event_type},
            now=self._clock(),
        )
        self.events.publish({"type": "decision", "decision": record.public_payload()})

    def _record(
        self,
        profile: AttentionProfile,
        runtime: _DeviceRuntime | None,
        *,
        action: str,
        reason: str,
        state: ControllerState | None = None,
        intent: AttentionIntent | None = None,
        preset_token: str = "",
        details: dict[str, Any] | None = None,
    ) -> None:
        payload = dict(details or {})
        if profile.event_focus:
            payload["event_focus"] = True
            if intent and intent.original_capture:
                payload["occurrence_id"] = intent.original_capture.reference.occurrence_id
        if runtime is not None and runtime.session_id and action in {
            "move_submitted", "focus_acquired", "shadow_focus", "return_home_submitted",
        }:
            payload.setdefault("session_id", runtime.session_id)
        tracked = runtime.events.get(intent.key) if runtime is not None and intent is not None else None
        if tracked is not None and tracked.candidate_received_monotonic is not None:
            # UPDATE and candidate reconfirmation must not erase time already spent waiting.
            payload.setdefault("candidate_elapsed_ms", max(0.0,
                self._monotonic_clock() - tracked.candidate_received_monotonic) * 1000)
            payload.setdefault("candidate_confirm_seconds", profile.candidate_confirm_seconds)
            payload.setdefault("timing_clock", "controller_monotonic")
            if action == "focus_acquired":
                payload.setdefault("candidate_to_arrival_ms", payload["candidate_elapsed_ms"])
        if (runtime is not None and runtime.command_started_monotonic is not None
                and (action in {"fault", "return_home_submitted"}
                     or (intent is not None and runtime.command_event_key == intent.key))):
            payload.setdefault("command_id", runtime.command_id)
            payload.setdefault("command_event_key", runtime.command_event_key)
            payload.setdefault("command_elapsed_ms", max(0.0,
                self._monotonic_clock() - runtime.command_started_monotonic) * 1000)
            payload.setdefault("timing_clock", "controller_monotonic")
        if profile.panorama_element_id:
            payload.pop("view_id", None)
            if reason in {"same_preset", "same_preset_event_remains", "higher_priority_same_preset"}:
                reason = "same_target"
            if tracked is not None and tracked.resolved is not None and tracked.resolved.panorama is not None:
                payload.setdefault("target", tracked.resolved.panorama.model_dump(mode="json"))
        if intent is not None:
            if profile.optical_point and intent.target and intent.target.optical_observation:
                payload.pop("view_id", None)
                if tracked and tracked.resolved and tracked.resolved.optical_point:
                    for key, value in optical_point.details(tracked.resolved).items():
                        payload.setdefault(key, value)
                for key, value in intent.target.optical_observation.model_dump().items():
                    payload.setdefault(key, value)
            payload.setdefault("event_type", intent.event_type)
            if intent.target_member_event_id:
                payload.setdefault("target_member_event_id", intent.target_member_event_id)
            if tracked is not None and tracked.qualification_closed_monotonic is not None:
                payload.setdefault("qualification_closed", True)
                payload.setdefault("continuation_seconds_remaining", max(0.,
                    self._continuation_deadline(profile, tracked) - self._monotonic_clock()))
            if intent.event_evidence:
                payload.setdefault("event_evidence", deepcopy(intent.event_evidence))
            if intent.group_member_event_ids is not None:
                payload.setdefault("group_member_event_ids", list(intent.group_member_event_ids))
            if intent.group_framing is not None:
                payload.setdefault("estimated_group_framing", group_framing_status(intent.group_framing, self._clock()))
            if intent.framing_observation is not None:
                payload.setdefault("observed_framing", framing_status(intent.framing_observation, profile, self._clock(),
                    continuity=tracked.framing_continuity if tracked and tracked.intent.framing_observation == intent.framing_observation else None))
            if intent.target is not None:
                payload.setdefault("requested_target", intent.target.service_payload())
            payload.setdefault("event_at", intent.event_at)
            payload.setdefault("received_at", intent.received_at)
            payload.setdefault("event_to_decision_ms", max(0.0, self._clock() - intent.event_at) * 1000)
            payload.setdefault("controller_to_decision_ms", max(0.0, self._clock() - intent.received_at) * 1000)
        if payload.get("timing_clock") == "controller_monotonic":
            payload.setdefault("clock_scope", self._clock_scope)
        record = self.store.record_decision(
            ptz_device_id=profile.ptz_device_id,
            profile_id=profile.id,
            state=state or (runtime.state if runtime is not None else "IDLE"),
            action=action,
            reason=reason,
            event_key=intent.key if intent is not None else "",
            pipeline_name=intent.pipeline_name if intent is not None else "",
            priority=intent.priority if intent is not None else 0,
            preset_token=preset_token,
            details=payload,
            now=self._clock(),
        )
        if action == "focus_acquired" and runtime is not None and runtime.session_id:
            self.store.update_session(runtime.session_id, details={
                "arrival_verified": True, "arrival_decision_id": record.id,
                **{key: payload[key] for key in ("command_to_arrival_ms", "candidate_to_arrival_ms",
                    "arrival_source_id", "arrival_evidence") if key in payload},
            })
        self.events.publish({"type": "decision", "decision": record.public_payload()})

    def _require_profile(self, profile_id: str) -> AttentionProfile:
        profile = self.store.get_profile(profile_id)
        if profile is None:
            raise ProfileNotFoundError(profile_id)
        return profile
