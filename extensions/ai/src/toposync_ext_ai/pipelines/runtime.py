from __future__ import annotations

import asyncio
import hashlib
import json
import math
import time
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any

from pydantic import ValidationError

from toposync.runtime.pipelines.inspection import inspection_execution
from toposync.runtime.pipelines.execution import PipelineRuntimeDependencies, TransformOperatorRuntime
from toposync.runtime.pipelines.images import MAIN_ARTIFACT_NAME, resolve_image_artifact_for_data
from toposync.runtime.pipelines.packet_contract import resolve_frame_freshness, resolve_media_ts
from toposync.runtime.pipelines.runtime import Artifact, Lifecycle, Packet, packet_occurrence_id
from toposync.runtime.pipelines.telemetry import METRIC_AI_CONDITION_CONFIDENCE

from toposync_ext_ai.providers import ConditionEvaluationResult, RegionDetection, RegionDetectionResult

from .image_utils import crop_bbox01, expand_bbox01, image_size, normalize_bbox01
from .schemas import AiConditionFilterConfig, AiSmartCropConfig


_UNAVAILABLE_RESULTS = frozenset({
    "ai_service_unavailable", "all_ai_profiles_failed", "no_ai_profile_available", "invalid_ai_service_response",
})


def _inspect_condition(context, packet, *, result=None, status, reason="", reused=False):
    if not getattr(context, "inspection_active", lambda: False)():
        return
    try:
        if result and result.observable is False:
            status = "unknown"
        properties = {"evaluation_source": "cached_result" if reused else "current_result" if result else "no_result"}
        reason = reason or (result.reason if result else "")
        if reason in _UNAVAILABLE_RESULTS or reason in {"concurrency_full", "primary_concurrency_full", "missing_image",
            "missing_condition_description", "stale_evidence", "missing_image_or_condition", "subject_context_unavailable",
            "stream_capacity", "replayed_evidence", "evaluation_interval", "evaluation_failed"}:
            properties["activity_reason"] = reason
        if result:
            properties.update({key: value for key in ("model", "provider_id", "profile_id")
                if (value := getattr(result, key)) and len(value) <= 512})
            if not reused and result.attempts:
                elapsed = [attempt.latency_ms for attempt in result.attempts]
                if all(math.isfinite(value) and value >= 0 for value in elapsed):
                    properties["evaluation_ms"] = sum(elapsed)
        context.inspect("analyzed", packet, model_id=result.model if result else None, visuals=[{
            "layer": "activity", "kind": "points", "points": [], "state": "ai_" + status,
            "subject_id": (packet.payload.get("subject") or {}).get("id"), "properties": properties,
            "score": result.confidence if result else None, "score_kind": "ai_model_score" if result else None}])
    except Exception:
        pass  # Provider text, prompts and diagnostic failures cannot affect functional decisions.


@dataclass(slots=True)
class _SmartCropState:
    bbox01: tuple[float, float, float, float] | None = None
    confidence: float = 0.0
    label: str = ""
    selected_detection_index: int | None = None
    detections: list[RegionDetection] = field(default_factory=list)
    last_eval_at: float = 0.0
    last_result: RegionDetectionResult | None = None
    ptz_pose: tuple[float, float, float] | None = None
    ptz_pending_pose: tuple[float, float, float] | None = None
    ptz_idle_since: float = 0.0
    last_ptz_check_at: float = 0.0


@dataclass(slots=True)
class _ConditionState:
    occurrence_id: str | None = None
    last_eval_at: float = float("-inf")
    last_success_at: float = float("-inf")
    last_result: ConditionEvaluationResult | None = None
    failure_reason: str = ""
    emitted: bool = False
    last_capture: tuple | None = None
    last_publication_time: float = float("-inf")


@dataclass(slots=True)
class _ConditionOccurrence:
    last_timestamp: float = float("-inf")
    started_at: float | None = None
    last_evidence_at: float = 0.0
    last_packet: Packet | None = None
    opened: bool = False
    last_capture: tuple[str, int, int] | None = None
    last_publication_time: float = float("-inf")


@dataclass(frozen=True, slots=True)
class _DetectionSelection:
    bbox01: tuple[float, float, float, float]
    confidence: float
    label: str
    selected_detection_index: int | None
    detections: list[RegionDetection]


class AiSmartCropRuntime(TransformOperatorRuntime):
    def __init__(self, config: dict[str, Any], dependencies: PipelineRuntimeDependencies) -> None:
        self._config = AiSmartCropConfig.model_validate(config)
        self._deps = dependencies
        self._states: dict[str, _SmartCropState] = {}

    async def process_packet(self, packet: Packet, context) -> list[Packet]:  # noqa: ANN001
        stream_key = packet.stream_id
        if packet.lifecycle == Lifecycle.CLOSE:
            self._states.pop(stream_key, None)
            return [packet]

        cfg = self._config
        description = cfg.target_description.strip()
        if not description:
            return [self._annotate(packet, status="skipped", reason="missing_target_description")]

        artifact_name, image = resolve_image_artifact_for_data(
            packet,
            input_artifact_name=cfg.input_artifact_name,
        )
        image_key = artifact_name
        if image is None:
            return [self._annotate(packet, status="skipped", reason="missing_image")]

        state = self._states.setdefault(stream_key, _SmartCropState())
        now = time.monotonic()
        refresh_reason = await self._refresh_reason(packet=packet, state=state, now=now)
        should_infer = state.bbox01 is None or bool(refresh_reason)

        result: RegionDetectionResult | None = None
        if should_infer:
            result = await self._locate_region(image=image, description=description)
            state.last_eval_at = now
            state.last_result = result
            selection = self._select_detection(result=result, description=description)
            if selection is not None:
                state.bbox01 = selection.bbox01
                state.confidence = float(selection.confidence)
                state.label = selection.label or description
                state.selected_detection_index = selection.selected_detection_index
                state.detections = list(selection.detections)
            elif cfg.missing_policy != "reuse_last":
                state.bbox01 = None
                state.confidence = 0.0
                state.label = ""
                state.selected_detection_index = None
                state.detections = []

        bbox01 = state.bbox01
        if bbox01 is None:
            annotated = self._annotate(
                packet,
                status="not_found",
                reason=(result.reason if result is not None else "no_cached_bbox"),
                result=result,
                input_artifact_name=artifact_name,
                input_image_key=image_key,
            )
            if cfg.missing_policy == "drop":
                return []
            return [annotated]

        padded = expand_bbox01(bbox01, padding_ratio=cfg.padding_ratio)
        crop = crop_bbox01(image, bbox01=padded, min_crop_size_px=cfg.min_crop_size_px)
        if crop is None:
            annotated = self._annotate(
                packet,
                status="skipped",
                reason="crop_failed",
                result=result or state.last_result,
                bbox01=bbox01,
                padded_bbox01=padded,
                input_artifact_name=artifact_name,
                input_image_key=image_key,
            )
            return [] if cfg.missing_policy == "drop" else [annotated]

        out = self._with_crop_artifact(
            packet=packet,
            crop=crop,
            bbox01=bbox01,
            padded_bbox01=padded,
            input_artifact_name=artifact_name,
            input_image_key=image_key,
            result=result or state.last_result,
            confidence=state.confidence,
            label=state.label or description,
            selected_detection_index=state.selected_detection_index,
            detections=state.detections,
        )
        return [out]

    def _select_detection(self, *, result: RegionDetectionResult, description: str) -> _DetectionSelection | None:
        candidates: list[tuple[int, RegionDetection, tuple[float, float, float, float]]] = []
        for index, detection in enumerate(result.detections):
            bbox = normalize_bbox01(detection.bbox01)
            if bbox is None or detection.confidence < self._config.confidence_threshold:
                continue
            candidates.append((index, detection, bbox))

        if not candidates and result.found and result.confidence >= self._config.confidence_threshold:
            bbox = normalize_bbox01(result.bbox01)
            if bbox is not None:
                detection = RegionDetection(
                    bbox01=list(bbox),
                    confidence=float(result.confidence),
                    label=result.label or description,
                    reason=result.reason,
                )
                candidates.append((0, detection, bbox))

        if not candidates:
            return None

        strategy = self._config.detection_strategy
        if strategy == "union":
            x1 = min(item[2][0] for item in candidates)
            y1 = min(item[2][1] for item in candidates)
            x2 = max(item[2][2] for item in candidates)
            y2 = max(item[2][3] for item in candidates)
            confidence = min(float(item[1].confidence) for item in candidates)
            label = result.label or description
            return _DetectionSelection(
                bbox01=(x1, y1, x2, y2),
                confidence=confidence,
                label=label,
                selected_detection_index=None,
                detections=[item[1] for item in candidates],
            )

        if strategy == "first":
            selected = candidates[0]
        else:
            selected = max(candidates, key=lambda item: (item[1].confidence, -item[0]))
        return _DetectionSelection(
            bbox01=selected[2],
            confidence=float(selected[1].confidence),
            label=selected[1].label or result.label or description,
            selected_detection_index=selected[0],
            detections=[item[1] for item in candidates],
        )

    async def _locate_region(self, *, image: Any, description: str) -> RegionDetectionResult:
        services = self._deps.services
        if services is None:
            return RegionDetectionResult(found=False, reason="ai_service_unavailable")
        value = await services.call(
            "ai.infer.locate_region",
            image=image,
            description=description,
            profile_id=self._config.profile_id,
            fallback_profile_ids=self._config.fallback_profile_ids,
            min_confidence=float(self._config.confidence_threshold),
            fallback_on_low_confidence=bool(self._config.fallback_on_low_confidence),
        )
        if isinstance(value, RegionDetectionResult):
            return value
        if isinstance(value, dict):
            return RegionDetectionResult.model_validate(value)
        return RegionDetectionResult(found=False, reason="invalid_ai_service_response")

    async def _refresh_reason(self, *, packet: Packet, state: _SmartCropState, now: float) -> str:
        if state.bbox01 is None:
            return "initial"
        interval = float(self._config.refresh_interval_seconds)
        if interval == 0 or (interval > 0 and now - state.last_eval_at >= interval):
            return "interval"
        ptz_reason = await self._ptz_refresh_reason(packet=packet, state=state, now=now)
        return ptz_reason

    async def _ptz_refresh_reason(self, *, packet: Packet, state: _SmartCropState, now: float) -> str:
        if not self._config.refresh_on_ptz_idle:
            return ""
        if now - state.last_ptz_check_at < 1.0:
            return ""
        state.last_ptz_check_at = now
        camera_id = str(packet.payload.get("camera_id") or packet.metadata.get("camera_id") or "").strip()
        services = self._deps.services
        if not camera_id or services is None:
            return ""
        try:
            status = await services.call("cameras.ptz.get_status", camera_id=camera_id)
        except Exception:
            return ""
        if not isinstance(status, dict):
            return ""
        move_status = str(status.get("move_status") or "").strip().lower()
        if move_status and move_status not in {"idle", "stopped", "unknown"}:
            state.ptz_pending_pose = None
            state.ptz_idle_since = 0.0
            return ""
        try:
            pose = (
                round(float(status.get("pan") or 0.0), 4),
                round(float(status.get("tilt") or 0.0), 4),
                round(float(status.get("zoom") or 0.0), 4),
            )
        except Exception:
            return ""
        if state.ptz_pose is None:
            state.ptz_pose = pose
            return ""
        if pose == state.ptz_pose:
            state.ptz_pending_pose = None
            state.ptz_idle_since = 0.0
            return ""
        if state.ptz_pending_pose != pose:
            state.ptz_pending_pose = pose
            state.ptz_idle_since = now
            return ""
        if now - state.ptz_idle_since < float(self._config.ptz_idle_debounce_seconds):
            return ""
        state.ptz_pose = pose
        state.ptz_pending_pose = None
        state.ptz_idle_since = 0.0
        return "ptz_idle"

    def _with_crop_artifact(
        self,
        *,
        packet: Packet,
        crop: Any,
        bbox01: tuple[float, float, float, float],
        padded_bbox01: tuple[float, float, float, float],
        input_artifact_name: str | None,
        input_image_key: str | None,
        result: RegionDetectionResult | None,
        confidence: float,
        label: str,
        selected_detection_index: int | None,
        detections: list[RegionDetection],
    ) -> Packet:
        cfg = self._config
        output_name = cfg.output_artifact_name or MAIN_ARTIFACT_NAME
        detection_payloads = self._detections_payload(detections)
        metadata: dict[str, Any] = {
            "source": "ai.smart_crop",
            "source_artifact_name": input_artifact_name,
            "source_image_key": input_image_key,
            "bbox01": list(padded_bbox01),
            "bbox01_detected": list(bbox01),
            "padding_ratio": float(cfg.padding_ratio),
            "confidence": float(confidence),
            "label": label,
            "detection_strategy": cfg.detection_strategy,
            "selected_detection_index": selected_detection_index,
            "detections": detection_payloads,
        }
        size = image_size(crop)
        out = packet.with_artifact(Artifact(name=output_name, data=crop, mime_type="image/raw", metadata=metadata))
        payload = self._build_found_payload(
            out.payload,
            bbox01=bbox01,
            padded_bbox01=padded_bbox01,
            confidence=confidence,
            label=label,
            result=result,
            output_artifact_name=output_name,
            input_artifact_name=input_artifact_name,
            input_image_key=input_image_key,
            selected_detection_index=selected_detection_index,
            detections=detections,
        )

        if output_name == MAIN_ARTIFACT_NAME and size is not None:
            payload["frame_width"], payload["frame_height"] = size

        return replace(out, payload=payload)

    def _build_found_payload(
        self,
        payload: dict[str, Any],
        *,
        bbox01: tuple[float, float, float, float],
        padded_bbox01: tuple[float, float, float, float],
        confidence: float,
        label: str,
        result: RegionDetectionResult | None,
        output_artifact_name: str,
        input_artifact_name: str | None,
        input_image_key: str | None,
        selected_detection_index: int | None,
        detections: list[RegionDetection],
    ) -> dict[str, Any]:
        next_payload = dict(payload)
        detected = {
            "label": label,
            "score": float(confidence),
            "bbox01": list(bbox01),
            "source": "ai.smart_crop",
        }
        detection_payloads = self._detections_payload(detections) or [detected]
        vision = dict(next_payload.get("vision")) if isinstance(next_payload.get("vision"), dict) else {}
        vision["task"] = "smart_crop"
        vision["runtime"] = "ai.smart_crop"
        vision["detections"] = [dict(item) for item in detection_payloads]
        next_payload["vision"] = vision
        next_payload["frame_crop"] = {
            "bbox01": list(padded_bbox01),
            "bbox01_detected": list(bbox01),
            "detection_strategy": self._config.detection_strategy,
            "selected_detection_index": selected_detection_index,
            "output_artifact_name": output_artifact_name,
        }
        return self._annotate_payload(
            next_payload,
            task="smart_crop",
            data={
                "status": "found",
                "target_description": self._config.target_description,
                "confidence": float(confidence),
                "bbox01": list(bbox01),
                "bbox01_padded": list(padded_bbox01),
                "label": label,
                "detection_strategy": self._config.detection_strategy,
                "selected_detection_index": selected_detection_index,
                "selected_detection": detected,
                "detections": detection_payloads,
                "profile_id": result.profile_id if result is not None else "",
                "provider_id": result.provider_id if result is not None else "",
                "model": result.model if result is not None else "",
                "attempts": [item.model_dump() for item in (result.attempts if result is not None else [])],
                "input_artifact_name": input_artifact_name,
                "input_image_key": input_image_key,
                "output_artifact_name": output_artifact_name,
            },
        )

    @staticmethod
    def _detections_payload(detections: list[RegionDetection]) -> list[dict[str, Any]]:
        payloads: list[dict[str, Any]] = []
        for index, detection in enumerate(detections):
            bbox = normalize_bbox01(detection.bbox01)
            if bbox is None:
                continue
            label = detection.label
            payloads.append(
                {
                    "index": index,
                    "label": label,
                    "score": float(detection.confidence),
                    "bbox01": list(bbox),
                    "reason": detection.reason,
                    "source": "ai.smart_crop",
                }
            )
        return payloads

    def _annotate(
        self,
        packet: Packet,
        *,
        status: str,
        reason: str,
        result: RegionDetectionResult | None = None,
        bbox01: tuple[float, float, float, float] | None = None,
        padded_bbox01: tuple[float, float, float, float] | None = None,
        input_artifact_name: str | None = None,
        input_image_key: str | None = None,
    ) -> Packet:
        payload = self._annotate_payload(
            packet.payload,
            task="smart_crop",
            data={
                "status": status,
                "reason": reason,
                "target_description": self._config.target_description,
                "confidence": float(result.confidence) if result is not None else 0.0,
                "bbox01": list(bbox01) if bbox01 is not None else None,
                "bbox01_padded": list(padded_bbox01) if padded_bbox01 is not None else None,
                "detection_strategy": self._config.detection_strategy,
                "detections": self._detections_payload(result.detections if result is not None else []),
                "profile_id": result.profile_id if result is not None else "",
                "provider_id": result.provider_id if result is not None else "",
                "model": result.model if result is not None else "",
                "attempts": [item.model_dump() for item in (result.attempts if result is not None else [])],
                "input_artifact_name": input_artifact_name,
                "input_image_key": input_image_key,
            },
        )
        return replace(packet, payload=payload)

    @staticmethod
    def _annotate_payload(payload: dict[str, Any], *, task: str, data: dict[str, Any]) -> dict[str, Any]:
        next_payload = dict(payload)
        ai = next_payload.get("ai")
        ai_payload = dict(ai) if isinstance(ai, dict) else {}
        ai_payload[task] = data
        next_payload["ai"] = ai_payload
        return next_payload


class AiConditionFilterRuntime(TransformOperatorRuntime):
    def __init__(self, config: dict[str, Any], dependencies: PipelineRuntimeDependencies) -> None:
        self._config = AiConditionFilterConfig.model_validate(config)
        self._deps = dependencies
        self._states: dict[str, _ConditionState] = {}
        self._fallback_profile_ids_cache: list[str] | None = None
        self._occurrences: OrderedDict[str, _ConditionOccurrence] = OrderedDict()
        self._annotation_tasks: dict[asyncio.Task[None], str | None] = {}
        self._waiting_packet: Packet | None = None

    async def invalidate_occurrence(self, identifier: str) -> None:
        if self._waiting_packet is not None and packet_occurrence_id(self._waiting_packet) == identifier:
            self._waiting_packet = None
        tasks = {task for task, occurrence in self._annotation_tasks.items() if occurrence == identifier}
        for task in tasks:
            task.cancel()
        if tasks:
            done, pending = await asyncio.wait(tasks, timeout=2)
            await asyncio.gather(*done, return_exceptions=True)
            if pending:
                raise RuntimeError("Occurrence inference did not acknowledge cancellation")
        self._states = {key: state for key, state in self._states.items() if state.occurrence_id != identifier}
        for key, state in list(self._occurrences.items()):
            if state.last_packet is not None and packet_occurrence_id(state.last_packet) == identifier:
                self._occurrences.pop(key)

    async def run(self, context) -> None:  # noqa: ANN001
        if self._config.emit_mode == "occurrence":
            while not context.is_cancelled():
                packet = await context.read(port=self.input_port, timeout_s=self.read_timeout_s)
                if packet is not None:
                    with inspection_execution(context, packet):
                        outputs = await self._process_occurrence(packet, context)
                    for output in outputs:
                        await context.emit(output, port=self.output_port)
                for state in self._occurrences.values():
                    if (state.last_packet is not None and state.started_at is not None
                            and time.monotonic() - state.last_evidence_at >= self._config.evidence_timeout_seconds):
                        for output in self._close_occurrence(state, state.last_packet, "evidence_timeout"):
                            await context.emit(output, port=self.output_port)
            return
        primary_slots = asyncio.Semaphore(int(self._config.max_concurrency))
        fallback_slots = asyncio.Semaphore(int(self._config.max_concurrency))
        tasks = self._annotation_tasks

        def discard_task(task: asyncio.Task[None]) -> None:
            tasks.pop(task, None)

        async def drain_tasks() -> None:
            if not tasks:
                return
            await asyncio.gather(*set(tasks), return_exceptions=True)

        async def process_with_slot(
            packet: Packet,
            *,
            slot: asyncio.Semaphore | None,
            profile_id: str | None,
            fallback_profile_ids: list[str] | None,
            concurrency_reason: str,
        ) -> None:
            started_ns = time.monotonic_ns()
            inspect = getattr(context, "inspect", lambda *args, **kwargs: None)
            try:
                inspect("started", packet)
                out_packets = await self._process_packet_with_profiles(
                    packet,
                    context,
                    profile_id=profile_id,
                    fallback_profile_ids=fallback_profile_ids,
                    concurrency_reason=concurrency_reason,
                )
            except asyncio.CancelledError:
                inspect("closed", packet, reason="execution_stopped")
                raise
            except Exception:
                inspect("error", packet, reason="operator_error")
                context.metrics.error_count += 1
                context.logger.exception("Node '%s' failed to process packet", context.node_id)
                return
            finally:
                if slot is not None:
                    try:
                        slot.release()
                    except Exception:
                        pass

            elapsed_ms = max(0.0, (float(time.monotonic_ns()) - float(started_ns)) / 1_000_000.0)
            context.metrics.record_latency(elapsed_ms)
            inspect("completed", packet, processing_ms=elapsed_ms)
            for out_packet in out_packets:
                await context.emit(out_packet, port=self.output_port)

        try:
            while not context.is_cancelled():
                packet = await context.read(port=self.input_port, timeout_s=self.read_timeout_s)
                if packet is None:
                    continue

                if packet.lifecycle == Lifecycle.CLOSE:
                    await drain_tasks()
                    await process_with_slot(
                        packet,
                        slot=None,
                        profile_id=None,
                        fallback_profile_ids=None,
                        concurrency_reason="",
                    )
                    continue

                policy = self._config.concurrency_policy
                self._waiting_packet, packet = packet, None
                slot = await self._acquire_condition_slot(primary_slots, wait=policy == "queue")
                profile_id: str | None = None
                fallback_profile_ids: list[str] | None = None
                concurrency_reason = ""

                if slot is None and policy == "fallback":
                    configured_fallbacks = await self._fallback_profile_ids()
                    if configured_fallbacks:
                        slot = await self._acquire_condition_slot(fallback_slots, wait=False)
                        if slot is not None:
                            profile_id = configured_fallbacks[0]
                            fallback_profile_ids = configured_fallbacks[1:]
                            concurrency_reason = "primary_concurrency_full"

                if slot is None:
                    if self._waiting_packet is not None:
                        _inspect_condition(context, self._waiting_packet, status="unknown", reason="concurrency_full")
                    if self._config.emit_mode == "annotate":
                        # Do not let a skipped update overtake an earlier inference/open.
                        await drain_tasks()
                        if self._waiting_packet is not None:
                            await context.emit(self._annotate(self._waiting_packet, result=None, status="unknown", reason="concurrency_full"), port=self.output_port)
                    else:
                        context.metrics.dropped_packets += 1
                    self._waiting_packet = None
                    continue

                packet, self._waiting_packet = self._waiting_packet, None
                if packet is None:
                    slot.release()
                    continue
                task = asyncio.create_task(
                    process_with_slot(
                        packet,
                        slot=slot,
                        profile_id=profile_id,
                        fallback_profile_ids=fallback_profile_ids,
                        concurrency_reason=concurrency_reason,
                    ),
                    name=f"ai.condition_filter[{context.node_id}]",
                )
                tasks[task] = packet_occurrence_id(packet)
                packet = None
                task.add_done_callback(discard_task)
        finally:
            self._waiting_packet = None
            if tasks:
                done, pending = await asyncio.wait(set(tasks), timeout=2.0)
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                await asyncio.gather(*done, return_exceptions=True)

    async def process_packet(self, packet: Packet, context) -> list[Packet]:  # noqa: ANN001
        if self._config.emit_mode == "occurrence":
            return await self._process_occurrence(packet, context)
        return await self._process_packet_with_profiles(
            packet,
            context,
            profile_id=None,
            fallback_profile_ids=None,
            concurrency_reason="",
        )

    async def _process_occurrence(self, packet: Packet, context) -> list[Packet]:  # noqa: ANN001
        outputs: list[Packet] = []
        if packet.stream_id not in self._occurrences:
            freshness = resolve_frame_freshness(packet)
            if (packet.lifecycle == Lifecycle.CLOSE or freshness.age_seconds is None
                    or freshness.age_seconds > self._config.evidence_timeout_seconds):
                return []
        if packet.stream_id not in self._occurrences and len(self._occurrences) >= self._config.maximum_occurrence_streams:
            _, expired = self._occurrences.popitem(last=False)
            if expired.last_packet is not None:
                outputs.extend(self._close_occurrence(expired, expired.last_packet, "stream_capacity"))
        state = self._occurrences.setdefault(packet.stream_id, _ConditionOccurrence())
        self._occurrences.move_to_end(packet.stream_id)
        if packet.lifecycle == Lifecycle.CLOSE:
            evidence = packet.payload.get("capture_evidence")
            if isinstance(evidence, dict) and state.last_capture is not None:
                epoch = (evidence.get("capture_instance"), evidence.get("generation"))
                if epoch != state.last_capture[:2]:
                    return outputs
            return outputs + self._close_occurrence(state, packet, "source_closed")
        freshness = resolve_frame_freshness(packet)
        if freshness.age_seconds is None:
            return outputs + self._close_occurrence(state, packet, "stale_evidence")
        evidence = packet.payload["capture_evidence"]
        capture = (evidence["capture_instance"], evidence["generation"], evidence["sequence"])
        published_at = float(evidence["published_at"])
        # Um pacote atrasado não pode reverter a época atual nem encerrar sua ocorrência.
        if published_at < state.last_publication_time:
            return outputs
        if state.last_capture is not None:
            previous = state.last_capture
            if capture[0] == previous[0] and (capture[1] < previous[1] or (
                capture[1] == previous[1] and capture[2] <= previous[2]
            )):
                return outputs
        if freshness.age_seconds > self._config.evidence_timeout_seconds:
            return outputs + self._close_occurrence(state, packet, "stale_evidence")
        if state.last_capture is not None:
            previous = state.last_capture
            if capture[:2] != previous[:2]:
                closing_packet = state.last_packet or packet
                outputs.extend(self._close_occurrence(state, closing_packet, "source_reset"))
                state.last_timestamp = float("-inf")
        timestamp = resolve_media_ts(packet)
        if timestamp <= state.last_timestamp:
            return outputs
        if timestamp - state.last_timestamp > self._config.evidence_timeout_seconds:
            outputs.extend(self._close_occurrence(state, packet, "evidence_gap"))
        state.last_timestamp = timestamp
        state.last_capture = capture
        state.last_publication_time = published_at
        artifact_name, image = resolve_image_artifact_for_data(
            packet, input_artifact_name=self._config.input_artifact_name,
        )
        if image is None or not self._config.condition_description:
            return outputs + self._close_occurrence(state, packet, "missing_evidence")
        try:
            result = await asyncio.wait_for(
                self._evaluate_condition(image=image, description=self._config.condition_description),
                timeout=self._config.evidence_timeout_seconds,
            )
        except Exception:
            return outputs + self._close_occurrence(state, packet, "evaluation_unavailable")
        freshness = resolve_frame_freshness(packet)
        if freshness.age_seconds is None or freshness.age_seconds > self._config.evidence_timeout_seconds:
            return outputs + self._close_occurrence(state, packet, "stale_evidence")
        _record_condition_confidence_telemetry(packet=packet, context=context, result=result)
        matches = self._matches(result)
        _inspect_condition(context, packet, result=result, status="matched" if matches else "not_matched")
        if result.observable is False:
            return outputs + self._close_occurrence(state, packet, "evidence_unobservable")
        if not matches:
            return outputs + self._close_occurrence(state, packet, "not_confirmed")
        if state.started_at is None:
            state.started_at = timestamp
        state.last_evidence_at = time.monotonic() - freshness.age_seconds
        annotated = self._annotate(packet, result=result, status="matched", input_artifact_name=artifact_name)
        state.last_packet = annotated
        if timestamp - state.started_at < self._config.minimum_duration_seconds:
            return outputs
        lifecycle = Lifecycle.UPDATE if state.opened else Lifecycle.OPEN
        state.opened = True
        return outputs + [self._occurrence_packet(state, annotated, lifecycle, "confirmed")]

    def _occurrence_packet(
        self, state: _ConditionOccurrence, packet: Packet, lifecycle: Lifecycle, status: str,
    ) -> Packet:
        identity = hashlib.sha256(
            f"{packet.stream_id}:{self._config.condition_description}:{state.last_capture and state.last_capture[:2]}:{state.started_at}".encode()
        ).hexdigest()[:32]
        evidence = state.last_packet or packet
        duration = max(0.0, resolve_media_ts(evidence) - (state.started_at or 0.0))
        current = lifecycle != Lifecycle.CLOSE
        # The event describes the positive evidence, not the later packet that closes it.
        payload = dict(evidence.payload)
        payload.update({
            "ai": evidence.payload.get("ai", {}),
            "subject": {"type": "event", "id": identity, "started_ts": state.started_at},
            "correlation_id": identity,
            "source_stream_id": packet.stream_id,
            "condition_occurrence": {
                "status": status,
                "started_at": state.started_at,
                "last_evidence_at": resolve_media_ts(evidence),
                "duration_seconds": duration,
                "current_state_verified": current,
                "description": (
                    f"Evidência confirmada por {duration:g} s. Revisar a imagem." if current else
                    f"Observação encerrada; imagem anterior. Evidência confirmada por {duration:g} s."
                ),
                "evidence_packet_id": evidence.packet_id,
            },
        })
        return replace(
            packet, stream_id=f"condition:{identity}", lifecycle=lifecycle, payload=payload,
            artifacts=evidence.artifacts, parent_packet_id=packet.packet_id,
            packet_id=hashlib.sha256(f"{packet.packet_id}:{identity}:{lifecycle.value}".encode()).hexdigest(),
        )

    def _close_occurrence(
        self, state: _ConditionOccurrence, packet: Packet, reason: str,
    ) -> list[Packet]:
        outputs = [self._occurrence_packet(state, packet, Lifecycle.CLOSE, reason)] if state.opened else []
        state.started_at = None
        state.opened = False
        state.last_packet = None
        return outputs

    async def _process_packet_with_profiles(
        self,
        packet: Packet,
        context,  # noqa: ANN001
        *,
        profile_id: str | None,
        fallback_profile_ids: list[str] | None,
        concurrency_reason: str,
    ) -> list[Packet]:
        if self._config.emit_mode == "annotate":
            return await self._process_annotation(packet, profile_id, fallback_profile_ids, context)
        if packet.lifecycle == Lifecycle.CLOSE:
            state = self._states.pop(packet.stream_id, None)
            if state is None or not state.emitted:
                return []
            return [self._annotate(packet, result=None if state.failure_reason else state.last_result, status="closed")]

        state = self._states.setdefault(packet.stream_id, _ConditionState())
        outputs = await self._filter_packet(packet, context, state, profile_id, fallback_profile_ids, concurrency_reason)
        if outputs:
            state.emitted = True
        return outputs

    def _matches(self, result: ConditionEvaluationResult) -> bool:
        return (result.observable is not False and result.matches
                and result.confidence >= self._config.confidence_threshold)

    async def _filter_packet(self, packet, context, state: _ConditionState, profile_id,
                             fallback_profile_ids, concurrency_reason) -> list[Packet]:
        description = self._config.condition_description.strip()
        if not description:
            _inspect_condition(context, packet, status="skipped", reason="missing_condition_description")
            return [self._annotate(packet, result=None, status="skipped", reason="missing_condition_description")]

        artifact_name, image = resolve_image_artifact_for_data(
            packet, input_artifact_name=self._config.input_artifact_name,
        )
        if image is None:
            return self._handle_failure(packet, state=state, reason="missing_image", context=context)

        now = time.monotonic()
        reused = now - state.last_eval_at < self._config.evaluation_interval_seconds
        if not reused:
            try:
                result = await self._evaluate_condition(
                    image=image, description=description, profile_id=profile_id, fallback_profile_ids=fallback_profile_ids,
                )
            except ValidationError:
                result = ConditionEvaluationResult(reason="invalid_ai_service_response")
            except Exception:
                result = ConditionEvaluationResult(reason="ai_service_unavailable")
            # Concurrent profiles may finish out of order. A late response cannot undo a newer decision.
            if now < state.last_eval_at or self._states.get(packet.stream_id) is not state:
                _inspect_condition(context, packet, status="unknown", reason="stale_evidence")
                return []
            state.last_eval_at = now
            state.failure_reason = result.reason if result.reason in _UNAVAILABLE_RESULTS else ""
            if state.failure_reason:
                if getattr(context, "metrics", None) is not None:
                    context.metrics.error_count += 1
            else:
                state.last_success_at = now
                state.last_result = result

        if state.failure_reason:
            return self._handle_failure(packet, state=state, reason=state.failure_reason, context=context)
        result = state.last_result
        if result is None:
            return []
        passes = self._matches(result)
        _record_condition_confidence_telemetry(packet=packet, context=context, result=result)
        _inspect_condition(context, packet, result=result, status="matched" if passes else "not_matched",
            reason=concurrency_reason, reused=reused)
        if not passes:
            return []
        return [self._annotate(packet, result=result, status="matched", reason=concurrency_reason,
                               input_artifact_name=artifact_name, input_image_key=artifact_name)]

    async def _process_annotation(self, packet, profile_id, fallback_profile_ids, context):
        # Annotation never decides lifecycle or suppresses the upstream occurrence.
        def unknown(reason):
            _inspect_condition(context, packet, status="unknown", reason=reason)
            return [self._annotate(packet, result=None, status="unknown", reason=reason)]

        if packet.lifecycle == Lifecycle.CLOSE:
            self._states.pop(packet.stream_id, None)
            return [self._annotate(packet, result=None, status="closed")]
        if "occurrence_reference" in packet.payload:
            from toposync.runtime.pipelines.occurrence_sink import occurrence_enrichment_allowed
            if not await occurrence_enrichment_allowed(packet, self._deps):
                return []
        freshness = resolve_frame_freshness(packet)
        if freshness.age_seconds is None or freshness.age_seconds > self._config.evidence_timeout_seconds:
            return unknown("stale_evidence")
        artifact_name, image = resolve_image_artifact_for_data(packet, input_artifact_name=self._config.input_artifact_name)
        if image is None or not self._config.condition_description:
            return unknown("missing_image_or_condition")
        description = self._config.condition_description
        if self._config.bind_subject_context:
            subject_context = self._subject_context(packet, artifact_name)
            if subject_context is None:
                return unknown("subject_context_unavailable")
            description += (
                " Evaluate only the subject at this bounding box in the supplied image "
                "(normalized [left, top, right, bottom]): " + json.dumps(subject_context["bbox01"])
                + ". Do not substitute another subject. If this subject or the required reference "
                "cannot be distinguished, return observable=false."
            )
        if packet.stream_id not in self._states and len(self._states) >= self._config.maximum_occurrence_streams:
            now = time.monotonic()
            self._states = {key: value for key, value in self._states.items()
                            if now - value.last_eval_at <= self._config.evidence_timeout_seconds}
            if len(self._states) >= self._config.maximum_occurrence_streams:
                return unknown("stream_capacity")
        state = self._states.setdefault(packet.stream_id, _ConditionState())
        state.occurrence_id = packet_occurrence_id(packet)
        evidence = packet.payload["capture_evidence"]
        capture = (evidence["capture_instance"], evidence["generation"], evidence["sequence"])
        if float(evidence["published_at"]) < state.last_publication_time:
            return unknown("replayed_evidence")
        if state.last_capture is not None and capture[0] == state.last_capture[0] and (
                capture[1] < state.last_capture[1] or (
                    capture[1] == state.last_capture[1] and capture[2] <= state.last_capture[2])):
            return unknown("replayed_evidence")
        if time.monotonic() - state.last_eval_at < self._config.evaluation_interval_seconds:
            return unknown("evaluation_interval")
        state.last_capture = capture
        state.last_publication_time = float(evidence["published_at"])
        state.last_eval_at = time.monotonic()
        try:
            result = await asyncio.wait_for(self._evaluate_condition(
                image=image, description=description,
                profile_id=profile_id, fallback_profile_ids=fallback_profile_ids,
            ), timeout=30)
        except Exception:
            return unknown("evaluation_failed")
        if "occurrence_reference" in packet.payload and not await occurrence_enrichment_allowed(packet, self._deps):
            return []
        unavailable = result.reason in _UNAVAILABLE_RESULTS
        status = "unknown" if (result.observable is False or unavailable
                               or self._config.bind_subject_context and result.observable is not True
                               or result.confidence < self._config.confidence_threshold) else ("matched" if result.matches else "not_matched")
        _inspect_condition(context, packet, result=result, status=status)
        return [self._annotate(packet, result=result, status=status,
                              input_artifact_name=artifact_name, input_image_key=artifact_name)]

    @staticmethod
    def _subject_context(packet, artifact_name):
        artifact = packet.artifacts.get(artifact_name)
        subject = packet.payload.get("subject")
        context = artifact.metadata.get("subject_context") if artifact else None
        if not isinstance(context, dict) or not isinstance(subject, dict):
            return None
        if not isinstance(subject.get("id"), str) or not subject["id"] or context.get("subject_id") != subject["id"]:
            return None
        if (not isinstance(packet.payload.get("capture_evidence"), dict)
                or context.get("capture_evidence") != packet.payload["capture_evidence"]
                or not isinstance(subject.get("bbox01"), (list, tuple))
                or context.get("source_bbox01") != list(subject["bbox01"])):
            return None
        bbox = context.get("bbox01")
        if (not isinstance(bbox, (list, tuple)) or len(bbox) != 4
                or any(type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 1 for value in bbox)
                or bbox[0] >= bbox[2] or bbox[1] >= bbox[3]):
            return None
        return {"subject_id": subject["id"], "bbox01": list(bbox),
                "source_bbox01": list(subject["bbox01"]),
                "capture_evidence": dict(packet.payload["capture_evidence"])}

    @staticmethod
    async def _acquire_condition_slot(
        semaphore: asyncio.Semaphore, *, wait: bool
    ) -> asyncio.Semaphore | None:
        if not wait and semaphore.locked():
            return None
        await semaphore.acquire()
        return semaphore

    async def _evaluate_condition(
        self,
        *,
        image: Any,
        description: str,
        profile_id: str | None = None,
        fallback_profile_ids: list[str] | None = None,
    ) -> ConditionEvaluationResult:
        services = self._deps.services
        if services is None:
            return ConditionEvaluationResult(matches=False, reason="ai_service_unavailable")
        value = await services.call(
            "ai.infer.evaluate_condition",
            image=image,
            description=description,
            profile_id=profile_id or self._config.profile_id,
            fallback_profile_ids=list(
                self._config.fallback_profile_ids
                if fallback_profile_ids is None
                else fallback_profile_ids
            ),
            min_confidence=float(self._config.confidence_threshold),
            fallback_on_low_confidence=bool(self._config.fallback_on_low_confidence),
        )
        if isinstance(value, ConditionEvaluationResult):
            return value
        if isinstance(value, dict):
            return ConditionEvaluationResult.model_validate(value)
        return ConditionEvaluationResult(matches=False, reason="invalid_ai_service_response")

    async def _fallback_profile_ids(self) -> list[str]:
        cached = self._fallback_profile_ids_cache
        if cached is not None:
            return list(cached)

        primary_id = str(self._config.profile_id or "").strip()
        profile_ids: list[str] = []
        seen: set[str] = set()

        def add_profile_id(value: Any) -> None:
            item = str(value or "").strip()
            if not item or item in seen:
                return
            profile_ids.append(item)
            seen.add(item)

        services = self._deps.services
        settings: Any | None = None
        if services is not None:
            try:
                settings = await services.call("ai.settings.get")
            except Exception:
                settings = None
            if not primary_id:
                primary_id = _settings_default_profile_id(settings)
        if primary_id:
            seen.add(primary_id)
        if services is not None:
            profiles = _settings_profiles(settings)
            for profile in profiles:
                profile_id = _profile_value(profile, "id")
                if profile_id != primary_id:
                    continue
                for item in _profile_list_value(profile, "fallback_profile_ids"):
                    add_profile_id(item)
                break

        for item in self._config.fallback_profile_ids:
            add_profile_id(item)

        self._fallback_profile_ids_cache = list(profile_ids)
        return profile_ids

    def _handle_failure(self, packet: Packet, *, state: _ConditionState, reason: str, context=None) -> list[Packet]:
        policy = self._config.failure_policy
        lifetime = self._config.reuse_last_decision_seconds
        result = state.last_result
        if (policy == "reuse_last" and lifetime > 0 and result is not None
                and time.monotonic() - state.last_success_at <= lifetime):
            _inspect_condition(context, packet, result=result, status="reused", reason=reason, reused=True)
            if self._matches(result):
                return [self._annotate(packet, result=result, status="reused", reason=reason)]
            return []
        _inspect_condition(context, packet, status="unknown", reason=reason)
        if policy == "pass_through":
            return [self._annotate(packet, result=None, status="skipped", reason=reason)]
        return []

    def _annotate(
        self,
        packet: Packet,
        *,
        result: ConditionEvaluationResult | None,
        status: str,
        reason: str = "",
        input_artifact_name: str | None = None,
        input_image_key: str | None = None,
    ) -> Packet:
        payload = dict(packet.payload)
        ai = payload.get("ai")
        ai_payload = dict(ai) if isinstance(ai, dict) else {}
        ai_payload["condition_filter"] = {
            "status": status,
            "observable": result.observable if result is not None else None,
            "reason": reason or (result.reason if result is not None else ""),
            "condition_description": self._config.condition_description,
            "description": self._config.annotation_labels.get(status, ""),
            "matches": bool(result.matches) if result is not None else False,
            "confidence": float(result.confidence) if result is not None else 0.0,
            "profile_id": result.profile_id if result is not None else "",
            "provider_id": result.provider_id if result is not None else "",
            "model": result.model if result is not None else "",
            "attempts": [item.model_dump() for item in (result.attempts if result is not None else [])],
            "input_artifact_name": input_artifact_name,
            "input_image_key": input_image_key,
            "max_concurrency": int(self._config.max_concurrency),
            "concurrency_policy": self._config.concurrency_policy,
        }
        if self._config.bind_subject_context and input_artifact_name:
            ai_payload["condition_filter"]["subject_context"] = self._subject_context(packet, input_artifact_name)
        if self._config.emit_mode == "annotate" and status == "matched":
            capture = packet.payload.get("capture_evidence", {})
            artifact = packet.artifacts.get(input_artifact_name or MAIN_ARTIFACT_NAME)
            published_at = capture.get("published_at")
            if isinstance(published_at, (int, float)) and artifact is not None and artifact.reference:
                label = self._config.annotation_labels.get("matched", self._config.condition_description)
                stamp = datetime.fromtimestamp(published_at, timezone.utc).isoformat()
                ai_payload["condition_filter"]["observation"] = {
                    "description": f"Registro nesta ocorrência, imagem publicada em {stamp}: {label}",
                    "published_at": published_at, "capture_evidence": dict(capture),
                    "image_reference": artifact.reference, "packet_id": packet.packet_id,
                    "confidence": float(result.confidence), "model": result.model,
                    "current_state_verified": False,
                    **({"subject_context": self._subject_context(packet, input_artifact_name)}
                       if self._config.bind_subject_context else {}),
                }
        payload["ai"] = ai_payload
        payload["condition_annotation"] = {
            key: ai_payload["condition_filter"][key]
            for key in ("status", "observable", "reason", "condition_description", "description",
                        "matches", "confidence", "profile_id", "provider_id", "model", "subject_context")
            if key in ai_payload["condition_filter"]
        }
        payload["condition_annotation"].update(
            camera_id=packet.payload.get("camera_id"), frame_ts=packet.payload.get("frame_ts"),
            subject_id=(packet.payload.get("subject") or {}).get("id"),
        )
        if "occurrence_reference" in payload:
            payload["occurrence_enrichment"] = {
                "kind": "context", "text": self._config.condition_description,
                "status": {"matched": "observed", "not_matched": "not_observed"}.get(status, "unknown"),
                "reason": reason or (result.reason if result is not None else "") or None,
            }
        return replace(packet, payload=payload)


def _settings_profiles(settings: Any) -> list[Any]:
    profiles = getattr(settings, "profiles", None)
    if profiles is None and isinstance(settings, dict):
        profiles = settings.get("profiles")
    return list(profiles) if isinstance(profiles, list | tuple) else []


def _record_condition_confidence_telemetry(
    *,
    packet: Packet,
    context: Any,
    result: ConditionEvaluationResult,
) -> None:
    observe_numeric = getattr(context, "observe_telemetry_numeric", None)
    if not callable(observe_numeric):
        return
    try:
        observe_numeric(METRIC_AI_CONDITION_CONFIDENCE, float(result.confidence), now_s=float(resolve_media_ts(packet)))
    except Exception:
        return


def _settings_default_profile_id(settings: Any) -> str:
    value = getattr(settings, "default_profile_id", None)
    if value is None and isinstance(settings, dict):
        value = settings.get("default_profile_id")
    return str(value or "").strip()


def _profile_value(profile: Any, key: str) -> str:
    value = getattr(profile, key, None)
    if value is None and isinstance(profile, dict):
        value = profile.get(key)
    return str(value or "").strip()


def _profile_list_value(profile: Any, key: str) -> list[Any]:
    value = getattr(profile, key, None)
    if value is None and isinstance(profile, dict):
        value = profile.get(key)
    if isinstance(value, list | tuple | set):
        return list(value)
    if value is None:
        return []
    return [value]
