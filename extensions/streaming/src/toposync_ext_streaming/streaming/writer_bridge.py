from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Literal

import numpy

from ..api.models import (
    EXTENSION_ID,
    StreamingEngineSettings,
    StreamingExtensionSettings,
    list_path_read_auth_for_host,
    normalize_server_id,
    normalize_streaming_settings,
)
from .engine_manager import MediaMtxEngineManager
from .camera_ingest import (
    CameraIngestDefinition,
    build_camera_ingest_definitions,
    build_camera_ingest_path_auth,
    build_camera_ingest_path_configs,
    camera_source_credentials,
    camera_source_key,
    camera_source_rtsp_url,
    iter_camera_devices_from_app_settings,
    resolve_camera_video_source,
    rtsp_url_with_auth,
)
from .ingest_auth import CameraIngestCredentialStore
from .mediamtx_api_client import MediaMtxApiClient
from .mediamtx_config import MediaMTXPathAuth, normalize_path_slug
from .placeholder import get_placeholder_frame
from .publisher_manager import (
    PublisherEncodingSettings,
    PublisherEncoderPolicy,
    PublisherInputSettings,
    PublisherManager,
    PublisherOutput,
)
from .resize import resize_frame_contain
from .runtime_state import SelectedWriterFrame, TransmissionRuntimeState


@dataclass(frozen=True, slots=True)
class ResolvedOutputTarget:
    output_key: str
    output_id: str
    transmission_id: str
    arbitration_mode: str
    protocol: str
    quality_profile_id: str | None
    publish_path: str
    placeholder_mode: str
    width: int
    height: int
    fps: float
    bitrate_kbps: int | None
    latency_profile: str
    encoder_mode: str
    resize_mode: str
    stale_after_seconds: float
    placeholder_after_seconds: float


@dataclass(frozen=True, slots=True)
class WriterBypassCandidate:
    writer_id: str
    transmission_id: str
    camera_id: str | None
    source_id: str
    source_rtsp_url: str
    source_fps: float | None
    source_backend: str
    bypass_mode: str


class StreamWriterBridge:
    def __init__(
        self,
        *,
        config_store,
        engine_manager: MediaMtxEngineManager,
        runtime_state: TransmissionRuntimeState,
        publisher_manager: PublisherManager,
        logger: logging.Logger,
        tick_interval_s: float = 0.1,
        settings_refresh_s: float = 1.0,
        viewer_refresh_s: float = 1.0,
        on_demand_enabled: bool = True,
        on_demand_stop_debounce_s: float = 3.0,
        on_demand_prime_ttl_s: float = 60.0,
        monotonic: Callable[[], float] | None = None,
        host_server_id: str = "local",
        mediamtx_api_client: MediaMtxApiClient | None = None,
        services: Any | None = None,
    ) -> None:
        self._config_store = config_store
        self._engine_manager = engine_manager
        self._runtime_state = runtime_state
        self._publisher_manager = publisher_manager
        self._logger = logger
        self._tick_interval_s = max(0.02, float(tick_interval_s))
        self._settings_refresh_s = max(0.2, float(settings_refresh_s))
        self._viewer_refresh_s = max(0.2, float(viewer_refresh_s))
        self._on_demand_enabled = bool(on_demand_enabled)
        self._on_demand_stop_debounce_s = max(0.5, float(on_demand_stop_debounce_s))
        self._on_demand_prime_ttl_s = min(120.0, max(1.0, float(on_demand_prime_ttl_s)))
        self._monotonic = monotonic or time.monotonic
        self._host_server_id = normalize_server_id(host_server_id)
        self._mediamtx_api_client = mediamtx_api_client or MediaMtxApiClient(engine_manager=engine_manager)
        self._services = services

        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._next_due_by_publisher: dict[str, float] = {}
        self._idle_since_by_publisher: dict[str, float] = {}
        self._last_settings_load_monotonic = 0.0
        self._cached_engine: StreamingEngineSettings | None = None
        self._cached_targets: tuple[ResolvedOutputTarget, ...] = ()
        self._cached_path_auth_by_path: dict[str, tuple[str, str] | MediaMTXPathAuth] = {}
        self._cached_camera_ingest_by_id: dict[str, CameraIngestDefinition] = {}
        self._cached_camera_ingest_path_configs: dict[str, dict[str, Any]] = {}
        self._ingest_credential_store: CameraIngestCredentialStore | None = None
        self._enable_bypass = bool(int(str(os.getenv("TOPOSYNC_STREAMING_ENABLE_BYPASS", "0") or "0").strip() or "0"))
        self._cached_bypass_by_writer: dict[str, WriterBypassCandidate] = {}
        self._cached_viewer_count_by_path: dict[str, int] = {}
        self._last_viewer_load_monotonic = 0.0
        self._bypass_mode_by_publisher: dict[str, str] = {}
        self._demand_started_by_publisher: dict[str, float] = {}
        self._primed_demand_until_by_publisher: dict[str, float] = {}
        # Synthetic demand derived from MediaMTX logs for external RTSP clients that get 404 when there is no
        # publisher yet. Keep a short window to allow client retries to succeed.
        self._no_stream_hint_until_by_path: dict[str, float] = {}
        self._mediamtx_log_path: str | None = None
        self._mediamtx_log_offset: int = 0
        self._mediamtx_log_remainder: str = ""
        self._last_log_scan_monotonic: float = 0.0
        self._last_engine_start_error_key: str = ""
        self._last_engine_start_error_monotonic: float = 0.0

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._run_loop(), name="streaming.writer_bridge")

    async def stop(self) -> None:
        self._stop_event.set()
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                self._logger.exception("Streaming writer bridge stopped with error")

        self._next_due_by_publisher.clear()
        self._idle_since_by_publisher.clear()
        self._cached_viewer_count_by_path.clear()
        self._last_viewer_load_monotonic = 0.0
        self._bypass_mode_by_publisher.clear()
        self._demand_started_by_publisher.clear()
        self._primed_demand_until_by_publisher.clear()
        self._no_stream_hint_until_by_path.clear()
        self._mediamtx_log_path = None
        self._mediamtx_log_offset = 0
        self._mediamtx_log_remainder = ""
        self._last_log_scan_monotonic = 0.0
        await self._runtime_state.prune_output_viewers(set())
        await self._publisher_manager.stop_all()

    async def snapshot(self) -> dict[str, Any]:
        return {
            "targets": [
                {
                    "output_key": target.output_key,
                    "output_id": target.output_id,
                    "transmission_id": target.transmission_id,
                    "arbitration_mode": target.arbitration_mode,
                    "protocol": target.protocol,
                    "quality_profile_id": target.quality_profile_id,
                    "publish_path": target.publish_path,
                    "placeholder_mode": target.placeholder_mode,
                    "width": target.width,
                    "height": target.height,
                    "fps": target.fps,
                    "bitrate_kbps": target.bitrate_kbps,
                    "latency_profile": target.latency_profile,
                    "encoder_mode": target.encoder_mode,
                    "resize_mode": target.resize_mode,
                    "stale_after_seconds": target.stale_after_seconds,
                    "placeholder_after_seconds": target.placeholder_after_seconds,
                }
                for target in self._cached_targets
            ],
            "path_auth_by_path": sorted(self._cached_path_auth_by_path.keys()),
            "bypass_writers": {
                writer_id: {
                    "transmission_id": candidate.transmission_id,
                    "camera_id": candidate.camera_id,
                    "source_id": candidate.source_id,
                    "source_backend": candidate.source_backend,
                    "source_rtsp_url": _redact_url_userinfo(candidate.source_rtsp_url),
                    "source_fps": candidate.source_fps,
                    "bypass_mode": candidate.bypass_mode,
                }
                for writer_id, candidate in self._cached_bypass_by_writer.items()
            },
            "publisher": await self._publisher_manager.snapshot(),
            "runtime": await self._runtime_state.snapshot(),
            "host_server_id": self._host_server_id,
            "primed_demand_until_by_publisher": {
                publisher_id: float(until_monotonic)
                for publisher_id, until_monotonic in self._primed_demand_until_by_publisher.items()
            },
            "enable_bypass": bool(self._enable_bypass),
        }

    async def prime_transmission_demand(
        self,
        transmission_id: str,
        *,
        ttl_s: float | None = None,
        output_id: str | None = None,
        quality_profile_id: str | None = None,
    ) -> int:
        normalized_transmission_id = _as_str(transmission_id)
        if not normalized_transmission_id:
            return 0
        selected_output_id = _as_str(output_id)
        selected_profile_id = _as_str(quality_profile_id)

        now_monotonic = self._monotonic()
        ttl = self._on_demand_prime_ttl_s if ttl_s is None else min(1800.0, max(1.0, float(ttl_s)))
        _engine_settings, targets, _path_auth, _bypass, _ingest, _ingest_configs = await self._load_settings(now_monotonic)

        primed_publishers: set[str] = set()
        until_monotonic = now_monotonic + ttl
        for target in targets:
            if target.transmission_id != normalized_transmission_id:
                continue
            if selected_output_id and target.output_id != selected_output_id:
                continue
            if selected_profile_id and target.quality_profile_id != selected_profile_id:
                continue
            publisher_id = _publisher_id_for_target(target)
            previous_until = float(self._primed_demand_until_by_publisher.get(publisher_id, 0.0))
            if previous_until <= now_monotonic:
                self._demand_started_by_publisher[publisher_id] = now_monotonic
            if until_monotonic > previous_until:
                self._primed_demand_until_by_publisher[publisher_id] = until_monotonic
            primed_publishers.add(publisher_id)
        return len(primed_publishers)

    async def get_transmission_demand_snapshot(
        self,
        transmission_id: str,
        *,
        output_id: str | None = None,
        quality_profile_id: str | None = None,
    ) -> dict[str, Any]:
        normalized_transmission_id = _as_str(transmission_id)
        if not normalized_transmission_id:
            return {
                "transmission_id": "",
                "demand_active": False,
                "reason": "missing_transmission_id",
                "viewer_count_total": 0,
                "primed": False,
                "hint_active": False,
                "matched_outputs": 0,
                "outputs": [],
            }

        selected_output_id = _as_str(output_id)
        selected_profile_id = _as_str(quality_profile_id)
        now_monotonic = self._monotonic()
        _engine_settings, targets, _path_auth, _bypass, _ingest, _ingest_configs = await self._load_settings(now_monotonic)
        viewer_count_by_output = await self._runtime_state.get_viewer_count_by_output()

        outputs: list[dict[str, Any]] = []
        viewer_count_total = 0
        oldest_demand_age: float | None = None
        primed = False
        hint_active = False
        matched_outputs = 0

        for target in targets:
            if target.transmission_id != normalized_transmission_id:
                continue
            if selected_output_id and target.output_id != selected_output_id:
                continue
            if selected_profile_id and target.quality_profile_id != selected_profile_id:
                continue

            matched_outputs += 1
            publisher_id = _publisher_id_for_target(target)
            viewer_count = max(0, int(viewer_count_by_output.get(target.output_key, 0)))
            viewer_count_total += viewer_count
            primed_until = float(self._primed_demand_until_by_publisher.get(publisher_id, 0.0))
            hint_until = float(self._no_stream_hint_until_by_path.get(target.publish_path, 0.0))
            output_primed = primed_until > now_monotonic
            output_hint = hint_until > now_monotonic
            if output_primed:
                age = now_monotonic - self._demand_started_by_publisher[publisher_id]
                oldest_demand_age = max(oldest_demand_age or 0.0, age)
            primed = primed or output_primed
            hint_active = hint_active or output_hint
            outputs.append(
                {
                    "output_key": target.output_key,
                    "output_id": target.output_id,
                    "quality_profile_id": target.quality_profile_id or "",
                    "publisher_id": publisher_id,
                    "publish_path": target.publish_path,
                    "viewer_count": viewer_count,
                    "primed": output_primed,
                    "primed_expires_in_seconds": max(0.0, primed_until - now_monotonic),
                    "hint_active": output_hint,
                }
            )

        demand_active = viewer_count_total > 0 or primed or hint_active
        if matched_outputs <= 0:
            reason = "no_matching_outputs"
        elif viewer_count_total > 0:
            reason = "viewer_count"
        elif primed:
            reason = "heartbeat_lease"
        elif hint_active:
            reason = "engine_no_stream_hint"
        else:
            reason = "no_active_demand"

        return {
            "transmission_id": normalized_transmission_id,
            "output_id": selected_output_id,
            "quality_profile_id": selected_profile_id,
            "demand_active": demand_active,
            "demand_signal": demand_active,
            "reason": reason,
            "viewer_count_total": viewer_count_total,
            "primed": primed,
            "active_demand_age_seconds": oldest_demand_age,
            "hint_active": hint_active,
            "matched_outputs": matched_outputs,
            "outputs": outputs,
        }

    async def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            tick_started = self._monotonic()
            next_tick = tick_started + self._tick_interval_s
            try:
                await self._tick_once(tick_started)
            except asyncio.CancelledError:
                raise
            except Exception:
                self._logger.exception("Streaming writer bridge tick failed")
            else:
                # The maintenance interval must not cap a live output's cadence.
                # Wake for its next frame deadline, while idle and RTSP-pull outputs
                # retain ordinary polling. Late work never queues a catch-up burst.
                for publisher_id, due_at in self._next_due_by_publisher.items():
                    if publisher_id in self._idle_since_by_publisher:
                        continue
                    if self._bypass_mode_by_publisher.get(publisher_id) == "on":
                        continue
                    next_tick = min(next_tick, due_at)
            sleep_s = max(0.01, next_tick - self._monotonic())
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=sleep_s)
            except TimeoutError:
                continue

    async def _tick_once(self, now_monotonic: float) -> None:
        engine_settings, targets, path_auth_by_path, bypass_by_writer, camera_ingest_by_id, camera_ingest_path_configs = (
            await self._load_settings(now_monotonic)
        )

        if not engine_settings.enabled:
            await self._publisher_manager.stop_all()
            self._next_due_by_publisher.clear()
            self._idle_since_by_publisher.clear()
            self._bypass_mode_by_publisher.clear()
            self._no_stream_hint_until_by_path.clear()
            self._mediamtx_log_path = None
            self._mediamtx_log_offset = 0
            self._mediamtx_log_remainder = ""
            self._last_log_scan_monotonic = 0.0
            # Authorized pipeline previews do not depend on the external streaming engine.
            await self._runtime_state.prune_transmissions({target.transmission_id for target in targets})
            await self._runtime_state.prune_output_viewers(set())
            return

        desired_output_keys = {target.output_key for target in targets}
        desired_publisher_ids = {_publisher_id_for_target(target) for target in targets}
        desired_transmission_ids = {target.transmission_id for target in targets}
        await self._runtime_state.prune_transmissions(desired_transmission_ids)

        desired_engine_paths: list[str] = []
        for target in targets:
            desired_engine_paths.append(target.publish_path)
        for item in camera_ingest_by_id.values():
            desired_engine_paths.append(item.path_slug)

        try:
            engine_status = await self._engine_manager.ensure_running(
                engine_settings,
                engine_paths=desired_engine_paths,
                path_auth=path_auth_by_path,
                path_configs=camera_ingest_path_configs,
            )
        except Exception as exc:
            # Don't spam stack traces for a common operational error (ports in use, stale processes).
            # Surface a clear hint on stdout and keep the bridge loop running.
            last_error = ""
            log_path = ""
            try:
                status = await self._engine_manager.get_status()
                last_error = str(getattr(status, "last_error", "") or "").strip()
                log_path = str(getattr(status, "log_path", "") or "").strip()
            except Exception:
                status = None  # noqa: F841

            hint = last_error or str(exc)
            key = f"{hint}|{log_path}"
            now_monotonic = float(now_monotonic)
            if key != self._last_engine_start_error_key or (now_monotonic - self._last_engine_start_error_monotonic) > 10.0:
                self._last_engine_start_error_key = key
                self._last_engine_start_error_monotonic = now_monotonic
                suffix = f" (log: {log_path})" if log_path else ""
                self._logger.error("Streaming engine (MediaMTX) failed to start%s: %s", suffix, hint)
                self._logger.error(
                    "This is usually caused by stale instances or ports already in use. "
                    "If you recently restarted/crashed, check for old processes and stop them. "
                    "You can also try the Engine -> Reclaim action in the Streaming settings UI.",
                )
            return

        if not desired_output_keys:
            await self._publisher_manager.stop_all()
            self._next_due_by_publisher.clear()
            self._idle_since_by_publisher.clear()
            self._bypass_mode_by_publisher.clear()
            self._no_stream_hint_until_by_path.clear()
            self._mediamtx_log_path = None
            self._mediamtx_log_offset = 0
            self._mediamtx_log_remainder = ""
            self._last_log_scan_monotonic = 0.0
            await self._runtime_state.prune_transmissions(set())
            await self._runtime_state.prune_output_viewers(set())
            return

        arbitration_by_transmission: dict[str, str] = {}
        for target in targets:
            arbitration_by_transmission.setdefault(target.transmission_id, str(target.arbitration_mode or "priority_latest"))
        for transmission_id, arbitration_mode in arbitration_by_transmission.items():
            await self._runtime_state.set_transmission_arbitration(
                transmission_id=transmission_id,
                arbitration_mode=arbitration_mode,
            )
        await self._scan_engine_logs_for_no_stream_demand(engine_status, now_monotonic)
        viewer_count_by_path = await self._load_viewer_count_by_path(now_monotonic)

        publisher_rep_by_id: dict[str, ResolvedOutputTarget] = {}
        output_targets_by_publisher: dict[str, list[ResolvedOutputTarget]] = {}
        publisher_count_by_transmission: dict[str, int] = {}
        for target in targets:
            publisher_id = _publisher_id_for_target(target)
            output_targets_by_publisher.setdefault(publisher_id, []).append(target)
            if publisher_id not in publisher_rep_by_id:
                publisher_rep_by_id[publisher_id] = target

        for publisher_id, rep in publisher_rep_by_id.items():
            publisher_count_by_transmission[rep.transmission_id] = publisher_count_by_transmission.get(rep.transmission_id, 0) + 1

        selected_by_transmission: dict[str, SelectedWriterFrame] = {}
        for publisher_id, target in publisher_rep_by_id.items():
            viewer_count = max(0, int(viewer_count_by_path.get(target.publish_path, 0)))
            primed_until = float(self._primed_demand_until_by_publisher.get(publisher_id, 0.0))
            demand_primed = primed_until > now_monotonic
            hint_until = float(self._no_stream_hint_until_by_path.get(target.publish_path, 0.0))
            demand_hint = hint_until > now_monotonic
            for output_target in output_targets_by_publisher.get(publisher_id, []):
                await self._runtime_state.update_output_viewer_count(
                    output_key=output_target.output_key,
                    transmission_id=output_target.transmission_id,
                    viewer_count=viewer_count,
                )

            if self._on_demand_enabled and viewer_count <= 0 and not demand_primed and not demand_hint:
                idle_since = self._idle_since_by_publisher.get(publisher_id)
                if idle_since is None:
                    self._idle_since_by_publisher[publisher_id] = now_monotonic
                elif (now_monotonic - idle_since) >= self._on_demand_stop_debounce_s:
                    await self._publisher_manager.stop_publisher(publisher_id)
                    self._next_due_by_publisher.pop(publisher_id, None)
                    self._maybe_log_bypass_state(publisher_id, mode="off", details="viewer_count=0")
                continue

            self._idle_since_by_publisher.pop(publisher_id, None)

            selected = selected_by_transmission.get(target.transmission_id)
            if selected is None:
                selected = await self._runtime_state.get_selected_writer_frame(
                    target.transmission_id,
                    stale_after_s=target.stale_after_seconds,
                    placeholder_after_s=target.placeholder_after_seconds,
                )
                selected_by_transmission[target.transmission_id] = selected

            bypass_candidate = None
            if selected.writer_id:
                bypass_candidate = bypass_by_writer.get(selected.writer_id)

            publish_url = await self._engine_manager.get_publish_url_for_path(target.publish_path, host="127.0.0.1")
            input_settings = PublisherInputSettings()
            bypass_block_reason = "no_simple_candidate"
            if bypass_candidate is not None:
                if not self._enable_bypass:
                    bypass_block_reason = "disabled"
                    bypass_candidate = None
                elif selected.stale or selected.placeholder_active:
                    bypass_block_reason = "selected_frame_stale"
                    bypass_candidate = None
                # Bypass pulls RTSP directly from the camera and should be enabled only when there is a single
                # publisher per transmission. Otherwise we'd need fan-out from one pull to multiple publishes.
                elif int(publisher_count_by_transmission.get(target.transmission_id, 1)) > 1:
                    bypass_block_reason = "multi_publisher_transmission"
                    bypass_candidate = None
                else:
                    bypass_block_reason = ""

            if bypass_candidate is not None:
                resolved_rtsp_url, ingest_detail = await self._resolve_bypass_rtsp_url(
                    bypass_candidate,
                    camera_ingest_by_id=camera_ingest_by_id,
                )
                if not resolved_rtsp_url:
                    bypass_block_reason = ingest_detail or "ingest_policy_blocking"
                    bypass_candidate = None

            if bypass_candidate is not None:
                input_settings = PublisherInputSettings(
                    mode="rtsp_pull",
                    rtsp_url=resolved_rtsp_url,
                    source_fps=bypass_candidate.source_fps,
                )
                self._maybe_log_bypass_state(
                    publisher_id,
                    mode="on",
                    details=(
                        f"writer={bypass_candidate.writer_id} "
                        f"backend={bypass_candidate.source_backend} "
                        f"mode={bypass_candidate.bypass_mode} source={ingest_detail}"
                    ),
                )
            else:
                self._maybe_log_bypass_state(publisher_id, mode="off", details=bypass_block_reason)

            await self._publisher_manager.start_publisher(
                output=PublisherOutput(
                    output_id=publisher_id,
                    transmission_id=target.transmission_id,
                    protocol="all",
                ),
                engine_path=target.publish_path,
                publish_url=publish_url,
                encoding_settings=PublisherEncodingSettings(
                    width=target.width,
                    height=target.height,
                    fps=target.fps,
                    bitrate_kbps=target.bitrate_kbps,
                    latency_profile=_resolve_latency_profile(target.latency_profile),
                    prefer_hardware=_effective_encoder_mode(engine_settings, target) == "auto",
                    encoder_mode=_effective_encoder_mode(engine_settings, target),
                ),
                input_settings=input_settings,
                encoder_policy=_publisher_encoder_policy(engine_settings),
            )

            due_at = self._next_due_by_publisher.get(publisher_id, 0.0)
            if now_monotonic < due_at:
                continue

            if bypass_candidate is not None:
                self._next_due_by_publisher[publisher_id] = now_monotonic + (1.0 / max(1.0, target.fps))
                continue

            frame = self._resolve_frame_for_output(selected, target)
            await self._publisher_manager.submit_frame(publisher_id, frame)
            self._next_due_by_publisher[publisher_id] = now_monotonic + (1.0 / max(1.0, target.fps))

        await self._publisher_manager.stop_missing(desired_publisher_ids)
        await self._runtime_state.prune_output_viewers(desired_output_keys)

        for publisher_id in list(self._next_due_by_publisher.keys()):
            if publisher_id not in desired_publisher_ids:
                self._next_due_by_publisher.pop(publisher_id, None)
                self._bypass_mode_by_publisher.pop(publisher_id, None)
        for publisher_id in list(self._idle_since_by_publisher.keys()):
            if publisher_id not in desired_publisher_ids:
                self._idle_since_by_publisher.pop(publisher_id, None)
        for publisher_id in list(self._primed_demand_until_by_publisher.keys()):
            until_monotonic = float(self._primed_demand_until_by_publisher.get(publisher_id, 0.0))
            if publisher_id not in desired_publisher_ids or until_monotonic <= now_monotonic:
                self._primed_demand_until_by_publisher.pop(publisher_id, None)
                self._demand_started_by_publisher.pop(publisher_id, None)

        for path_slug in list(self._no_stream_hint_until_by_path.keys()):
            until_monotonic = float(self._no_stream_hint_until_by_path.get(path_slug, 0.0))
            if until_monotonic <= now_monotonic:
                self._no_stream_hint_until_by_path.pop(path_slug, None)

    async def _resolve_bypass_rtsp_url(
        self,
        candidate: WriterBypassCandidate,
        *,
        camera_ingest_by_id: dict[str, CameraIngestDefinition],
    ) -> tuple[str, str]:
        camera_id = str(candidate.camera_id or "").strip()
        if not camera_id:
            return candidate.source_rtsp_url, "direct"

        call = getattr(self._services, "call", None)
        if callable(call):
            try:
                resolution = await call(
                    "streaming.ingest.resolve_camera_source",
                    camera_id=camera_id,
                    source_id=str(candidate.source_id or "").strip(),
                    consumer_server_id=self._host_server_id,
                )
            except KeyError:
                resolution = None
            except Exception as exc:  # noqa: BLE001
                self._logger.warning(
                    "Streaming bypass failed to resolve camera ingest policy for camera '%s': %s",
                    camera_id,
                    exc,
                )
                return "", "ingest_policy_error"
            if isinstance(resolution, dict):
                blocking_errors = resolution.get("blocking_errors")
                if isinstance(blocking_errors, list) and blocking_errors:
                    self._logger.warning(
                        "Streaming bypass disabled for camera '%s': %s",
                        camera_id,
                        "; ".join(str(item) for item in blocking_errors[:3]),
                    )
                    return "", "ingest_policy_blocking"
                resolved = str(resolution.get("rtsp_url") or "").strip()
                if resolved:
                    source_kind = "ingest" if bool(resolution.get("used_ingest")) else "direct"
                    centralizer = str(resolution.get("centralizer_server_id") or "").strip()
                    suffix = f":{centralizer}" if centralizer else ""
                    return resolved, f"{source_kind}{suffix}"
                return "", "ingest_policy_empty"

        ingest = camera_ingest_by_id.get(camera_source_key(camera_id, candidate.source_id))
        if ingest is not None:
            url = await self._engine_manager.get_read_url_for_path(ingest.path_slug, host="127.0.0.1")
            return url, f"ingest:{ingest.host_server_id}"
        return "", "ingest_resolver_unavailable"

    def _resolve_frame_for_output(self, selected: SelectedWriterFrame, target: ResolvedOutputTarget) -> numpy.ndarray:
        if selected.placeholder_active:
            return get_placeholder_frame(target.width, target.height, mode=target.placeholder_mode)

        frame = selected.frame
        if frame is None:
            return get_placeholder_frame(target.width, target.height, mode=target.placeholder_mode)

        if target.resize_mode == "contain":
            return resize_frame_contain(frame, target.width, target.height)

        source = numpy.asarray(frame)
        if source.shape[1] == target.width and source.shape[0] == target.height:
            return numpy.ascontiguousarray(source)
        return resize_frame_contain(source, target.width, target.height)

    async def _load_settings(
        self,
        now_monotonic: float,
    ) -> tuple[
        StreamingEngineSettings,
        tuple[ResolvedOutputTarget, ...],
        dict[str, tuple[str, str] | MediaMTXPathAuth],
        dict[str, WriterBypassCandidate],
        dict[str, CameraIngestDefinition],
        dict[str, dict[str, Any]],
    ]:
        if (
            self._cached_engine is not None
            and self._cached_targets is not None
            and (now_monotonic - self._last_settings_load_monotonic) < self._settings_refresh_s
        ):
            return (
                self._cached_engine,
                self._cached_targets,
                dict(self._cached_path_auth_by_path),
                dict(self._cached_bypass_by_writer),
                dict(self._cached_camera_ingest_by_id),
                dict(self._cached_camera_ingest_path_configs),
            )

        settings = await self._config_store.get_settings()
        raw = settings.extensions.get(EXTENSION_ID, None)
        normalized = normalize_streaming_settings(raw)
        normalized_settings = StreamingExtensionSettings.model_validate(normalized)

        engine_settings = StreamingEngineSettings.model_validate(normalized_settings.engine.model_dump(mode="python"))
        transmissions = [item.model_dump(mode="python") for item in normalized_settings.transmissions]
        stale_policy = normalized_settings.stale_policy
        targets = _resolve_output_targets(
            transmissions,
            host_server_id=self._host_server_id,
            stale_after_s=stale_policy.stale_after_seconds,
            placeholder_after_s=stale_policy.placeholder_after_seconds,
        )

        path_auth_by_path: dict[str, tuple[str, str] | MediaMTXPathAuth] = dict(
            list_path_read_auth_for_host(normalized_settings, host_server_id=self._host_server_id)
        )
        camera_ingest_by_id = build_camera_ingest_definitions(
            app_settings=settings,
            ingest_settings=normalized_settings.camera_ingest,
            host_server_id=self._host_server_id,
        )
        if camera_ingest_by_id:
            path_auth_by_path.update(
                build_camera_ingest_path_auth(
                    camera_ingest_by_id,
                    credentials=self._get_ingest_credential_store().load_or_create(),
                    ingest_settings=normalized_settings.camera_ingest,
                )
            )
        camera_ingest_path_configs = build_camera_ingest_path_configs(camera_ingest_by_id)
        bypass_by_writer: dict[str, WriterBypassCandidate] = {}
        if self._enable_bypass:
            bypass_by_writer = await self._resolve_bypass_candidates(settings)

        self._cached_engine = engine_settings
        self._cached_targets = tuple(targets)
        self._cached_path_auth_by_path = dict(path_auth_by_path)
        self._cached_bypass_by_writer = dict(bypass_by_writer)
        self._cached_camera_ingest_by_id = dict(camera_ingest_by_id)
        self._cached_camera_ingest_path_configs = dict(camera_ingest_path_configs)
        self._last_settings_load_monotonic = now_monotonic
        return (
            self._cached_engine,
            self._cached_targets,
            dict(self._cached_path_auth_by_path),
            dict(self._cached_bypass_by_writer),
            dict(self._cached_camera_ingest_by_id),
            dict(self._cached_camera_ingest_path_configs),
        )

    async def _load_viewer_count_by_path(self, now_monotonic: float) -> dict[str, int]:
        if (now_monotonic - self._last_viewer_load_monotonic) < self._viewer_refresh_s:
            return self._cached_viewer_count_by_path

        try:
            payload = await self._mediamtx_api_client.get_viewer_count_by_path()
            normalized = {
                normalize_path_slug(path, fallback=""): max(0, int(viewer_count))
                for path, viewer_count in payload.items()
                if normalize_path_slug(path, fallback="")
            }
            self._cached_viewer_count_by_path = normalized
        except Exception:
            self._logger.exception("Failed to refresh MediaMTX viewer counts")
        finally:
            self._last_viewer_load_monotonic = now_monotonic

        return self._cached_viewer_count_by_path

    def _get_ingest_credential_store(self) -> CameraIngestCredentialStore:
        if self._ingest_credential_store is not None:
            return self._ingest_credential_store
        paths = getattr(self._config_store, "paths", None)
        data_dir = getattr(paths, "data_dir", None)
        if data_dir is None:
            data_dir = Path(os.getenv("TOPOSYNC_DATA_DIR") or ".toposync-data")
        self._ingest_credential_store = CameraIngestCredentialStore(data_dir=Path(data_dir))
        return self._ingest_credential_store

    async def _scan_engine_logs_for_no_stream_demand(self, engine_status: Any, now_monotonic: float) -> None:
        """Update synthetic demand by scanning the MediaMTX logs.

        MediaMTX closes RTSP connections quickly with "no stream is available" when there is no publisher.
        That keeps viewer_count at 0 and prevents on-demand from starting. We treat these events as a short-lived
        demand hint so external clients (ffplay/VLC) can retry and connect.
        """
        if not self._on_demand_enabled:
            return

        # Avoid excessive I/O.
        if (now_monotonic - float(self._last_log_scan_monotonic or 0.0)) < 0.5:
            return
        self._last_log_scan_monotonic = float(now_monotonic)

        log_path = str(getattr(engine_status, "log_path", "") or "").strip()
        if not log_path:
            return

        if log_path != self._mediamtx_log_path:
            self._mediamtx_log_path = log_path
            self._mediamtx_log_remainder = ""
            # Start at EOF to ignore old history.
            try:
                self._mediamtx_log_offset = int(os.path.getsize(log_path))
            except Exception:
                self._mediamtx_log_offset = 0

        try:
            with open(log_path, "rb") as handle:
                handle.seek(max(0, int(self._mediamtx_log_offset)))
                chunk = handle.read(256 * 1024)
        except Exception:
            return

        if not chunk:
            return

        self._mediamtx_log_offset += len(chunk)

        text = chunk.decode("utf-8", errors="ignore")
        if self._mediamtx_log_remainder:
            text = f"{self._mediamtx_log_remainder}{text}"
            self._mediamtx_log_remainder = ""

        # If the chunk ends mid-line, keep the remainder for the next scan.
        if text and not text.endswith("\n"):
            parts = text.splitlines(keepends=True)
            if parts and not parts[-1].endswith("\n"):
                self._mediamtx_log_remainder = parts[-1]
                text = "".join(parts[:-1])

        if not text:
            return

        pattern = re.compile(r"no stream is available on path '([^']+)'")
        hint_ttl_s = 4.0
        until_monotonic = float(now_monotonic) + hint_ttl_s

        for line in text.splitlines():
            match = pattern.search(line)
            if not match:
                continue
            path_slug = normalize_path_slug(match.group(1), fallback="")
            if not path_slug:
                continue
            previous = float(self._no_stream_hint_until_by_path.get(path_slug, 0.0))
            if until_monotonic > previous:
                self._no_stream_hint_until_by_path[path_slug] = until_monotonic

    async def _resolve_bypass_candidates(self, app_settings) -> dict[str, WriterBypassCandidate]:  # noqa: ANN001
        list_pipelines = getattr(self._config_store, "list_pipelines", None)
        if not callable(list_pipelines):
            return {}

        try:
            pipelines = await list_pipelines()
        except Exception:
            self._logger.exception("Failed to list pipelines for streaming bypass analysis")
            return {}

        camera_by_id: dict[str, dict[str, Any]] = {}
        for item in iter_camera_devices_from_app_settings(app_settings):
            camera_id = str(item.get("id") or "").strip()
            if camera_id:
                camera_by_id[camera_id] = item

        resolved: dict[str, WriterBypassCandidate] = {}
        for pipeline in pipelines:
            pipeline_name = str(getattr(pipeline, "name", "") or "").strip()
            if not pipeline_name:
                continue
            if not bool(getattr(pipeline, "enabled", True)):
                continue
            processing_server_id = normalize_server_id(getattr(pipeline, "processing_server_id", "local"))
            if processing_server_id != self._host_server_id:
                continue

            graph = getattr(pipeline, "graph", None)
            if not isinstance(graph, dict):
                continue

            by_node_id, incoming_by_target, outgoing_by_source = _parse_graph_topology(graph)
            if not by_node_id:
                continue

            for node_id, node in by_node_id.items():
                operator = str(node.get("operator") or "").strip()
                if operator != "stream.publish_video":
                    continue
                config = node.get("config") if isinstance(node.get("config"), dict) else {}
                bypass_mode = str(config.get("bypass_mode") or "auto").strip().lower()
                if bypass_mode not in {"auto", "force_on", "force_off"}:
                    bypass_mode = "auto"
                if bypass_mode == "force_off":
                    continue

                chain = _resolve_simple_chain(
                    target_stream_node_id=node_id,
                    by_node_id=by_node_id,
                    incoming_by_target=incoming_by_target,
                    outgoing_by_source=outgoing_by_source,
                )
                if chain is None:
                    continue

                source_rtsp_url, source_fps, source_backend, camera_id, source_id = _resolve_chain_rtsp_source(
                    camera_node=chain["camera_node"],
                    camera_by_id=camera_by_id,
                )
                if not source_rtsp_url:
                    continue

                writer_id = f"{pipeline_name}:{node_id}"
                transmission_id = str(config.get("transmission_id") or "").strip()
                if not transmission_id:
                    continue
                reduced_fps = chain.get("fps_limit")
                if reduced_fps is not None and source_fps is not None:
                    source_fps = min(float(source_fps), float(reduced_fps))
                elif reduced_fps is not None:
                    source_fps = float(reduced_fps)

                resolved[writer_id] = WriterBypassCandidate(
                    writer_id=writer_id,
                    transmission_id=transmission_id,
                    camera_id=str(camera_id or "").strip() or None,
                    source_id=str(source_id or "").strip(),
                    source_rtsp_url=source_rtsp_url,
                    source_fps=float(source_fps) if source_fps else None,
                    source_backend=str(source_backend or "auto"),
                    bypass_mode=bypass_mode,
                )
        return resolved

    def _maybe_log_bypass_state(self, publisher_id: str, *, mode: str, details: str) -> None:
        normalized_mode = "on" if mode == "on" else "off"
        previous = self._bypass_mode_by_publisher.get(publisher_id)
        if previous == normalized_mode:
            return
        self._bypass_mode_by_publisher[publisher_id] = normalized_mode
        log_info = getattr(self._logger, "info", None)
        if not callable(log_info):
            return
        if normalized_mode == "on":
            log_info("Streaming bypass enabled for publisher '%s' (%s)", publisher_id, details)
        else:
            log_info("Streaming bypass disabled for publisher '%s' (%s)", publisher_id, details)


def _publisher_id_for_target(target: ResolvedOutputTarget) -> str:
    return f"{target.transmission_id}:{target.publish_path}"


def _resolve_output_targets(
    transmissions: list[Any],
    *,
    host_server_id: str,
    stale_after_s: float = 3.0,
    placeholder_after_s: float = 8.0,
) -> list[ResolvedOutputTarget]:
    targets: list[ResolvedOutputTarget] = []
    target_host_server_id = normalize_server_id(host_server_id)
    stale_after = max(0.1, float(stale_after_s))
    placeholder_after = max(stale_after, float(placeholder_after_s))

    for transmission_raw in transmissions:
        if not isinstance(transmission_raw, dict):
            continue
        if not _as_bool(transmission_raw.get("enabled"), default=True):
            continue
        transmission_host_server_id = normalize_server_id(transmission_raw.get("host_server_id"), fallback="local")
        if transmission_host_server_id != target_host_server_id:
            continue

        transmission_id = _as_str(transmission_raw.get("id")) or _as_str(transmission_raw.get("transmission_id"))
        if not transmission_id:
            continue

        base_path = normalize_path_slug(
            _as_str(transmission_raw.get("path"))
            or _as_str(transmission_raw.get("slug"))
            or transmission_id,
        )

        placeholder_mode = _as_str(transmission_raw.get("placeholder")).lower() or "gray"
        if placeholder_mode not in {"gray", "black"}:
            placeholder_mode = "gray"

        arbitration_mode = _as_str(transmission_raw.get("arbitration")).lower() or "priority_latest"
        if arbitration_mode not in {"latest", "priority_latest"}:
            arbitration_mode = "priority_latest"

        outputs_raw = transmission_raw.get("outputs") if isinstance(transmission_raw.get("outputs"), list) else []
        enabled_outputs_raw = [item for item in outputs_raw if isinstance(item, dict) and _as_bool(item.get("enabled"), default=True)]

        if not enabled_outputs_raw:
            enabled_outputs_raw = [
                {
                    "id": "default",
                    "protocol": "rtsp",
                    "enabled": True,
                }
            ]

        output_count = len(enabled_outputs_raw)
        share_publish_path = False
        if output_count > 1:
            encoding_keys: set[tuple[Any, ...]] = set()
            auth_keys: set[tuple[Any, ...]] = set()
            has_direct_path = False

            for output_raw in enabled_outputs_raw:
                direct = normalize_path_slug(_as_str(output_raw.get("path")), fallback="")
                if direct:
                    has_direct_path = True

                width, height = _resolve_resolution(output_raw)
                fps = _resolve_fps(output_raw)
                bitrate_kbps = _resolve_bitrate(output_raw)
                latency_profile = _resolve_latency_profile(output_raw.get("latency_profile"))
                encoder_mode = _resolve_output_encoder_mode(output_raw.get("encoder_mode"))
                resize_mode = _as_str(output_raw.get("resize_mode")).lower() or "contain"
                if resize_mode not in {"contain", "none"}:
                    resize_mode = "contain"
                encoding_keys.add((width, height, round(float(fps), 3), bitrate_kbps, latency_profile, encoder_mode, resize_mode))
                auth_keys.add(_resolve_output_auth_key(output_raw))

            share_publish_path = (not has_direct_path and len(encoding_keys) == 1 and len(auth_keys) == 1)

        for output_raw in enabled_outputs_raw:
            output_id = _as_str(output_raw.get("id")) or "default"
            protocol = _as_str(output_raw.get("protocol")).lower() or "rtsp"
            if protocol not in {"rtsp", "hls", "webrtc", "all"}:
                continue
            quality_profile_id = _as_str(output_raw.get("quality_profile_id")) or None

            width, height = _resolve_resolution(output_raw)
            fps = _resolve_fps(output_raw)
            bitrate_kbps = _resolve_bitrate(output_raw)
            latency_profile = _resolve_latency_profile(output_raw.get("latency_profile"))
            encoder_mode = _resolve_output_encoder_mode(output_raw.get("encoder_mode"))
            resize_mode = _as_str(output_raw.get("resize_mode")).lower() or "contain"
            if resize_mode not in {"contain", "none"}:
                resize_mode = "contain"

            output_path = normalize_path_slug(_as_str(output_raw.get("path")), fallback="")
            if not output_path:
                if share_publish_path or output_count <= 1:
                    output_path = base_path
                else:
                    output_path = normalize_path_slug(f"{base_path}-{output_id}")

            output_key = f"{transmission_id}:{output_id}"

            targets.append(
                ResolvedOutputTarget(
                    output_key=output_key,
                    output_id=output_id,
                    transmission_id=transmission_id,
                    arbitration_mode=arbitration_mode,
                    protocol=protocol,
                    quality_profile_id=quality_profile_id,
                    publish_path=output_path,
                    placeholder_mode=placeholder_mode,
                    width=width,
                    height=height,
                    fps=fps,
                    bitrate_kbps=bitrate_kbps,
                    latency_profile=latency_profile,
                    encoder_mode=encoder_mode,
                    resize_mode=resize_mode,
                    stale_after_seconds=stale_after,
                    placeholder_after_seconds=placeholder_after,
                )
            )

    return targets


def _resolve_output_auth_key(output_raw: dict[str, Any]) -> tuple[Any, ...]:
    auth = output_raw.get("authentication") if isinstance(output_raw.get("authentication"), dict) else {}
    enabled = _as_bool(auth.get("enabled"), default=False)
    if not enabled:
        return (False, "", "")
    username = _as_str(auth.get("username")) or ""
    password = _as_str(auth.get("password")) or ""
    return (True, username, password)


def _resolve_resolution(output_raw: dict[str, Any]) -> tuple[int, int]:
    width = output_raw.get("width")
    height = output_raw.get("height")

    resolution = output_raw.get("resolution") if isinstance(output_raw.get("resolution"), dict) else {}
    if width is None:
        width = resolution.get("width")
    if height is None:
        height = resolution.get("height")

    target_width = max(16, int(width)) if _is_int_like(width) else 1280
    target_height = max(16, int(height)) if _is_int_like(height) else 720
    return target_width, target_height


def _resolve_fps(output_raw: dict[str, Any]) -> float:
    value = output_raw.get("fps_limit")
    if value is None:
        value = output_raw.get("fps")
    if value is None:
        return 12.0
    try:
        fps = float(value)
    except Exception:
        return 12.0
    if not fps or fps <= 0.0:
        return 12.0
    return min(60.0, max(1.0, fps))


def _resolve_bitrate(output_raw: dict[str, Any]) -> int | None:
    value = output_raw.get("bitrate_kbps")
    if value is None:
        return None
    try:
        parsed = int(value)
    except Exception:
        return None
    if parsed <= 0:
        return None
    return min(250_000, max(64, parsed))


def _resolve_latency_profile(value: Any) -> str:
    normalized = str(value or "").strip().lower()
    if normalized in {"normal", "low", "ultra_low"}:
        return normalized
    return "normal"


def _resolve_output_encoder_mode(value: Any) -> str:
    normalized = str(value or "inherit").strip().lower()
    if normalized in {"inherit", "auto", "cpu"}:
        return normalized
    return "inherit"


def _effective_encoder_mode(engine_settings: StreamingEngineSettings, target: ResolvedOutputTarget) -> Literal["auto", "cpu"]:
    if target.encoder_mode == "cpu":
        return "cpu"
    if target.encoder_mode == "auto":
        return "auto"
    mode = str(getattr(getattr(engine_settings, "encoder_policy", None), "mode", "auto") or "auto").strip().lower()
    return "cpu" if mode == "cpu" else "auto"


def _publisher_encoder_policy(engine_settings: StreamingEngineSettings) -> PublisherEncoderPolicy:
    policy = getattr(engine_settings, "encoder_policy", None)
    return PublisherEncoderPolicy(
        mode="cpu" if str(getattr(policy, "mode", "auto") or "auto").strip().lower() == "cpu" else "auto",
        quarantine_enabled=bool(getattr(policy, "quarantine_enabled", True)),
        quarantine_after_restarts=max(1, int(getattr(policy, "quarantine_after_restarts", 2) or 2)),
        quarantine_window_seconds=max(1.0, float(getattr(policy, "quarantine_window_seconds", 600.0) or 600.0)),
        quarantine_duration_seconds=max(1.0, float(getattr(policy, "quarantine_duration_seconds", 3600.0) or 3600.0)),
        max_restarts_per_minute=max(1, int(getattr(policy, "max_restarts_per_minute", 4) or 4)),
    )


def _as_bool(value: Any, *, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"1", "true", "yes", "on"}:
            return True
        if text in {"0", "false", "no", "off"}:
            return False
    return bool(value)


def _as_str(value: Any) -> str:
    return str(value or "").strip()


def _is_int_like(value: Any) -> bool:
    try:
        int(value)
    except Exception:
        return False
    return True


def _parse_graph_topology(
    graph: dict[str, Any],
) -> tuple[dict[str, dict[str, Any]], dict[str, list[str]], dict[str, list[str]]]:
    nodes_raw = graph.get("nodes")
    edges_raw = graph.get("edges")
    nodes = nodes_raw if isinstance(nodes_raw, list) else []
    edges = edges_raw if isinstance(edges_raw, list) else []

    by_node_id: dict[str, dict[str, Any]] = {}
    for item in nodes:
        if not isinstance(item, dict):
            continue
        node_id = str(item.get("id") or "").strip()
        if not node_id:
            continue
        by_node_id[node_id] = item

    incoming_by_target: dict[str, list[str]] = {}
    outgoing_by_source: dict[str, list[str]] = {}
    for edge in edges:
        if not isinstance(edge, dict):
            continue
        source = edge.get("from") if isinstance(edge.get("from"), dict) else {}
        target = edge.get("to") if isinstance(edge.get("to"), dict) else {}
        source_node_id = str(source.get("node") or "").strip()
        target_node_id = str(target.get("node") or "").strip()
        if source_node_id not in by_node_id or target_node_id not in by_node_id:
            continue
        incoming_by_target.setdefault(target_node_id, []).append(source_node_id)
        outgoing_by_source.setdefault(source_node_id, []).append(target_node_id)

    return by_node_id, incoming_by_target, outgoing_by_source


def _resolve_simple_chain(
    *,
    target_stream_node_id: str,
    by_node_id: dict[str, dict[str, Any]],
    incoming_by_target: dict[str, list[str]],
    outgoing_by_source: dict[str, list[str]],
) -> dict[str, Any] | None:
    chain_node_ids = {target_stream_node_id}

    stream_incoming = incoming_by_target.get(target_stream_node_id) or []
    if len(stream_incoming) != 1:
        return None
    upstream_id = stream_incoming[0]
    upstream_node = by_node_id.get(upstream_id)
    if upstream_node is None:
        return None
    upstream_operator = str(upstream_node.get("operator") or "").strip()

    fps_node: dict[str, Any] | None = None
    camera_node: dict[str, Any] | None = None
    fps_limit: float | None = None

    if upstream_operator == "camera.source":
        camera_node = upstream_node
        chain_node_ids.add(upstream_id)
    elif upstream_operator == "core.fps_reducer":
        fps_node = upstream_node
        chain_node_ids.add(upstream_id)
        fps_config = fps_node.get("config") if isinstance(fps_node.get("config"), dict) else {}
        try:
            parsed = float(fps_config.get("target_fps"))
            if parsed > 0:
                fps_limit = parsed
        except Exception:
            fps_limit = None
        fps_incoming = incoming_by_target.get(upstream_id) or []
        if len(fps_incoming) != 1:
            return None
        camera_node = by_node_id.get(fps_incoming[0])
        if camera_node is None:
            return None
        if str(camera_node.get("operator") or "").strip() != "camera.source":
            return None
        chain_node_ids.add(str(camera_node.get("id") or "").strip())
    else:
        return None

    for node_id in chain_node_ids:
        outgoing = outgoing_by_source.get(node_id) or []
        incoming = incoming_by_target.get(node_id) or []
        if node_id == target_stream_node_id:
            if incoming and len(incoming) != 1:
                return None
            continue
        if len(outgoing) != 1:
            return None
        if node_id == str(camera_node.get("id") or "").strip():
            expected_target = str(fps_node.get("id") or "").strip() if fps_node is not None else target_stream_node_id
            if outgoing[0] != expected_target:
                return None
        if fps_node is not None and node_id == str(fps_node.get("id") or "").strip():
            if outgoing[0] != target_stream_node_id:
                return None
            if len(incoming) != 1:
                return None

    if len(chain_node_ids) != len(by_node_id):
        return None
    return {
        "camera_node": camera_node,
        "fps_limit": fps_limit,
    }


def _resolve_chain_rtsp_source(
    *,
    camera_node: dict[str, Any],
    camera_by_id: dict[str, dict[str, Any]],
) -> tuple[str, float | None, str, str | None, str]:
    config = camera_node.get("config") if isinstance(camera_node.get("config"), dict) else {}
    source_backend = str(config.get("backend") or "auto").strip().lower() or "auto"
    direct_rtsp_url = str(config.get("rtsp_url") or "").strip()
    direct_username = str(config.get("username") or "").strip()
    direct_password = str(config.get("password") or "").strip()
    requested_source_id = str(config.get("source_id") or "").strip()
    fps_value = _coerce_float(config.get("fps"))
    if direct_rtsp_url:
        return (
            rtsp_url_with_auth(direct_rtsp_url, username=direct_username, password=direct_password),
            fps_value,
            source_backend,
            None,
            requested_source_id or "adhoc",
        )

    camera_id = str(config.get("camera_id") or "").strip()
    if not camera_id:
        return "", None, source_backend, None, requested_source_id
    camera = camera_by_id.get(camera_id) or {}
    source = resolve_camera_video_source(camera, source_id=requested_source_id, enabled_only=True)
    camera_rtsp = camera_source_rtsp_url(source or {})
    if not camera_rtsp:
        return "", None, source_backend, camera_id, requested_source_id
    if isinstance(source, dict):
        username, password = camera_source_credentials(camera, source)
    else:
        username = ""
        password = ""
    video = source.get("video") if isinstance(source, dict) and isinstance(source.get("video"), dict) else {}
    camera_fps = _coerce_float(video.get("fps"))
    if fps_value is not None:
        camera_fps = fps_value
    return (
        rtsp_url_with_auth(camera_rtsp, username=username, password=password),
        camera_fps,
        source_backend,
        camera_id,
        str((source or {}).get("id") or "").strip() or requested_source_id,
    )


def _redact_url_userinfo(url: str) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    return re.sub(r"(?i)([a-z][a-z0-9+.-]*://)([^/@]+)@", r"\1[REDACTED]@", raw)


def _coerce_float(value: Any) -> float | None:
    try:
        parsed = float(value)
    except Exception:
        return None
    if parsed <= 0.0:
        return None
    return min(60.0, max(1.0, parsed))
