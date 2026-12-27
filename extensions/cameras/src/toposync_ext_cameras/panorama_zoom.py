"""Observe a second lens during a supervised route without acquiring PTZ control."""

from __future__ import annotations

import asyncio
import time
import zlib
from collections import deque
from dataclasses import dataclass
from typing import Any

import numpy as np

from toposync.runtime.pipelines.execution import PipelineRuntimeDependencies

from .capture_service import CameraCaptureFrame, CameraCaptureRequest, CameraCaptureService, navigation_capture_fps
from .panorama_capture import PanoramaCaptureError
from .panorama_navigation import MAXIMUM_LIVE_CENTER_ERROR_PIXELS
from .panorama_scan import _finite, _match, _return_confirmed
from .processing.panorama_localization import frame_identity

_SAMPLE_INTERVAL_SECONDS = .10
_MAXIMUM_FRAME_AGE_SECONDS = 1.0
_MAXIMUM_SAMPLE_GAP_SECONDS = .35


@dataclass(frozen=True, slots=True)
class ZoomPhoto:
    details: dict[str, Any]
    frame: dict | None = None
    candidate: dict | None = None
    comparison: dict | None = None


def _same_view(reference: np.ndarray, image: np.ndarray, *, diagnostics: dict | None = None) -> bool:
    match = _match(reference, image)
    if diagnostics is not None:
        diagnostics.update(
            verified=match.get("verified") is True, overlap=_finite(match.get("overlap")),
            displacement_pixels=_finite(match.get("displacement")), tolerance_pixels=MAXIMUM_LIVE_CENTER_ERROR_PIXELS,
        )
    return _return_confirmed(match, MAXIMUM_LIVE_CENTER_ERROR_PIXELS)


async def _confirmed_candidate(candidate: dict, frame: dict, deadline: float) -> bool:
    if candidate["capture_evidence"]["generation"] != frame["capture_evidence"]["generation"]:
        return False
    try:
        async with asyncio.timeout_at(deadline):
            return await asyncio.to_thread(_same_view, candidate["image"], frame["image"])
    except Exception:
        # A failed comparison does not invalidate the independent stopped photo.
        return False


class ZoomObserver:
    """One shared video lease and one independent frame cursor per trial."""

    def __init__(
        self, capture_service: CameraCaptureService, dependencies: PipelineRuntimeDependencies, *,
        camera_id: str, source_id: str, owner_id: str, references: dict[str, np.ndarray] | None = None,
        return_reference: np.ndarray | None = None,
        width: int = 0, height: int = 0, fps: float | None = None,
    ):
        self.service = capture_service
        self.dependencies = dependencies
        self.request = CameraCaptureRequest(
            owner_id=owner_id, camera_id=camera_id, source_id=source_id, fps=navigation_capture_fps(fps))
        self._home = references["home"] if references else None
        self._sector = references.get("arrival") if references else None
        self.width, self.height = width, height
        self._lease_id: str | None = None
        self._identity: tuple[str, int, int] | None = None
        self._published = self._received = 0.0
        self._captured = 0.0
        self._departure: np.ndarray | None = return_reference
        self._resumed_return = return_reference is not None
        self.return_reference = return_reference
        self._departure_generation: int | None = None
        self._point = False
        self._first_displacement: float | None = None
        self._outbound: float | None = None
        self._observation: asyncio.Task | None = None

    async def open(self) -> None:
        if self._lease_id is not None:
            return
        try:
            lease = await self.service.open(self.request, self.dependencies)
        except Exception:
            raise PanoramaCaptureError("zoom_source_unavailable") from None
        self._lease_id = lease.lease_id

    async def close(self) -> None:
        try:
            await self._finish_observation()
        finally:
            self._departure = self.return_reference = None
            if self._lease_id is not None:
                lease_id, self._lease_id = self._lease_id, None
                await self.service.release(lease_id)

    async def _finish_observation(self) -> dict | None:
        task, self._observation = self._observation, None
        if task is not None:
            task.cancel()
            result, = await asyncio.gather(task, return_exceptions=True)
            if isinstance(result, dict):
                return result
        return None

    def begin_outbound(self, *, point: bool = False) -> None:
        self._outbound = time.monotonic()
        self._point = point
        self._first_displacement = None
        # A series can have a home comparison without a reviewed sector.
        if self._sector is not None or (point and self._departure is not None):
            self._observation = asyncio.create_task(self._observe(self._outbound))

    def _fresh_after(self, sample: CameraCaptureFrame, after: float) -> bool:
        """Advance the lease cursor even for a valid sample from before the stop."""
        if (sample.resolved.get("camera_id") != self.request.camera_id
                or sample.resolved.get("source_id") != self.request.source_id
                or sample.resolved.get("role") != "zoom"):
            raise PanoramaCaptureError("zoom_source_changed")
        evidence = sample.capture_evidence
        identity = frame_identity(evidence)
        if identity is None or (self._identity and (
                identity[0] != self._identity[0] or identity[1:] <= self._identity[1:])):
            raise PanoramaCaptureError("zoom_frame_unverified")
        received = _finite(evidence.get("received_monotonic"))
        published = _finite(evidence.get("published_at"))
        physical = evidence.get("physical_timestamp_verified")
        if physical is True:
            captured = _finite(evidence.get("captured_monotonic"))
        elif physical is False and sample.host_observation_time is True and evidence.get("captured_monotonic") is None:
            captured = received
        else:
            raise PanoramaCaptureError("zoom_frame_unverified")
        now, wall_now = time.monotonic(), time.time()
        if (received is None or not self._received < received <= now
                or published is None or not self._published < published <= wall_now
                or published != sample.frame_ts or captured is None or not self._captured < captured <= received):
            raise PanoramaCaptureError("zoom_frame_unverified")
        self._identity, self._received, self._published = identity, received, published
        self._captured = captured
        return captured > after and max(now - received, wall_now - published) <= _MAXIMUM_FRAME_AGE_SECONDS

    async def _next_frame(self, after: float) -> dict:
        while self._lease_id is not None:
            sample = await self.service.get_latest(self._lease_id, min_frame_ts=self._published)
            if sample.released or sample.lease_id != self._lease_id:
                break
            if sample.frame is None or not sample.fresh or not self._fresh_after(sample, after):
                await asyncio.sleep(.025)
                continue
            image = sample.frame
            if (not isinstance(image, np.ndarray) or image.dtype != np.uint8
                    or image.shape != (sample.height, sample.width, 3)
                    or min(sample.width, sample.height) < 2
                    or self.width not in (0, sample.width) or self.height not in (0, sample.height)):
                raise PanoramaCaptureError("zoom_source_changed")
            self.width, self.height = sample.width, sample.height
            return {"image": image.copy(), "capture_evidence": dict(sample.capture_evidence),
                    "observed_at": self._published,
                    "received_monotonic": self._received}
        raise PanoramaCaptureError("zoom_source_unavailable")

    def _at_position(self, stage: str, image: np.ndarray, comparison: dict | None = None) -> bool:
        # Even a small shift on the wide lens can be substantial on the telephoto.
        # The outbound motion is measured against departure. A native return
        # may instead target the saved guard, even after a focus handoff.
        expected_return = self.return_reference if self.return_reference is not None else self._departure
        if (stage == "return" and expected_return is not None
                and not _same_view(expected_return, image, diagnostics=comparison)):
            return False
        home, arrival = self._home, self._sector
        if any(view is not None and view.shape != image.shape for view in (home, arrival)):
            raise PanoramaCaptureError("zoom_source_changed")
        if arrival is None:
            if stage == "arrival":
                return not any(_same_view(view, image) for view in (self._departure, home) if view is not None)
            return home is None or _same_view(home, image)
        expected, other = (arrival, home) if stage == "arrival" else (home, arrival)
        return _same_view(expected, image) and not _same_view(other, image)

    async def _observe(self, after: float) -> dict:
        # A new publication of the same pixels does not count as a new view.
        window: deque[tuple[float, int]] = deque(maxlen=5)
        generation = None
        anchor = None
        while True:
            frame = await self._next_frame(after)
            received = frame["received_monotonic"]
            current = frame["capture_evidence"]["generation"]
            fingerprint = zlib.crc32(frame["image"])
            if (current != generation or (window and received - window[-1][0] > _MAXIMUM_SAMPLE_GAP_SECONDS)
                    or any(value == fingerprint for _, value in window)):
                window.clear()
            generation = current
            if self._point:
                # Without a reviewed sector, a failed match could be an obstruction.
                # Count only a measured shift. A later stopped photo is still mandatory.
                if current != self._departure_generation:
                    raise PanoramaCaptureError("zoom_frame_unverified")
                if window:
                    changed = await asyncio.to_thread(_same_view, anchor, frame["image"])
                else:
                    match = await asyncio.to_thread(_match, self._departure, frame["image"])
                    shift = _finite(match.get("displacement"))
                    changed = (match.get("verified") is True and shift is not None
                               and shift > MAXIMUM_LIVE_CENTER_ERROR_PIXELS)
                    if changed:
                        anchor = frame["image"]
                        if self._first_displacement is None:
                            self._first_displacement = received - after
            else:
                changed = await asyncio.to_thread(self._at_position, "arrival", frame["image"])
            if not changed:
                window.clear()
            else:
                window.append((received, fingerprint))
                if len(window) == window.maxlen and .35 <= received - window[0][0] <= 1.25:
                    if self._point:
                        frame["first_potential_seconds"] = window[0][0] - after
                    return frame
            # At 12 fps or more, five immediate reads can never span 350 ms.
            # Regulate the observation cadence without changing decoder demand.
            await asyncio.sleep(max(0.0, received + _SAMPLE_INTERVAL_SECONDS - time.monotonic()))

    async def photo(self, stage: str, *, stopped_at: float, collect_pair: bool = False) -> ZoomPhoto:
        """Called after wide-view verification. Only the local observation time is reported."""
        start = time.monotonic()
        details = {"source_id": self.request.source_id, "timing_basis": "local_observation",
                   "status": "failed", "subject_visibility_verified": False}
        candidate = await self._finish_observation()
        comparison = None
        if stage == "arrival" and self._point:
            details["first_displacement_seconds"] = self._first_displacement
        try:
            if (_finite(stopped_at) is None or not 0 < stopped_at <= start
                    or (stage == "arrival" and (self._outbound is None or stopped_at <= self._outbound))):
                raise PanoramaCaptureError("zoom_frame_unverified")
            deadline = asyncio.get_running_loop().time() + (5 if stage == "home" else 2)
            async with asyncio.timeout_at(deadline):
                frame = await self._next_frame(stopped_at)
                if self._point and stage in ("arrival", "return") and (
                        self._departure is None
                        or self._departure_generation != frame["capture_evidence"]["generation"]):
                    raise PanoramaCaptureError("zoom_frame_unverified")
                if collect_pair:
                    # Acquire both stopped frames before registration and inference.
                    # A missing second frame only invalidates proof of the subject.
                    try:
                        async with asyncio.timeout(_MAXIMUM_SAMPLE_GAP_SECONDS):
                            comparison = await self._next_frame(stopped_at)
                    except TimeoutError:
                        details["comparison_reason"] = "zoom_frame_timeout"
                    except PanoramaCaptureError as error:
                        details["comparison_reason"] = error.code
                    except Exception:
                        details["comparison_reason"] = "zoom_capture_failed"
                return_match = {}
                at_position = await asyncio.to_thread(self._at_position, stage, frame["image"], return_match)
                if return_match:
                    details["departure_comparison"] = return_match
                if not at_position:
                    raise PanoramaCaptureError("zoom_view_unconfirmed")
            if stage == "home":
                self._departure = frame["image"].copy()
                self._departure_generation = frame["capture_evidence"]["generation"]
            if stage == "return" and (self._point or self._resumed_return) and self._departure is not None:
                details["departure_view_confirmed"] = True
            evidence = frame["capture_evidence"]
            details.update(width=self.width, height=self.height, generation=evidence["generation"],
                           sequence=evidence["sequence"], status="captured", reason="",
                           observed_after_stop_seconds=frame["received_monotonic"] - stopped_at)
        except PanoramaCaptureError as error:
            details["reason"] = error.code
        except TimeoutError:
            details["reason"] = "zoom_frame_timeout"
        except Exception:
            details["reason"] = "zoom_capture_failed"
        if details["status"] == "failed":
            return ZoomPhoto({**details, "elapsed_seconds": time.monotonic() - start})

        confirmed = None
        if stage == "arrival" and self._outbound is not None:
            if candidate and candidate["received_monotonic"] < stopped_at:
                details["candidate_seconds"] = candidate["received_monotonic"] - self._outbound
                if self._point:
                    details["first_potential_seconds"] = candidate["first_potential_seconds"]
                if not self._point and await _confirmed_candidate(candidate, frame, deadline):
                    confirmed = candidate
            details.update(candidate_confirmed=confirmed is not None, usable_seconds=time.monotonic() - self._outbound)
        details["elapsed_seconds"] = time.monotonic() - start
        return ZoomPhoto(details, frame, confirmed, comparison)
