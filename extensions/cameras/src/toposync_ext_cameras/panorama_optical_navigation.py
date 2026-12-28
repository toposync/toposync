"""One fixed panoramic point and its verified return on an already pinned reference."""

from __future__ import annotations

import asyncio
import math
import time
from contextlib import AbstractAsyncContextManager, asynccontextmanager, nullcontext
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

import numpy as np

from .panorama_capture import CONTROL_REST_STATES, PanoramaCaptureError, _return_optics_match, require_motion_automation
from .panorama_navigation import (
    MAXIMUM_LIVE_CENTER_ERROR_PIXELS, MAXIMUM_NAVIGATION_COMMANDS, MAXIMUM_RESPONSE_VIEW_CHANGE_DEGREES,
    MAXIMUM_RESPONSE_RATIO, MINIMUM_QUALIFIED_RESPONSE_PIXELS,
    VisualNavigator,
    _arrival_stop_is_current, acquire_navigation_control, aim_fixed_point, navigation_response_observations,
    observe_stopped_reference, plan_native_approach,
)
from .panorama_optical_geometry import MAXIMUM_PAIR_AGE_SECONDS, REPETITIONS
from .panorama_scan import ATTEMPT_SECONDS, _Scan
from .panorama_views import ViewReference
from .panorama_zoom import _MAXIMUM_SAMPLE_GAP_SECONDS
from .processing.panorama_localization import ANALYSIS_WIDTH, frame_identity
from .processing.panorama_mapping import _rotation_basis, ray_to_image_pixel


IDLE_POLL_SECONDS = .25


class PresetDispatchBlocked(PanoramaCaptureError):
    """The synchronous transport guard vetoed the preset before any send."""


def stopped_epoch(snapshot, lease):
    """Accept a motion epoch only for the same fenced, stationary controller."""
    active = snapshot.get("active_lease") or {}
    if not lease or not all(lease.get(k) and active.get(k) == lease[k] for k in ("lease_id", "fence")):
        raise PanoramaCaptureError("control_lost")
    epoch = snapshot.get("motion_epoch")
    if (snapshot.get("transport_binding_current") is not True or type(epoch) is not int
            or snapshot.get("state") not in CONTROL_REST_STATES):
        raise PanoramaCaptureError("stop_unconfirmed")
    if snapshot.get("motion_state") == "stable" and snapshot.get("geometry_safe") is True:
        return epoch
    return None


async def _idle_epoch(camera, check_control, *, settling=False, guard_epoch=None):
    """Read a fenced stable position without submitting a Stop or advancing the epoch."""
    lease = camera.lease
    # Acquisition can wait for the device. Before leaving a verified guard
    # a single status timeout may also be followed by fresh IDLE observations.
    # All other checks (including in-flight checks) remain single reads.
    initial_epoch = guard_epoch
    attempts = 10 if settling or guard_epoch is not None else 1
    for attempt in range(attempts):
        check_control()
        snapshot = await camera.services.call(
            "cameras.control.snapshot", camera_id=camera.camera_id, source_id=camera.source_id,
            # During preparation the controller already fences the lease and
            # expires stale samples. Do not queue a second poll per lens.
            # Acquisition, retries and the final departure still refresh.
            refresh_physical=settling or guard_epoch is None or attempt > 0, include_readiness=False,
        )
        check_control()
        epoch = stopped_epoch(snapshot, lease)
        if initial_epoch is None:
            initial_epoch = snapshot["motion_epoch"]
        if initial_epoch != snapshot["motion_epoch"]:
            raise PanoramaCaptureError("visual_origin_changed")
        if epoch is not None:
            return epoch
        if (snapshot.get("motion_state") not in {"settling", "unknown"}
                or snapshot.get("move_status") == "MOVING" or attempt + 1 >= attempts):
            break
        if guard_epoch is not None:
            read = snapshot.get("last_physical_read") or {}
            if snapshot["motion_state"] == "unknown":
                if attempt or read.get("outcome") != "timeout":
                    break
            elif snapshot.get("move_status") != "IDLE" or read.get("outcome") != "observed":
                break
        await asyncio.sleep(IDLE_POLL_SECONDS)
    raise PanoramaCaptureError("stop_unconfirmed")


def _at_center(ray, rotation, lens):
    pixel = ray_to_image_pixel(ray, lens, rotation_matrix=rotation)
    center = np.array([lens["cx"], lens["cy"]])
    return pixel is not None and (
        np.linalg.norm(pixel - center) * ANALYSIS_WIDTH / lens["width"] <= MAXIMUM_LIVE_CENTER_ERROR_PIXELS
    )


def _read_axis(navigator, axis, entry):
    """Rebuild only empirically observed directions, never a transient pulse envelope."""
    rotation = np.asarray(entry["rotation_matrix"], dtype=float)
    _rotation_basis(rotation)
    navigator.response_rotations[axis] = rotation.copy()
    for direction in (-1, 1):
        duration, delta = entry[str(direction)]
        if (type(duration) not in (float, int) or not 0 < duration <= 2
                or len(delta) != 2 or not all(type(x) in (float, int) and math.isfinite(x)
                                             and abs(x) < math.pi / 2 for x in delta)):
            raise ValueError("Invalid directional response")
        key = (axis, direction)
        navigator.direction_responses[key] = (duration, np.asarray(delta))
        navigator.direction_response_samples[key] = 1
    positive_duration, positive_delta = navigator.direction_responses[(axis, 1)]
    navigator.response[axis] = positive_delta / positive_duration
    if not navigator._bidirectional_response_qualified(axis):
        raise ValueError("Unqualified direction")


def _unit(ray) -> list[float]:
    try:
        return VisualNavigator._reference_target(ray).tolist()
    except (ValueError, TypeError, OverflowError):
        raise PanoramaCaptureError("visual_target_unreachable") from None


def _snapshot(frame: dict) -> dict:
    # Capture buffers can be recycled while the caller waits for the other lens.
    return {**frame, "image": frame["image"].copy(), "capture_evidence": deepcopy(frame["capture_evidence"])}


def _identity(frame: dict):
    identity = frame_identity(frame.get("capture_evidence"))
    if identity is None:
        raise PanoramaCaptureError("frame_identity_unverified")
    return identity


def _measured_commands(navigator: VisualNavigator) -> dict:
    """Keep only the most recently learned direction if that very pulse is proven."""
    caps = navigator.scanner.capabilities
    kind = ("continuous_move" if caps.get("velocity_supported") else
            "relative_move" if caps.get("relative_supported") else "absolute_move")
    verified = {item["command_id"] for item in navigation_response_observations(
        navigator.trace, now=time.monotonic(), command_kind=kind,
    )}
    commands = {}
    for step in navigator.trace:
        if step.get("response_qualified") is True:
            key = step["axis"], 1 if step["amount"] > 0 else -1
            identifier = (step.get("movement_observation", {}).get("command_receipt") or {}).get("command_id")
            commands[key] = identifier if identifier in verified else None
    return commands


def _response_consistent(step: dict) -> bool:
    """Never correct from a conflicting physical response or a lost visual anchor."""
    if step.get("motion_feedback_stop") not in {
        None, "visual_feedback_target_reached", "visual_feedback_velocity_updated",
    }:
        return False
    expected = step.get("planning_response")
    if expected is None or step.get("response_qualified") is not True:
        return True
    measured = step["response"]
    # Opposite directions can have different gains. Compare rates only
    # against samples collected in the same direction when loading a model.
    return np.dot(measured, expected) > 0


def _observed_motion(steps, displacement=0.) -> bool:
    return any(
        step.get("state") == "observed" and not step.get("stationary_verified")
        and (step.get("movement_observation") or {}).get("command_outcome") == "accepted"
        and (step.get("response_pixel_delta", 0) >= MINIMUM_QUALIFIED_RESPONSE_PIXELS
             or (displacement or 0) > MAXIMUM_LIVE_CENTER_ERROR_PIXELS)
        for step in steps
    )


def _short_return(steps, measurement) -> bool:
    """Only extend a measured approach on the same side of the guard."""
    last = steps[-1]
    axis = last["axis"]
    if (last.get("kind") != "correction" or last.get("response_qualified") is not True
            or not _observed_motion([last]) or not all(_response_consistent(step) for step in steps)
            or any(step.get("bounded_overshoot_recovery")
                   or (step["axis"] == axis and step["amount"] * last["amount"] <= 0) for step in steps)):
        return False
    index = 0 if axis == "pan" else 1
    before = last["before_error_radians"][index]
    after = last["observed_error_radians"][index]
    return (0 < before * after < before * before
            and after * measurement["error_pixels"][index] > 0)


@dataclass(frozen=True)
class ReturnReference:
    """Detached images and response evidence, never a running scanner or camera lease."""

    guard: dict
    guard_ray: tuple
    endpoint: dict
    target: tuple
    stop: dict
    samples: list[dict] | None
    preset_return: bool = False


@dataclass(frozen=True)
class _PresetPlan:
    reference: dict
    digest: str
    target: tuple[float, ...]
    recall: Callable[[VisualNavigator, dict], Awaitable[dict]]


class OpticalNavigation:
    """The caller owns the reference lock, cancellation, reservation ledger and zoom."""

    def __init__(
        self, navigator: VisualNavigator, *, check_control: Callable[[], None],
        reserve: Callable[[str], dict | None], revalidate: Callable[[], None],
        before_departure: Callable[[], Awaitable[None]] | None = None,
        job_id: str = "", automatic: bool = False, guard_epoch: int | None = None,
        deferred_pulse_preparation: bool = False,
    ):
        self.navigator = navigator
        self.scanner = navigator.scanner
        self.camera = self.scanner.camera
        self._check_control = check_control
        self._reserve = reserve
        self._revalidate = revalidate
        self._before_departure = before_departure
        self._job_id = job_id
        self._automatic = automatic
        self._live_target = None
        self.guard_epoch = guard_epoch
        self._deferred_pulse_preparation = deferred_pulse_preparation
        self._model = None
        self._qualified_target = None
        self._leg = None
        self._endpoint = None
        self._short_departure = False
        self._outbound_response = None
        self._guard_preset = None
        self._preset_plan = None
        self._required_preset = None
        self._refinement = None
        self._preset_command = None
        self.movement_observed = False
        self._arrived = False
        self._returned = False
        self._preset_return_only = False
        self.guard_frame = None
        self.guard_ray = None
        self._target = None
        self._guard_rotation = None
        self._target_rotation = None

    @property
    def response_binding(self) -> str:
        from .panorama import _digest

        caps = self.scanner.capabilities
        return _digest({
            "model": self.navigator.localizer.model_digest, "lens": self.navigator.localizer.lens,
            **{name: caps.get(name) for name in (
                "source_identity", "axes", "velocity_supported", "relative_supported", "absolute_supported",
                "defaults", "limits", "spaces",
            )},
        })

    def export_response(self) -> dict | None:
        """A trial sample. The caller still has to prove the zoom return before saving it."""
        if (not self._returned or not self._arrived or self._model is not None
                or self._automatic or not self._job_id):
            return None
        if self._preset_plan:
            return self._outbound_response
        return self._outbound_response or self._pulse_response()

    def _sample(self):
        return {
            "version": 1, "binding": self.response_binding, "job_id": self._job_id,
            "frame": list(_identity(self.guard_frame)), "guard_ray": list(self.guard_ray),
            "target_ray": list(self._target), "guard_rotation": self._guard_rotation.tolist(),
            "target_rotation": self._target_rotation.tolist(),
        }

    def _pulse_response(self):
        nav = self.navigator
        commands = _measured_commands(nav)
        axes = {}
        for axis in ("pan", "tilt"):
            if not nav._bidirectional_response_qualified(axis) or not all(
                commands.get((axis, direction)) for direction in (-1, 1)
            ):
                continue
            entry = {"rotation_matrix": nav.response_rotations[axis].tolist(),
                     "commands": [commands[(axis, direction)] for direction in (-1, 1)]}
            for direction in (-1, 1):
                duration, delta = nav.direction_responses[(axis, direction)]
                entry[str(direction)] = [float(duration), delta.tolist()]
            axes[axis] = entry
        if not axes:
            return None
        return dict(self._sample(), axes=axes)

    def use_response(self, samples: list[dict], *, qualified_target=None) -> bool:
        """Accept three independent observations from one qualified marker, atomically."""
        if self._leg is not None or self._model is not None:
            return False
        return self._load_response(samples, qualified_target)

    def prepare_refinement(self, samples):
        """Borrow only an independently measured pulse response for this preset trip."""
        if (not self._required_preset or self._leg is not None or self._refinement is not None
                or self._qualified_target is None or not self.scanner.capabilities.get("velocity_supported")):
            return False
        return self._load_response(samples, self._qualified_target, refinement=True)

    def _load_response(self, samples, qualified_target, *, refinement=False):
        if not isinstance(samples, list) or len(samples) != REPETITIONS:
            return False
        lens = self.navigator.localizer.lens
        trials = []
        commands = set()
        try:
            target = _unit(qualified_target) if qualified_target is not None else None
            preset = samples[0].get("preset_digest")
            if refinement:
                if preset is not None:
                    return False
                for current in self._model:
                    commands.add(current["preset_command"])
                    if any(sample["job_id"] == current["job_id"] or sample["frame"] == current["frame"]
                           for sample in samples):
                        return False
                if any(not _at_center(self.guard_ray, sample["guard_rotation"], lens) for sample in samples):
                    return False
            if (len({s["job_id"] for s in samples}) != REPETITIONS
                    or len({tuple(s["frame"]) for s in samples}) != REPETITIONS):
                return False
            for sample in samples:
                instance, generation, sequence = sample["frame"]
                if (frame_identity(dict(capture_instance=instance, generation=generation, sequence=sequence)) is None
                        or not isinstance(sample["job_id"], str) or not sample["job_id"]
                        or type(sample["version"]) is not int or sample["version"] != 1
                        or sample["binding"] != self.response_binding):
                    return False
                for name in ("guard", "target"):
                    rotation = sample[name + "_rotation"]
                    _rotation_basis(rotation)
                    if not all(_at_center(_unit(other[name + "_ray"]), rotation, lens) for other in samples):
                        return False
                # The service qualifies the tested interval. A nearby mark
                # cannot extend the navigator's own angular response envelope.
                if target is not None and np.dot(target, sample["target_ray"]) < np.cos(
                    np.radians(MAXIMUM_RESPONSE_VIEW_CHANGE_DEGREES)
                ):
                    return False
                if sample.get("preset_digest") != preset:
                    return False
                if preset is not None:
                    command = sample["preset_command"]
                    if (not isinstance(preset, str) or len(preset) != 64 or "axes" in sample
                            or not isinstance(command, str) or not command or command in commands):
                        return False
                    commands.add(command)
                    continue
                trial = VisualNavigator(self.scanner, self.navigator.localizer)
                for axis, entry in sample["axes"].items():
                    if axis not in ("pan", "tilt") or not self.scanner.capabilities["axes"].get(axis):
                        return False
                    if not isinstance(entry["commands"], list) or len(entry["commands"]) != 2:
                        return False
                    for identifier in entry["commands"]:
                        if not isinstance(identifier, str) or not identifier or identifier in commands:
                            return False
                        commands.add(identifier)
                    _read_axis(trial, axis, entry)
                trials.append(trial)
            if preset is not None:
                self._required_preset = preset
                self._model = deepcopy(samples)
                self._qualified_target = target
                return True
            axes = set.intersection(*(set(trial.response) for trial in trials))
            if not axes:
                return False
            selected = VisualNavigator(self.scanner, self.navigator.localizer)
            for axis in axes:
                rates = [trial.response[axis] for trial in trials]
                middle = sorted(range(REPETITIONS), key=lambda i: np.linalg.norm(rates[i]))[REPETITIONS // 2]
                for trial in trials:
                    trial.response[axis] = rates[middle]
                    if not trial._bidirectional_response_qualified(axis):
                        return False
                for direction in (-1, 1):
                    observed = [trial.direction_responses[(axis, direction)] for trial in trials]
                    gains = [np.linalg.norm(delta) / duration for duration, delta in observed]
                    if max(gains) > MAXIMUM_RESPONSE_RATIO * min(gains):
                        return False
                _read_axis(selected, axis, samples[middle]["axes"][axis])
        except (IndexError, AttributeError, ValueError, KeyError, TypeError, OverflowError, PanoramaCaptureError):
            return False
        if refinement:
            self._refinement = selected, deepcopy(samples)
        else:
            self._install_response(selected)
            self._model = deepcopy(samples)
            self._qualified_target = target
        return True

    def _install_response(self, selected):
        for field in ("response", "response_rotations", "direction_responses", "direction_response_samples"):
            setattr(self.navigator, field, getattr(selected, field))

    @property
    def last_frame(self):
        return self.scanner.last_frame

    def _check(self):
        self.scanner._check()
        self._check_control()
        if self.guard_frame is not None and _identity(self.guard_frame)[:2] != _identity(self.last_frame)[:2]:
            raise PanoramaCaptureError("frame_identity_unverified")

    async def confirm_stopped(self, *, preparing_guard=False) -> None:
        """Recheck ownership and epoch after another lens has finished its observation."""
        self._check()
        if self.scanner.physical_state != "stopped":
            raise PanoramaCaptureError("stop_unconfirmed")
        if not self.navigator.commands and self.guard_epoch is not None:
            await _idle_epoch(self.camera, self._check_control, guard_epoch=self.guard_epoch,
                              settling=not preparing_guard)
        elif await self.camera.stop_receipt_is_current(self.scanner.last_stop_receipt) is not True:
            raise PanoramaCaptureError("stop_unconfirmed")
        self._check()

    async def _confirm_guard_frame(self):
        await self.confirm_stopped(preparing_guard=True)

    async def _verify(self, ray, *, after=None, commands=0):
        observed = await self.navigator.verify_stopped_view(ray, after=after)
        if not self.navigator.commands and self.guard_epoch is not None:
            await self.confirm_stopped(preparing_guard=True)
            try:
                self.navigator._check_stopped_frame()
            except PanoramaCaptureError as error:
                # A slow position read can age the initial image. Only before
                # dispatch, verify one newer frame against that stationary view
                # and recompute the measurement from its own capture evidence.
                if error.code != "panorama_frame_not_recent" or self._leg is not None:
                    raise
                self.scanner.last_frame = await self.navigator.refresh_fixed_point_frame(self.confirm_stopped)
                observed = await self.navigator.verify_stopped_view(ray, after=after)
                await self.confirm_stopped(preparing_guard=True)
                self.navigator._check_stopped_frame()
        elif not await _arrival_stop_is_current(self.scanner, self.camera, observed):
            raise PanoramaCaptureError("stop_unconfirmed")
        self._check()
        return {
            **observed, "commands": commands,
            "center_error_pixels": observed["measurement"]["center_error_pixels"],
            "stopped_at": self.last_frame["received_monotonic"],
        }

    async def prepare_guard(self, guard_ray=None) -> dict:
        if self.guard_frame is not None or self.navigator.commands:
            raise PanoramaCaptureError("visual_origin_already_set")
        await self.confirm_stopped(preparing_guard=True)
        # The reference window already joined the position read. Localize its
        # image after rechecking the fence. Departure still takes a fresh pose.
        located = await _observe_guard(self.navigator.locate(), self.camera, self._check_control, self.guard_epoch)
        if guard_ray is None:
            guard_ray = _rotation_basis(located["rotation_matrix"])[:, 2]
        ray = _unit(guard_ray)
        observed = await self._verify(ray)
        self.guard_ray = tuple(ray)
        return self._remember_guard(observed)

    async def renew_guard(self):
        """Renew the wide sample if the passive lens outlasted its first frame."""
        if self._leg is not None or self.navigator.commands or self.guard_frame is None:
            raise PanoramaCaptureError("visual_origin_changed")
        self.scanner.last_frame = await self.navigator.refresh_fixed_point_frame(self._confirm_guard_frame)
        return self._remember_guard(await self._verify(self.guard_ray))

    def _remember_guard(self, observed):
        self.guard_frame = _snapshot(self.last_frame)
        self._guard_rotation = np.asarray(observed["frame_geometry"]["rotation_matrix"]).copy()
        return observed

    async def _same_view(self, frame, ray=None):
        """A new owner or an uncommanded change of view invalidates this trip."""
        await self.confirm_stopped()
        if ray is not None:
            await self._verify(ray)
        reference = await asyncio.to_thread(ViewReference, frame["image"])
        alignment = await asyncio.to_thread(reference.compare, self.last_frame["image"])
        if not alignment.confirmed:
            raise PanoramaCaptureError("visual_origin_changed")
        self._check()

    def _dispatch(self):
        self._check()
        step = self.navigator.trace[-1]
        if not step.get("velocity_updates") and not (
            0 <= time.monotonic() - step["response_before"]["frame_received_monotonic"] <= 1
        ):
            raise PanoramaCaptureError("panorama_frame_not_recent")
        if self._leg == "outbound" and self.navigator.commands == 1:
            self._revalidate()

    def _reserve_pulse(self, *, continuation=None):
        self._check()
        step = self.scanner.checkpoint["navigation_step"]
        if not self.navigator.commands:
            origin = self._target if self._leg == "return" else self.guard_ray
            if not _at_center(origin, step["response_before"]["rotation_matrix"],
                              self.navigator.localizer.lens):
                raise PanoramaCaptureError("visual_origin_changed")
            if self._leg == "outbound":
                self._revalidate()
        elif self.navigator.trace[-1]["state"] not in {"observed", "pending"}:
            raise PanoramaCaptureError("movement_unconfirmed")
        elif not _response_consistent(self.navigator.trace[-1]):
            raise PanoramaCaptureError("visual_response_inconsistent")
        if continuation is not None and (
            step.get("kind") != "correction" or step["axis"] != continuation["axis"]
            or step["amount"] * continuation["amount"] <= 0
            or abs(step["amount"]) > abs(continuation["amount"])
        ):
            raise PanoramaCaptureError("visual_response_inconsistent")
        if (self._automatic and self._live_target is None) or self._model is not None or continuation is not None:
            if step.get("kind") != "correction" or not self.navigator._bidirectional_response_qualified(step["axis"]):
                raise PanoramaCaptureError("visual_response_unavailable")
        return self._reserve(self._leg)

    async def _confirm_departure(self):
        # Position readback can outlast the event freshness window. Validate
        # the original binding and subject on the prepared view, before aim.
        self._check()
        if self._before_departure is not None:
            await self._before_departure()
        self._check()
        self._revalidate()

    async def _prepare_pulses(self):
        if self._deferred_pulse_preparation:
            await self._confirm_guard_frame()
            await self.camera.prepare_continuous_move()
            await self._confirm_guard_frame()
            self._deferred_pulse_preparation = False

    async def _travel(self, leg, ray, *, magnification=1., continuation=None):
        navigator = self.navigator
        start = navigator.commands
        before = _identity(self.last_frame)
        navigator.command_reservation = lambda: self._reserve_pulse(continuation=continuation)
        navigator.fixed_point_guard = self._dispatch
        navigator.fixed_point_stop = self._confirm_guard_frame
        try:
            # Reserve one pixel on the more sensitive view for independent verification.
            limit = (MAXIMUM_LIVE_CENTER_ERROR_PIXELS - 1) / magnification
            await aim_fixed_point(navigator, ray, maximum_error_pixels=limit,
                                  prepared=self._confirm_departure if leg == "outbound" else None)
            commands = navigator.commands - start
            if not commands and leg == "outbound":
                raise PanoramaCaptureError("route_views_overlap")
            return await self._verify(ray, after=before if commands else None, commands=commands)
        finally:
            navigator.command_reservation = None
            navigator.fixed_point_guard = None
            navigator.fixed_point_stop = None

    def plan_live_point(self, target_ray):
        """Pin one event ray and allow the live panorama controller to measure the move."""
        if (not self._automatic or self._guard_preset is None or self._model is not None
                or self._live_target is not None or self._leg is not None or self._preset_plan):
            raise PanoramaCaptureError("visual_origin_unavailable")
        self._live_target = tuple(_unit(target_ray))

    def plan_preset(self, target_ray, references, recall):
        """Use the panorama planner with a matching lens and a verified return preset."""
        from .panorama import _digest

        if self._guard_preset is None or self._leg is not None or self._preset_plan is not None:
            raise PanoramaCaptureError("visual_origin_unavailable")
        if self._model and not self._required_preset:
            return
        target = _unit(target_ray)
        guard = self._guard_preset["destination"]
        optics = guard.get("optical_state")
        eligible = []
        for point in references:
            destination = point["destination"]
            if (destination.get("kind") == "preset" and destination.get("preserve_zoom") is True
                    and destination.get("preset_token") != guard.get("preset_token")
                    and isinstance(optics, dict) and "optical_validation" not in destination
                    and _return_optics_match(destination.get("optical_state"), optics)):
                eligible.append(point)
        diagnostic = dict(candidates=len(eligible), reason="no_compatible_preset")
        self.scanner.checkpoint["optical_preset_selection"] = diagnostic
        plan = plan_native_approach(self.navigator.localizer, {"rotation_matrix": self._guard_rotation},
                                    target, eligible, diagnostics=diagnostic)
        if plan:
            point, _, purpose = plan
            digest = _digest([self._guard_preset, point])
            diagnostic.update(point_id=point["id"], purpose=purpose)
            if self._required_preset is None or (
                digest == self._required_preset and (purpose == "destination" or self._refinement is not None)
            ):
                self._preset_plan = _PresetPlan(deepcopy(point), digest, tuple(target), recall)
                return
        if self._required_preset is not None:
            raise PanoramaCaptureError("route_points_changed")

    async def _preset_departure(self, target):
        navigator = self.navigator
        plan = self._preset_plan
        if (not plan or tuple(target) != plan.target or navigator.commands
                or self._automatic and self._live_target is None and plan.digest != self._required_preset):
            raise PanoramaCaptureError("route_points_changed")
        before = _identity(self.last_frame)

        def guard():
            self._check()
            # The scanner compares the final pre-dispatch frame to the pinned
            # origin. A later sequence is expected, a different stream is not.
            current = _identity(self.last_frame)
            if current[:2] != before[:2] or current[2] < before[2]:
                raise PanoramaCaptureError("visual_origin_changed")
            if not 0 <= time.monotonic() - self.last_frame["received_monotonic"] <= 1.:
                raise PanoramaCaptureError("panorama_frame_not_recent")
            self._revalidate()

        def reserve():
            navigator._check_stopped_frame()
            guard()
            return self._reserve("outbound")

        def check_dispatch():
            # Only this callback proves non-dispatch. The same error code can
            # occur during observation after a successful transport.
            try:
                guard()
            except PanoramaCaptureError as error:
                raise PresetDispatchBlocked(error.code) from error

        await self._confirm_departure()
        previous = self.camera.dispatch_guard
        navigator.route_origin_frame = self.last_frame
        navigator.command_reservation = reserve
        self.camera.dispatch_guard = check_dispatch
        try:
            # The native operation never refines implicitly. A correction needs
            # its own reservation, a measured displacement and a new baseline.
            await plan.recall(navigator, plan.reference)
        finally:
            self.camera.dispatch_guard = previous
            navigator.route_origin_frame = None
            navigator.command_reservation = None
        self._check()
        motion = self.scanner.last_movement_observation or {}
        step = navigator.trace[-1] if navigator.trace else {}
        receipt = motion.get("command_receipt") or {}
        approach = step.get("purpose") == "approach" and (not self._automatic or self._live_target is not None)
        if (navigator.commands != 1 or step.get("state") != "observed"
                or not approach and (step.get("purpose") != "route" or step.get("arrival_verified") is not True)
                or step.get("transition_observation_error") or motion.get("command_outcome") != "accepted"
                or not receipt.get("command_id") or receipt.get("accepted") is not True
                or receipt.get("stale_after_execution") is not False
                or motion.get("stop_command_accepted") is not True):
            raise PanoramaCaptureError("movement_unconfirmed")
        step["movement_observation"] = motion
        # An approach verifies its measured pose, never substitutes that pose
        # for the event ray. Only the latter can finish this leg.
        anchor = plan.reference["ray"]
        if approach and step["native_measurement"]["center_error_pixels"] > MAXIMUM_LIVE_CENTER_ERROR_PIXELS:
            anchor = _rotation_basis(step["native_rotation_matrix"])[:, 2]
            before = _identity(self.last_frame)
            self.scanner.last_frame = await self.scanner.refresh_stopped_frame()
        reached = await self._verify(anchor, after=before, commands=1)
        rotation = reached["frame_geometry"]["rotation_matrix"]
        if _at_center(self.guard_ray, rotation, navigator.localizer.lens):
            raise PanoramaCaptureError("motion_not_observed")
        if _at_center(target, rotation, navigator.localizer.lens):
            verified = await self._verify(target, after=before, commands=1)
            self._preset_command = receipt["command_id"]
            return verified
        if self._automatic and self._live_target is None:
            if self._refinement is None:
                raise PanoramaCaptureError("visual_arrival_unconfirmed")
            # A native recall invalidates any previous local response. Only
            # install calibration independently measured at this exact stop.
            selected, samples = self._refinement
            if not all(s["binding"] == self.response_binding and
                       _at_center(s["target_ray"], rotation, navigator.localizer.lens) for s in samples):
                raise PanoramaCaptureError("visual_arrival_unconfirmed")
            self._install_response(selected)
        # Live pointing has the same finite leg budget as the controller.
        # A calibrated approach may spend only its one measured correction.
        budget = navigator.maximum_commands
        if self._live_target is None:
            navigator.maximum_commands = min(budget, navigator.commands + 1)
        try:
            await self._prepare_pulses()
            verified = await self._travel("refinement", target)
            return {**verified, "commands": navigator.commands}
        finally:
            navigator.maximum_commands = budget

    async def outbound(self, target_ray) -> dict:
        if self.guard_frame is None or self._leg is not None:
            raise PanoramaCaptureError("visual_origin_unavailable")
        target = _unit(target_ray)
        if self._live_target is not None:
            if self._live_target != tuple(target) or self._guard_preset is None or self._model is not None:
                raise PanoramaCaptureError("optical_target_changed")
        elif self._automatic and self._model is None:
            raise PanoramaCaptureError("visual_response_unavailable")
        if self._required_preset and not self._preset_plan:
            raise PanoramaCaptureError("route_points_changed")
        if self._model:
            if self._qualified_target is not None and not np.allclose(target, self._qualified_target, atol=1e-7, rtol=0):
                raise PanoramaCaptureError("visual_response_unavailable")
            for sample in self._model:
                lens = self.navigator.localizer.lens
                if (not _at_center(self.guard_ray, sample["guard_rotation"], lens)
                        or self._qualified_target is None and not _at_center(target, sample["target_rotation"], lens)
                        or sample["binding"] != self.response_binding):
                    raise PanoramaCaptureError("visual_response_unavailable")
        refresh_origin = self._deferred_pulse_preparation and not self._preset_plan
        if refresh_origin:
            await self._prepare_pulses()
        self._leg = "outbound"
        fresh_origin = ((self._live_target is not None or (not self._automatic and self._guard_preset is not None))
                        and _identity(self.guard_frame) == _identity(self.last_frame)
                        and 0 <= time.monotonic() - self.guard_frame["received_monotonic"] < .5)
        if not fresh_origin and (self._guard_preset or refresh_origin):
            # Binding the guard and reading the preset catalog may have aged
            # the original pair. Extend the same stopped scene before aiming.
            self.scanner.last_frame = await _observe_guard(
                self.navigator.refresh_fixed_point_frame(self._confirm_guard_frame),
                self.camera, self._check_control, self.guard_epoch,
            )
        if fresh_origin:
            await self.confirm_stopped()
        else:
            await self._same_view(self.guard_frame, self.guard_ray)
        self._target = tuple(target)
        try:
            observed = (await self._preset_departure(target) if self._preset_plan
                        else await self._travel("outbound", target))
        except PanoramaCaptureError as error:
            if error.code not in {"visual_navigation_budget_exhausted", "command_budget_unavailable",
                                  "visual_arrival_unconfirmed"}:
                self._leg = "interrupted"
            raise
        finally:
            # A bounded stop short of the target can still be recovered. Never
            # retry a pulse whose transport or final physical state is unknown.
            self.movement_observed = _observed_motion(self.navigator.trace)
            if (self._leg == "outbound" and self.navigator.trace and self.scanner.physical_state == "stopped"
                    and all(step["state"] == "observed" and _response_consistent(step)
                            for step in self.navigator.trace)):
                self._endpoint = _snapshot(self.last_frame)
        if self._endpoint is None:
            raise PanoramaCaptureError("movement_unconfirmed")
        comparison = await asyncio.to_thread(ViewReference, self.guard_frame["image"])
        change = await asyncio.to_thread(comparison.compare, self._endpoint["image"])
        measured = _observed_motion(self.navigator.trace, change.displacement)
        rotation = observed["frame_geometry"]["rotation_matrix"]
        lens = self.navigator.localizer.lens
        near_guard = _at_center(self.guard_ray, rotation, lens)
        if (self._preset_command and not change.confirmed and change.displacement is None
                and not near_guard and self._endpoint["image"].shape == self.guard_frame["image"].shape):
            # Distant views need not share features. Only a native transition with
            # verified stopped endpoints can use their independent panorama fixes.
            # Never replace a measured displacement or infer motion from the preset.
            first = _rotation_basis(self._guard_rotation)[:, 2]
            last = _rotation_basis(rotation)[:, 2]
            angle = math.acos(float(np.clip(first @ last, -1., 1.)))
            self.navigator.trace[0]["panorama_shift_radians"] = angle
            focal = min(lens["fx"], lens["fy"]) * ANALYSIS_WIDTH / lens["width"]
            measured = angle > math.atan2(MAXIMUM_LIVE_CENTER_ERROR_PIXELS, focal)
        self.movement_observed = measured
        if change.confirmed or not measured or near_guard:
            self._short_departure = measured and change.confirmed and near_guard
            raise PanoramaCaptureError("optical_displacement_insufficient" if measured else "motion_not_observed")
        self._check()
        # Localization and the departure comparison can consume the time
        # needed for two zoom samples. Renew the stopped measurement once,
        # keeping the original endpoint as the independent return anchor.
        if time.monotonic() - observed["stopped_at"] >= MAXIMUM_PAIR_AGE_SECONDS - 2 * _MAXIMUM_SAMPLE_GAP_SECONDS:
            before = _identity(self._endpoint)
            self.scanner.last_frame = await self.scanner.refresh_stopped_frame()
            observed = await self._verify(target, after=before, commands=observed["commands"])
        self._arrived = True
        self._target_rotation = np.asarray(observed["frame_geometry"]["rotation_matrix"]).copy()
        return {**observed, "movement_observed": True}

    async def detach_return(self) -> ReturnReference:
        """Transfer only a verified arrival. The original leg remains usable until persisted."""
        if (not self._automatic or not self._arrived or self._leg != "outbound"
                or self._endpoint is None or (self._model is None and self._live_target is None)):
            raise PanoramaCaptureError("return_reference_unavailable")
        await self.confirm_stopped()
        return ReturnReference(self.guard_frame, self.guard_ray, self._endpoint, self._target,
                               deepcopy(self.scanner.last_stop_receipt), self._model,
                               preset_return=self._live_target is not None)

    async def resume_return(self, reference: ReturnReference) -> None:
        """A fresh reader must prove the same stopped endpoint before it can move."""
        if (not self._automatic or self._leg is not None or self.guard_frame is not None
                or self.guard_epoch != reference.stop.get("motion_epoch")
                or await self.camera.stop_receipt_is_current(reference.stop) is not True):
            raise PanoramaCaptureError("visual_origin_changed")
        if reference.preset_return:
            self._preset_return_only = True
        elif not reference.samples or not self.use_response(reference.samples, qualified_target=reference.target):
            raise PanoramaCaptureError("visual_response_unavailable")
        self.guard_frame, self.guard_ray = reference.guard, reference.guard_ray
        self._endpoint, self._target = reference.endpoint, reference.target
        self._leg, self._arrived = "outbound", True
        self._check()

    async def prepare_preset(self, point, magnification, *, return_guard=None):
        # A nearby point is not necessarily the guard on the narrower lens.
        if self.guard_frame is None or self._leg is not None:
            raise PanoramaCaptureError("visual_origin_unavailable")
        rotation = return_guard["rotation_matrix"] if return_guard else self._guard_rotation
        ray = return_guard["ray"] if return_guard else self.guard_ray
        error = ray_to_image_pixel(point["ray"], self.navigator.localizer.lens, rotation_matrix=rotation)
        origin = ray_to_image_pixel(ray, self.navigator.localizer.lens, rotation_matrix=rotation)
        if error is None or origin is None:
            raise PanoramaCaptureError("optical_guard_changed")
        gap = np.linalg.norm(np.subtract(error, origin)) * ANALYSIS_WIDTH / self.navigator.localizer.lens["width"]
        # The projected offset from the catalogue is distinct from a measured
        # return on the telephoto. Preserve the estimate even on a preflight veto.
        estimated = float(gap * magnification)
        if math.isfinite(estimated):
            self.scanner.checkpoint["optical_guard_projection"] = dict(
                wide_error_pixels=float(gap), magnification=float(magnification),
                estimated_zoom_error_pixels=estimated, tolerance_pixels=MAXIMUM_LIVE_CENTER_ERROR_PIXELS,
            )
        if not estimated <= MAXIMUM_LIVE_CENTER_ERROR_PIXELS:
            raise PanoramaCaptureError("optical_guard_changed")
        destination = point["destination"]
        await self.camera.bind_reference_destination(
            destination, visual_model_sha256=self.navigator.localizer.model_digest)
        await self.camera.verify_bound_preset(destination)
        await self.confirm_stopped(preparing_guard=True)
        self._guard_preset = deepcopy(point)

    async def _preset_return(self, recall, ray):
        # Native recall clears the navigator's pulse model. Only actual outbound
        # measurements can qualify a trial, and only after the two views agree.
        if self._arrived and not self._automatic and self._model is None:
            if self._preset_command:
                self._outbound_response = dict(self._sample(), preset_digest=self._preset_plan.digest,
                                               preset_command=self._preset_command)
            elif not self._preset_plan:
                self._outbound_response = self._pulse_response()
        navigator = self.navigator
        before = _identity(self.last_frame)
        start = navigator.commands
        navigator.command_reservation = lambda: self._reserve("return")
        try:
            await recall(navigator, ray)
            if navigator.commands != start + 1:
                raise PanoramaCaptureError("return_reference_unavailable")
            observed = await self._verify(ray, after=before, commands=1)
            # A preset has no pulse gain. Measure displacement relative to the
            # actual departure view and keep it out of the learned responses.
            departure = await asyncio.to_thread(ViewReference, self._endpoint["image"])
            change = await asyncio.to_thread(departure.compare, self.last_frame["image"])
            step = navigator.trace[-1]
            step["movement_observation"] = getattr(self.scanner, "last_movement_observation", None)
            observed["movement_observed"] = _observed_motion([step], change.displacement)
            return observed
        finally:
            navigator.command_reservation = None

    async def return_to_guard(self, *, magnification: float = 1., recall=None, preset_guard=None) -> dict:
        if (self._preset_return_only or self._live_target is not None) and recall is None:
            raise PanoramaCaptureError("return_reference_unavailable")
        if self._leg != "outbound" or self._endpoint is None:
            raise PanoramaCaptureError("return_reference_unavailable")
        # A failed handoff cannot be retried after an intervening user move.
        self._leg = "return"
        await self.confirm_stopped()
        self.scanner.last_frame = await self.scanner.refresh_stopped_frame()
        if _identity(self.last_frame)[2] <= _identity(self._endpoint)[2]:
            raise PanoramaCaptureError("frame_identity_unverified")
        await self._same_view(self._endpoint, self._target if self._arrived else None)
        ray, image = preset_guard if preset_guard is not None else (self.guard_ray, self.guard_frame["image"])
        observed = (await self._preset_return(recall, ray) if recall is not None
                    else await self._pulse_return(magnification))
        return await self._confirm_guard(observed, image)

    async def _pulse_return(self, magnification):
        # Inside the wide deadband a measured pulse may still displace the
        # telephoto. Allow one correction only. Reversing repeatedly on a
        # sub-tolerance error can amplify backlash and Stop latency.
        observed = None
        if not self._short_departure or magnification <= 1:
            observed = await self._travel("return", self.guard_ray)
        count = observed["commands"] if observed else 0
        if observed is None or (
            magnification > 1 and count and self.scanner.capabilities.get("velocity_supported")
            and observed["center_error_pixels"] * magnification > MAXIMUM_LIVE_CENTER_ERROR_PIXELS
            and _short_return(self.navigator.trace[-count:], observed["measurement"])
        ):
            self.navigator.maximum_commands = min(self.navigator.maximum_commands, self.navigator.commands + 1)
            observed = await self._travel(
                "return", self.guard_ray, magnification=magnification,
                continuation=self.navigator.trace[-1] if count else None,
            )
            observed["commands"] += count
        return observed

    async def _confirm_guard(self, observed, image):
        if not all(_response_consistent(step) for step in self.navigator.trace):
            raise PanoramaCaptureError("visual_response_inconsistent")
        reference = await asyncio.to_thread(ViewReference, image)
        comparison = await asyncio.to_thread(reference.compare, self.last_frame["image"])
        if not comparison.confirmed:
            raise PanoramaCaptureError("return_framing_unconfirmed")
        await self.confirm_stopped()
        self._returned = True
        count = observed["commands"]
        return {**observed, "wide_return_confirmed": True, "displacement": comparison.displacement,
                "movement_observed": observed.get("movement_observed", bool(count) and
                                                   _observed_motion(self.navigator.trace[-count:]))}


async def _observe_guard(observation, camera, owner, epoch):
    """Keep the fenced idle observation current during cold capture and localization."""
    if epoch is None:
        return await observation
    reference = asyncio.create_task(observation)
    try:
        # A cold reference window can outlast the controller's status lifetime.
        # Never renew an expired observation or wait through a change of epoch.
        while not reference.done():
            done, _ = await asyncio.wait({reference}, timeout=IDLE_POLL_SECONDS)
            if not done:
                await _idle_epoch(camera, owner, settling=True, guard_epoch=epoch)
        return await reference
    finally:
        if not reference.done():
            reference.cancel()
        await asyncio.gather(reference, return_exceptions=True)


@asynccontextmanager
async def _stationary_capture(camera, observe_zoom, prepared, prepare_stationary_view):
    """Overlap the passive lens with device preparation, never two competing PTZ reads."""
    idle = asyncio.create_task(prepare_stationary_view())
    try:
        async with observe_zoom(camera) if observe_zoom else nullcontext():
            if observe_zoom and prepared:
                prepared("zoom_ready")
            yield idle
    finally:
        if not idle.done():
            idle.cancel()
        await asyncio.gather(idle, return_exceptions=True)


@asynccontextmanager
async def borrowed_optical_navigation(
    service: Any, *, camera_id: str, source_id: str, localizer: Any, borrowed_control: dict | None,
    job_id: str, directory: Path, camera_settings: dict, maximum_commands: int,
    check_control: Callable[[], None], reserve: Callable[[str], dict | None], revalidate: Callable[[], None],
    before_departure: Callable[[], Awaitable[None]] | None = None,
    observe_zoom: Callable[[Any], AbstractAsyncContextManager] | None = None,
    discovery_binding: dict | None = None,
    prefer_preset: bool = False, read_departure_position: bool = True, prepared: Callable[[str], None] | None = None,
    stable_guard: Callable[[int, dict], bool] | None = None,
    progress: Callable[[dict], Awaitable[None]] | None = None, cancelled: Callable[[], bool] | None = None,
):
    """The service pins the reference and supplies either a trial suspension or a fenced lease."""
    if type(maximum_commands) is not int or not 0 < maximum_commands <= MAXIMUM_NAVIGATION_COMMANDS:
        raise PanoramaCaptureError("visual_navigation_budget_exhausted")
    if borrowed_control is not None and not (borrowed_control.get("lease_id") and borrowed_control.get("fence")):
        raise PanoramaCaptureError("control_unavailable")

    async def ignore_progress(event):
        pass

    def owner():
        if cancelled is not None and cancelled():
            raise PanoramaCaptureError("capture_cancelled")
        check_control()

    owner()
    camera = service.camera_factory(
        services=service.services, camera_id=camera_id, source_id=source_id, settings={},
        job_id=job_id, output_dir=directory,
        **({"borrowed_control": borrowed_control} if borrowed_control is not None else {}),
    )
    scanner = navigator = None
    try:
        scanner = _Scan(camera, directory, progress or ignore_progress, lambda: owner() or False, {})
        # A cancelled job cannot authorize another movement. A safety Stop is
        # still subject to the camera's own current lease and fence checks.
        camera.before_control_submit = lambda stopping: None if stopping else owner()
        def motion_guard(capabilities, settings):
            owner()
            require_motion_automation(capabilities.get("motion_automation", {}), settings)

        camera.prepared_motion_guard = motion_guard
        if discovery_binding and callable(getattr(camera, "reuse_discovery_from", None)):
            previous = service.take_navigation_metadata(camera_id, discovery_binding)
            if previous is not None and camera.reuse_discovery_from(previous) and prepared:
                prepared("discovery_reused")

        async def acquire():
            await acquire_navigation_control(scanner, camera, with_capabilities=True)
            if prepared:
                prepared("acquired")
            require_motion_automation(scanner.capabilities.get("motion_automation", {}), camera_settings or {})
            source = scanner.capabilities.get("source_identity") or {}
            if source.get("camera_id") != camera_id or source.get("source_id") != source_id:
                raise PanoramaCaptureError("source_binding_unverified")
            owner()

        # A borrowed lease already owns the device. Start the passive stream
        # during discovery but sample it only after confirming the stopped view.
        if borrowed_control is None:
            await acquire()

        async def prepare_stationary_view():
            if borrowed_control is not None:
                await acquire()
            continuous = bool(scanner.capabilities.get("velocity_supported"))
            # A cold timeout lookup can starve GetStatus. Keep PTZ reads serial.
            if continuous and not prefer_preset:
                owner()
                await camera.prepare_continuous_move()
            return await _idle_epoch(camera, owner, settling=True), continuous

        async with _stationary_capture(camera, observe_zoom, prepared, prepare_stationary_view) as idle:
            guard_epoch, continuous = await idle
            owner()
            if prepared:
                prepared("idle")
            # Direct events use the localized frame and fenced idle snapshot.
            # Joining a separate diagnostic position read here ages that frame.
            # Keep the readback for trials and routes using calibrated pulses.
            async def stable_frame():
                frame = await camera.frame()
                if stable_guard(guard_epoch, frame):
                    if prepared:
                        prepared("observed_guard")
                    return frame
                return None

            await _observe_guard(observe_stopped_reference(
                scanner, read_position=camera.position if read_departure_position else None, prepared=prepared,
                **({"stable_frame": stable_frame} if stable_guard else {}),
            ), camera, owner, guard_epoch)
            if prepared:
                prepared("ready")
            owner()
            navigator = VisualNavigator(scanner, localizer, maximum_commands=maximum_commands)
            yield OpticalNavigation(
                navigator,
                check_control=owner, reserve=reserve, revalidate=revalidate, before_departure=before_departure,
                job_id=job_id, automatic=borrowed_control is not None, guard_epoch=guard_epoch,
                deferred_pulse_preparation=continuous and prefer_preset,
            )
    finally:
        try:
            if navigator is not None and navigator.commands and scanner.acquired and scanner.physical_state not in {
                "stopped", "ownership_lost", "stop_unconfirmed",
            }:
                owner()
                await scanner._confirm_stop(observation_timeout=ATTEMPT_SECONDS, reuse_accepted=True)
                if scanner.physical_state != "stopped":
                    raise PanoramaCaptureError("stop_unconfirmed")
        finally:
            await camera.close()
