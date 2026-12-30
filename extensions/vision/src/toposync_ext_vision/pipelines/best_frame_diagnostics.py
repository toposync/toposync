"""Configuration advice for the image path carrying a best-frame selection."""

from __future__ import annotations

from dataclasses import dataclass, replace
from math import inf

from toposync.runtime.pipelines.flow_limiter import FlowLimiter
from toposync.runtime.pipelines.images import normalize_artifact_name
from toposync.runtime.pipelines.operator_registry import OperatorDiagnostic
from toposync.runtime.pipelines.recommendations import DiagnosticPathNode

from .schemas import selection_budget_ms


def _input_name(step: DiagnosticPathNode) -> str:
    return normalize_artifact_name(step.node.normalized_config.get("input_artifact_name"))


def _limit(step: DiagnosticPathNode) -> float | None:
    operator = step.node.operator_id
    config = step.node.normalized_config
    if operator == "core.fps_reducer" or (
        operator == "vision.best_frame" and config["policy"] == "window"
    ):
        return config["target_fps"]
    if operator == "core.throttle":
        return 1 / config["interval_seconds"]
    if operator == "core.velocity_throttle":
        return 1 / min(config["moving_interval_seconds"], config["stopped_interval_seconds"])
    if operator == "core.debounce":
        return 1 / config["quiet_period_seconds"]
    return None


@dataclass(frozen=True)
class _Input:
    # A union of possible units lets us require a single type on *all* primary inputs.
    units: frozenset[str] = frozenset({"frame"})
    detector: str = ""
    motion: bool = False
    silent_gate: bool = False
    bound: tuple[float, str] = (inf, "")
    limiter: str = ""
    stores: frozenset[tuple[str, str]] = frozenset()


def _merge(inputs: list[_Input]) -> _Input:
    if not inputs:
        return _Input()
    if len(inputs) == 1:
        return inputs[0]
    return _Input(
        units=frozenset().union(*(item.units for item in inputs)),
        detector=next((item.detector for item in inputs if item.detector), ""),
        motion=all(item.motion for item in inputs),
        silent_gate=any(item.silent_gate for item in inputs),
        bound=min(item.bound for item in inputs),
        limiter=next((item.limiter for item in inputs if item.limiter), ""),
        stores=frozenset().union(*(item.stores for item in inputs)),
    )


def _event_producer(step: DiagnosticPathNode) -> bool:
    if step.node.operator_id == "vision.detect":
        return step.node.normalized_config["emit_mode"] == "events"
    capabilities = step.definition.capabilities
    return "event" in capabilities or (
        "split_stream" in capabilities and "merge" not in capabilities
    )


def _without_idle(step: DiagnosticPathNode) -> bool:
    operator = step.node.operator_id
    if operator == "camera.motion_gate":
        return not step.node.normalized_config["emit_when_idle"]
    if operator in {"camera.motion_bgsub_adaptive", "camera.motion_sample_bg"}:
        return step.node.normalized_config["filter_when_inactive"]
    return False


def _upstream(step: DiagnosticPathNode, state: _Input, artifact: str) -> _Input:
    node = step.node
    operator, config = node.operator_id, node.normalized_config
    if operator == "camera.source" and config.get("fps"):
        return replace(state, bound=(config["fps"], node.node_id))
    if operator == "vision.track":
        return replace(state, units=frozenset({"track"}))
    if _event_producer(step):
        return replace(state, units=frozenset({"event"}))
    if operator in {"vision.detect", "vision.synthetic_detection_source"}:
        # An interval on the detector still limits the number of *analyzed* scenes.
        interval = config.get("inference_interval_seconds") or config.get("interval_seconds")
        return replace(
            state,
            units=frozenset({"detections"}),
            detector=node.node_id,
            bound=min(state.bound, (1 / interval, node.node_id)) if interval else state.bound,
            silent_gate=state.silent_gate or (state.motion and config.get("emit_mode") == "filter"),
            limiter=node.node_id if config.get("inference_interval_seconds") else "",
        )
    if operator == "core.store_images":
        return replace(state, stores=state.stores | {(_input_name(step), node.node_id)})
    if operator == "camera.motion_gate":
        state = replace(state, motion=_input_name(step) == artifact)
    elif operator in {"camera.image_crop", "camera.image_perspective_crop", "camera.image_resize"}:
        # Motion boxes describe the original plane. A later transform may change it.
        destination = config.get("output_artifact_name") or _input_name(step)
        if destination == artifact:
            state = replace(state, motion=False)
    if _without_idle(step):
        state = replace(state, silent_gate=True)
    limit = _limit(step)
    if limit:
        return replace(state, limiter=node.node_id, bound=min(state.bound, (limit, node.node_id)))
    return state


def _inputs(path: list[DiagnosticPathNode], target: str, artifact: str) -> _Input:
    outputs = {}
    for step in path:
        state = _merge([outputs[edge.source_node_id, edge.source_port] for edge in step.inputs])
        if step.node.node_id == target:
            return state
        for port in step.definition.outputs:
            parent = state if port.preserves_input_contract else _Input()
            fields = step.node.normalized_config.get(port.payload_keys_allowlist_field)
            if fields:
                units = parent.units
                if "track" in units and not {"subject", "event_id"}.issubset(fields):
                    units = (units - {"track"}) | {"event"}
                if "detections" in units and "vision" not in fields:
                    units = (units - {"detections"}) | {"frame"}
                parent = replace(
                    parent,
                    units=units,
                    motion=parent.motion and "motion" in fields,
                    stores=parent.stores if "stored_images" in fields else frozenset(),
                )
            outputs[step.node.node_id, port.name] = _upstream(step, parent, artifact)
    raise ValueError("Missing selector in diagnostic path")


def _downstream(path, target, initial, visit):
    """Summarize each output once, even when branches repeatedly converge."""
    outputs = {}
    for step in path:
        if step.node.node_id == target:
            state = initial
        else:
            parents = [
                outputs[edge.source_node_id, edge.source_port]
                for edge in step.inputs
                if (edge.source_node_id, edge.source_port) in outputs
            ]
            if not parents:
                continue
            state = visit(step, parents)
        if state is not None:
            for port in step.definition.outputs:
                if port.preserves_input_contract:
                    outputs[step.node.node_id, port.name] = state


def _window(config, path, target, source, report):
    rate = config["target_fps"]
    period = 1 / rate
    if config["strategy"] == "visual" and source.detector:
        report(
            "after_detection",
            "Detection already ran on this image.",
            "Move selection before detection to save inference or choose detected scenes.",
            related_node_id=source.detector,
        )
    limit, related = source.bound
    if limit <= rate:
        report(
            "few_candidates",
            f"The input at {related} allows up to {limit:g} FPS for a target of {rate:g} FPS.",
            "Increase input cadence or remove an earlier limit.",
            related_node_id=related,
            input_fps=round(limit, 4),
            target_fps=rate,
        )
    elif source.limiter:
        report(
            "serial_limits",
            f"Another rate limiter at {source.limiter} can discard candidates.",
            "Use one rate control for this part of the pipeline.",
            related_node_id=source.limiter,
        )
    elif limit * config["maximum_age_ms"] <= 1000:
        report(
            "age_window",
            "The age budget leaves at most one candidate at the configured input rate.",
            "Increase the input rate or allow older frames within the detector budget.",
            maximum_age_ms=config["maximum_age_ms"],
            window_ms=round(period * 1000, 3),
            input_fps=round(limit, 4),
        )

    def visit(step, parents):
        detected = all(parent[0] for parent in parents)
        silent = any(parent[1] for parent in parents)
        operator = step.node.operator_id
        settings = step.node.normalized_config
        identifier = step.node.node_id
        if operator == "vision.track":
            if source.detector:
                report(
                    "tracking_gap",
                    "Scene selection before tracking can hide observations.",
                    "Select evidence on a separate branch.",
                    related_node_id=identifier,
                    reason="between",
                )
            if period >= settings["close_after_seconds"]:
                report(
                    "tracking_gap",
                    "The selection period reaches the tracker closing timeout.",
                    "Increase the cadence or review the closing timeout.",
                    related_node_id=identifier,
                    reason="too_slow",
                )
            if silent and settings["pause_when_gate_closed"]:
                report(
                    "tracking_gap",
                    "Motion filtering can hide the closed gate from the tracker.",
                    "Deliver idle observations if the tracker should pause.",
                    related_node_id=identifier,
                    reason="idle",
                )
            return None
        if operator == "vision.detect":
            if detected:
                return None
            limiter = FlowLimiter.for_operator(step.definition, settings)
            bound = limiter.profile.max_packet_age_ms if limiter else None
            if bound and min(period * 1000, config["maximum_age_ms"]) > selection_budget_ms(bound):
                report(
                    "detector_age",
                    f"Detector {identifier} rejects packets older than {bound:g} ms.",
                    "The selector reserves time for delivery. Lower the maximum age or shorten the window.",
                    related_node_id=identifier,
                    limit_ms=round(bound, 3),
                    budget_ms=round(selection_budget_ms(bound), 3),
                )
            if source.motion and settings["emit_mode"] == "filter":
                silent = True
            if settings["inference_interval_seconds"] > 0:
                report(
                    "detector_interval",
                    f"Detector {identifier} can skip selected images.",
                    "Set its inference interval to zero to use the selector's rate.",
                    related_node_id=identifier,
                )
            detected = True
        elif not detected and _limit(step):
            if operator == "vision.best_frame":
                # The next selector diagnoses its own upstream bound.
                return None
            report(
                "serial_limits",
                f"The rate limit at {identifier} can discard selected images.",
                "Use one rate control for this part of the pipeline.",
                related_node_id=identifier,
            )
        if _event_producer(step):
            return None
        return detected, silent or _without_idle(step)

    _downstream(path, target, (False, source.silent_gate), visit)


def _evidence(config, path, target, source, report):
    image = normalize_artifact_name(config["input_artifact_name"])
    for key, identifier in sorted(source.stores):
        if key == image:
            report(
                "evidence_path",
                "An earlier store already writes this image key.",
                "Move storage after selection on a dedicated branch.",
                related_node_id=identifier,
                reason="prior_store",
            )

    def visit(step, parents):
        keys = frozenset.intersection(*(parent[0] for parent in parents))
        stored = frozenset().union(*(parent[1] for parent in parents))
        identifier = step.node.node_id
        operator = step.node.operator_id
        settings = step.node.normalized_config
        key = _input_name(step)

        def warn(reason, message, suggestion):
            report("evidence_path", message, suggestion, related_node_id=identifier, reason=reason)

        if (
            operator in {"core.store_images", "vision.crop_objects", "core.notify"}
            and key not in keys
        ):
            warn(
                "wrong_input",
                f"Step {identifier} uses a different image.",
                "Match the selected artifact name along the evidence branch.",
            )
        if operator == "core.store_images":
            stored = stored | {key}
        elif operator == "vision.crop_objects":
            if settings["missing_policy"] == "drop":
                warn(
                    "drops_packets",
                    f"Crop {identifier} may discard event updates without an image.",
                    "Pass the packet through when the crop is missing.",
                )
            destination = settings["output_artifact_name"]
            if destination in stored:
                report(
                    "stored_key_collision",
                    f"Crop {identifier} reuses an earlier stored image key.",
                    "Choose a unique output name for the evidence.",
                    severity="error",
                    related_node_id=identifier,
                )
            if key in keys:
                keys = keys | {destination}
        elif operator == "core.notify":
            if settings.get("stored_image_policy", "legacy") != "latest_for_input":
                warn(
                    "confidence",
                    "Confidence can override the selected image at notification close.",
                    "Select the last stored image for the configured input.",
                )
            elif key not in stored:
                warn(
                    "wrong_input",
                    f"No selection was stored for notification {identifier}.",
                    "Store the selected artifact under the same name before notifying.",
                )
        elif step.definition.requires_artifacts and key in keys:
            warn(
                "needs_pixels",
                f"Step {identifier} may need pixels on every update.",
                "Move this consumer to a branch before evidence selection.",
            )
        if _event_producer(step):
            return None
        return keys, stored

    stored = frozenset(key for key, _ in source.stores if key != image)
    _downstream(path, target, (frozenset({image}), stored), visit)


def best_frame_diagnostics(config, context):
    if "primary_path" not in context:
        return []
    path = list(context["primary_path"]())
    target = context["node_id"]
    source = _inputs(path, target, normalize_artifact_name(config["input_artifact_name"]))
    findings = {}

    def report(code, message, suggestion, *, severity="warning", **details):
        key = (code, details.get("related_node_id"), details.get("reason"))
        findings[key] = OperatorDiagnostic(
            severity=severity,
            code=f"best_frame_{code}",
            message=message,
            suggestion=suggestion,
            details=details,
        )

    strategy, policy = config["strategy"], config["policy"]
    if strategy == "passage" and source.units != {"track"}:
        report(
            "requires_tracking",
            "Individual tracked passages are required on every input.",
            "Add object tracking. A single detection cannot identify a passage.",
            severity="error",
        )
    elif strategy == "detections" and source.units != {"detections"}:
        report(
            "requires_detections",
            "Annotated detection frames are required on every input.",
            "Use Object Detection in Annotate or Filter mode before this step.",
            severity="error",
        )
    elif policy == "window" and source.units & {"event", "track"}:
        report(
            "event_input",
            "A selection window cannot consume individual event lifecycles.",
            "Use a frame stream or select evidence per passage.",
            severity="error",
        )
    else:
        if strategy == "visual" and config["region"] == "auto" and not source.motion:
            report(
                "motion_fallback",
                "Selection will evaluate the full image when motion regions are missing.",
                "Add the motion gate on the same image before selection to prioritize motion.",
                severity="info",
            )
        if policy == "window":
            _window(config, path, target, source, report)
        elif policy == "improvement":
            _evidence(config, path, target, source, report)
    return list(findings.values())
