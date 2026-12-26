"""PTZ evidence for diagnosis only. Never grants control or certifies a return."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import queue
import time
import uuid
from dataclasses import dataclass
from logging.handlers import QueueListener, RotatingFileHandler
from pathlib import Path

_LOGGER = logging.getLogger(__name__)


def reference(value: str | None) -> str | None:
    """Correlate opaque identifiers without copying request headers, tokens or account names."""
    if not isinstance(value, str) or not value:
        return None
    return hashlib.sha256(value.encode(errors="replace")).hexdigest()[:20]


def command_origin(lease, *, account=None, assisted=False, operation=None):
    origin = {
        "camera_id": lease.camera_id, "source_id": lease.camera_source_id,
        "owner_kind": lease.owner_kind, "owner_ref": reference(lease.owner_id),
    }
    if lease.owner_kind == "automation":
        channel = "automation"
    elif lease.owner_id.startswith("panorama:"):
        channel = "panorama"
        operation = lease.owner_id.removeprefix("panorama:")
    elif account is not None:
        channel = "manual_api"
        origin["authentication"] = account if account in ("local", "account", "agent") else "unknown"
        if assisted:
            origin["declared_client"] = "assisted"
    else:
        channel = "manual"
    return dict(origin, channel=channel, operation_ref=reference(operation))


def command_parameters(command):
    if command["kind"] == "goto_preset":
        return {"preset_ref": reference(command["preset_token"])}
    return {k: command[k] for k in ("pan", "tilt", "zoom", "pan_tilt", "timeout_s") if k in command}


class _Writer(QueueListener):
    def enqueue_sentinel(self):
        # Shutdown runs off the control loop. Drain even when the queue is full.
        self.queue.put(self._sentinel)


class PtzMotionLog:
    """One rotating diagnostic stream per service. No frame pixels or raw transport responses."""

    def __init__(self, path: Path | None = None):
        self.instance = uuid.uuid4().hex
        self._writer = None
        self._dropped = 0
        if path is not None:
            path.parent.mkdir(exist_ok=True, parents=True)
            handler = RotatingFileHandler(path, maxBytes=2 * 1024 * 1024, backupCount=3,
                                          encoding="utf-8", delay=True)
            self._writer = _Writer(queue.Queue(maxsize=512), handler)
            self._writer.start()

    def record(self, event: str, **fields):
        try:
            data = dict(event=event, instance=self.instance, at=time.time(), **fields)
            if self._dropped:
                data["dropped_before"] = self._dropped
            message = json.dumps(data, separators=(",", ":"), allow_nan=False)
            if self._writer:
                record = _LOGGER.makeRecord(_LOGGER.name, logging.INFO, __file__, 0, message, (), None)
                self._writer.queue.put_nowait(record)
                self._dropped = 0
            _LOGGER.info("PTZ %s", message, extra={"ptz_event": data})
        except Exception:
            # Diagnostic backpressure or a broken sink must never block a Stop.
            self._dropped += 1

    async def close(self):
        writer, self._writer = self._writer, None
        if writer:
            await asyncio.to_thread(writer.stop)
            for handler in writer.handlers:
                handler.close()


@dataclass
class PhysicalObservation:
    """Compare consecutive physical reports only within one bound source."""

    source: tuple
    epoch: int
    status: str
    pose: dict
    at: float
    stable: bool

    def change(self, previous, settled):
        if previous is None or previous.source != self.source:
            return "baseline"
        if self.epoch != previous.epoch:
            return "after_local_command"
        if self.status == "MOVING" and previous.status != "MOVING":
            return "unattributed_motion" if previous.stable else "motion_observed"
        # Position reports can expire during an observation gap. Only compare
        # stable endpoints. Settling and UNKNOWN are not reference positions.
        if self.stable and settled and self.epoch == settled.epoch and any(
            abs(self.pose[k] - settled.pose[k]) > 1e-6 for k in self.pose.keys() & settled.pose.keys()
        ):
            return "unattributed_pose_change"
        if self.status != previous.status:
            return "status_changed"
        if self.stable and not previous.stable:
            return "stable"
        if previous.stable and not self.stable:
            return "stability_lost"
        return None
