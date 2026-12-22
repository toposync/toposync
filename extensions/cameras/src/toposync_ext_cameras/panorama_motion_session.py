"""Bound one movement and its feedback updates to their original observation."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from .panorama_capture import PanoramaCaptureError


def optical_generation(frame: dict | None) -> tuple:
    frame = frame or {}
    return frame.get("capture_instance"), frame.get("generation")


@dataclass
class MotionSession:
    target: dict | None
    generation: tuple
    clock: Callable[[], float]
    started: float
    checkpoint: dict
    result: dict
    check: Callable[[], None]
    persist: Callable[[], Awaitable[None]]
    stop_started: Callable[[], bool]
    current_frame: Callable[[], dict | None]
    velocity_deadline: float | None = None
    window_deadline: float | None = None

    def validate(self, frame: dict | None) -> None:
        self.check()
        if self.stop_started() or optical_generation(frame) != self.generation:
            raise PanoramaCaptureError("correction_precondition_changed")

    async def issue(self, command: Callable[[], Awaitable[Any]], target: dict | None,
                    baseline: dict, maximum_age: float | None) -> Any:
        self.validate(self.current_frame())
        if self.target != target or optical_generation(baseline) != self.generation:
            raise PanoramaCaptureError("correction_precondition_changed")
        if maximum_age is not None:
            received = baseline.get("received_monotonic")
            age = self.clock() - received if type(received) in (float, int) else math.inf
            if not 0 <= age <= maximum_age:
                raise PanoramaCaptureError("correction_precondition_changed")
        try:
            receipt = await command()
        except PanoramaCaptureError as error:
            if error.code == "movement_unconfirmed":
                self.checkpoint["motion_blocked"] = error.code
            # The public error code is deliberately credential-free. Keep
            # enough private evidence to distinguish an unconfirmed command
            # from a command that was accepted but whose motion was not seen.
            self.result.update(
                command_outcome=(
                    "unconfirmed" if error.code == "movement_unconfirmed" else "rejected"
                ),
                command_failure_code=error.code,
            )
            ptz_failure_code = getattr(error, "ptz_failure_code", None)
            ptz_failure_stage = getattr(error, "ptz_failure_stage", None)
            if ptz_failure_code is not None:
                self.result["ptz_failure_code"] = ptz_failure_code
            if ptz_failure_stage is not None:
                self.result["ptz_failure_stage"] = ptz_failure_stage
            raise
        except (Exception, asyncio.CancelledError):
            self.checkpoint["motion_blocked"] = "movement_unconfirmed"
            self.result["command_outcome"] = "unexpected_exception"
            raise
        self.result["command_accepted_seconds"] = self.clock() - self.started
        self.result["command_outcome"] = "accepted"
        if isinstance(receipt, dict):
            self.result["command_receipt"] = {
                key: receipt[key] for key in (
                    "command_id", "command_kind", "motion_epoch", "accepted",
                    "stale_after_execution", "command_elapsed_seconds",
                    "pulse_remaining_seconds", "device_timeout_s",
                    "transport_elapsed_seconds", "command_started_monotonic", "command_finished_monotonic",
                ) if key in receipt
            }
        return receipt

    async def update_velocity(self, plan: dict, entry: dict, *, region_policy: dict | None,
                              move_velocity: Callable, velocity_context: dict) -> None:
        stage = "reservation"
        entry["update_started_monotonic"] = self.clock()
        try:
            # Persist the intent before transport; each update consumes the same
            # navigation and regional budgets as a fresh command.
            if region_policy is not None:
                commands = self.checkpoint.setdefault("region_commands", [])
                limit = region_policy["maximum_commands"] - region_policy["return_commands_reserved"]
                if len(commands) >= limit:
                    raise PanoramaCaptureError("region_budget_exhausted")
                commands.append(entry)
            plan["reserve"](entry)
            stage = "persistence"
            persistence_started = self.clock()
            await self.persist()
            entry["persistence_seconds"] = self.clock() - persistence_started
            stage = "pre_dispatch_guard"
            now = self.clock()
            next_deadline = self.velocity_deadline
            if "duration_seconds" in plan:
                next_deadline = min(now + plan["duration_seconds"], self.window_deadline - .1)
            remaining = min(2., next_deadline - now - .1)
            if remaining < .05:
                entry["failure_constraint"] = "insufficient_pulse_time"
                raise PanoramaCaptureError("visual_feedback_expired")
            def guard():
                nonlocal stage
                stage = "transport_dispatch_guard" if "transport_started_monotonic" in entry else "pre_dispatch_guard"
                entry.update(last_guard_monotonic=self.clock(),
                    last_guard_frame_age_seconds=self.clock() - entry["frame_received_monotonic"],
                    last_guard_remaining_seconds=self.velocity_deadline - self.clock())
                self.check()
                now = self.clock()
                if (self.stop_started() or now >= self.velocity_deadline
                        or next_deadline - now < remaining):
                    entry["failure_constraint"] = ("stop_started" if self.stop_started() else
                        "pulse_deadline" if now >= self.velocity_deadline else "reserved_dispatch_time")
                    raise PanoramaCaptureError("visual_feedback_expired")
                if not 0 <= self.clock() - entry["frame_received_monotonic"] <= .35:
                    entry["failure_constraint"] = "frame_age"
                    raise PanoramaCaptureError("visual_feedback_expired")
                if (optical_generation(self.current_frame()) != self.generation or
                        optical_generation(entry["capture_evidence"]) != self.generation):
                    entry["failure_constraint"] = "optical_generation"
                    raise PanoramaCaptureError("visual_feedback_expired")
                plan["dispatch_guard"]()
                stage = "transport" if "transport_started_monotonic" in entry else "pre_dispatch_guard"
            guard()
            entry["transport_started_monotonic"] = self.clock()
            stage = "transport"
            receipt = await move_velocity(**entry["velocity"], timeout_s=remaining, dispatch_guard=guard)
            entry.update(state="accepted", acceptance_confirmed=True, accepted_monotonic=self.clock(),
                command_id=receipt.get("command_id"), timeout_seconds=remaining)
            if "duration_seconds" in plan:
                # Acknowledgement never renews the outer window or hides transport time.
                self.velocity_deadline = min(next_deadline, now + remaining,
                    entry["accepted_monotonic"] + max(0., receipt.get("pulse_remaining_seconds", remaining)))
                entry["deadline_monotonic"] = self.velocity_deadline
            velocity_context.update(velocity=entry["velocity"], accepted_monotonic=entry["accepted_monotonic"])
        except BaseException as error:
            # A lost acknowledgement can hide a real command. Record the failed
            # operation without claiming that the device never moved.
            if stage == "transport" and not entry.get("acceptance_confirmed"):
                self.checkpoint["motion_blocked"] = "movement_unconfirmed"
            entry.update(state="cancelled" if isinstance(error, asyncio.CancelledError) else "failed",
                acceptance_confirmed=entry.get("acceptance_confirmed", False), failure_stage=stage,
                failure_code=error.code if isinstance(error, PanoramaCaptureError) else
                    "cancelled" if isinstance(error, asyncio.CancelledError) else "internal_error",
                failed_monotonic=self.clock())
            raise
