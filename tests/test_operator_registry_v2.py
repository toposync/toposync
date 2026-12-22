from __future__ import annotations

import pytest
from pydantic import BaseModel, Field, ValidationError

from toposync.runtime.pipelines import (
    OperatorRegistrationError,
    OperatorRegistry,
    register_core_operators,
)
from toposync_ext_cameras.pipelines import (
    register_camera_core_pipeline_operators,
)
from toposync_ext_streaming.pipelines import register_streaming_pipeline_operators
from toposync_ext_vision.pipelines import register_vision_pipeline_operators


def test_preview_registry_replaces_only_its_sink_runtime() -> None:
    from toposync.runtime.pipelines.preview import PreviewCaptureRuntime, build_preview_registry

    registry = OperatorRegistry()
    original = registry.register_operator(operator_id="core.sink")
    registry.register_operator(operator_id="test.other")
    preview = build_preview_registry(registry)

    sink = preview.get("core.sink")
    assert sink.definition is original
    assert isinstance(sink.runtime_factory({}, None), PreviewCaptureRuntime)
    assert registry.get("core.sink").runtime_factory is None
    assert preview.get("test.other") is registry.get("test.other")
    preview.register_operator(operator_id="test.preview")
    assert registry.get("test.preview") is None


def test_operator_definition_v2_defaults_are_conservative() -> None:
    registry = OperatorRegistry()
    definition = registry.register_operator(operator_id="test.default")

    assert definition.state_kind == "stateless"
    assert definition.ordering == "strict"
    assert definition.resource_kind == "none"
    assert definition.pressure_behavior == "ignore"
    assert definition.default_key_path is None
    assert definition.default_input_policy == {}
    assert definition.default_output_policy == {}
    assert definition.idempotency_key_hint is None
    assert definition.preserves_lifecycle is True
    assert definition.can_drop_updates is True


@pytest.mark.parametrize(
    "declaration",
    [
        {"state_kind": "external_side_effect"},
        {"capabilities": ["  Side_Effect  ", "side_effect"]},
        {"state_kind": "stateful_global", "capabilities": ["side_effect"]},
    ],
)
def test_effect_defaults_to_isolated_and_round_trips(declaration) -> None:
    operator = OperatorRegistry().register_operator(operator_id="test.publish", **declaration)
    serialized = operator.model_dump(mode="json")
    assert serialized["share_strategy"] == "never"
    assert serialized["capabilities"] == ["side_effect"]
    assert type(operator).model_validate(serialized) == operator


@pytest.mark.parametrize(
    "declaration",
    [
        {"state_kind": "external_side_effect", "capabilities": [" PuRe "]},
        {"capabilities": ["pure", " SIDE_EFFECT "]},
        {"state_kind": "external_side_effect", "share_strategy": "by_signature"},
        {"capabilities": ["side_effect"], "share_strategy": "by_signature"},
    ],
)
def test_conflicting_effect_declarations_never_publish(declaration) -> None:
    registry = OperatorRegistry()
    before = registry.revision
    with pytest.raises(OperatorRegistrationError, match="test.publish"):
        registry.register_operator(operator_id="test.publish", **declaration)
    assert registry.revision == before
    assert registry.get("test.publish") is None
    corrected = registry.register_operator(operator_id="test.publish", share_strategy="never")
    assert "side_effect" not in corrected.capabilities
    assert "pure" not in corrected.capabilities


def test_conditional_effect_does_not_mutate_the_catalog_or_override_explicit_effects():
    registry = OperatorRegistry()
    definition = registry.register_operator(
        operator_id="test.switch", state_kind="stateful_per_camera",
        side_effect_when=lambda config: config["send"],
    )
    operator = registry.get("test.switch")
    assert definition.share_strategy == "never" and not definition.capabilities
    assert operator.definition_for({"send": True}).has_external_effect
    assert operator.definition_for({"send": False}) is definition
    assert not definition.has_external_effect
    registry.register_operator(
        operator_id="test.always", capabilities=["side_effect"], side_effect_when=lambda _: False,
    )
    assert registry.get("test.always").definition_for({}).has_external_effect
    with pytest.raises(OperatorRegistrationError):
        registry.register_operator(
            operator_id="test.invalid", side_effect_when=lambda _: True, share_strategy="by_signature",
        )


def test_operator_registry_accepts_v2_metadata_and_lists_it() -> None:
    registry = OperatorRegistry()
    registry.register_operator(
        operator_id="test.camera",
        state_kind="runtime_resource",
        ordering="none",
        resource_kind="camera",
        pressure_behavior="reduce_source_rate",
        default_key_path="payload.subject.id",
        default_input_policy={"queue": {"max_items": 1}},
        default_output_policy={"traffic": {"modality": "video.frame"}},
        idempotency_key_hint="payload.event_id",
        preserves_lifecycle=True,
        can_drop_updates=False,
    )

    [definition] = registry.list_operators()
    assert definition.state_kind == "runtime_resource"
    assert definition.ordering == "none"
    assert definition.resource_kind == "camera"
    assert definition.pressure_behavior == "reduce_source_rate"
    assert definition.default_key_path == "payload.subject.id"
    assert definition.default_input_policy == {"queue": {"max_items": 1}}
    assert definition.default_output_policy == {"traffic": {"modality": "video.frame"}}
    assert definition.idempotency_key_hint == "payload.event_id"
    assert definition.can_drop_updates is False


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("state_kind", "sometimes_stateful"),
        ("ordering", "mostly_ordered"),
        ("resource_kind", "gpu"),
        ("pressure_behavior", "panic"),
    ],
)
def test_operator_registry_rejects_invalid_v2_enum_values(field: str, value: str) -> None:
    registry = OperatorRegistry()

    with pytest.raises(ValidationError):
        registry.register_operator(operator_id=f"test.{field}", **{field: value})


def test_operator_policy_defaults_are_not_shared_between_definitions() -> None:
    registry = OperatorRegistry()
    first = registry.register_operator(operator_id="test.first")
    second = registry.register_operator(operator_id="test.second")

    first.default_input_policy["queue"] = {"max_items": 1}
    first.default_output_policy["traffic"] = {"modality": "video.frame"}

    assert second.default_input_policy == {}
    assert second.default_output_policy == {}


class _AllowlistConfig(BaseModel):
    names: list[str] = Field(default_factory=list)
    scalar_name: str = ""


def test_operator_registry_accepts_output_contract_allowlist_fields() -> None:
    registry = OperatorRegistry()
    definition = registry.register_operator(
        operator_id="test.contract_allowlist",
        config_model=_AllowlistConfig,
        outputs=[
            {
                "name": "out",
                "payload_keys_allowlist_field": "names",
                "artifact_names_allowlist_field": "names",
            }
        ],
    )

    [output] = definition.outputs
    assert output.payload_keys_allowlist_field == "names"
    assert output.artifact_names_allowlist_field == "names"


@pytest.mark.parametrize(
    ("inputs", "outputs", "message"),
    [
        (
            [],
            [{"name": "out", "payload_keys_allowlist_field": "missing"}],
            "unknown config field",
        ),
        (
            [],
            [{"name": "out", "payload_keys_allowlist_field": "scalar_name"}],
            "must be a list of strings",
        ),
        (
            [],
            [
                {
                    "name": "out",
                    "preserves_input_contract": False,
                    "payload_keys_allowlist_field": "names",
                }
            ],
            "cannot combine allowlist fields",
        ),
        (
            [{"name": "in", "payload_keys_allowlist_field": "names"}],
            [{"name": "out"}],
            "cannot declare output contract behavior",
        ),
    ],
)
def test_operator_registry_rejects_invalid_output_contract_metadata(
    inputs: list[dict], outputs: list[dict], message: str
) -> None:
    registry = OperatorRegistry()

    with pytest.raises(OperatorRegistrationError, match=message):
        registry.register_operator(
            operator_id="test.invalid_contract_metadata",
            config_model=_AllowlistConfig,
            inputs=inputs,
            outputs=outputs,
        )


def test_principal_operators_have_v2_runtime_metadata() -> None:
    registry = OperatorRegistry()
    register_core_operators(registry)
    register_camera_core_pipeline_operators(registry)
    register_vision_pipeline_operators(registry)
    register_streaming_pipeline_operators(registry)

    camera_source = registry.get("camera.source")
    assert camera_source is not None
    assert camera_source.definition.state_kind == "runtime_resource"
    assert camera_source.definition.resource_kind == "camera"
    assert camera_source.definition.pressure_behavior == "reduce_source_rate"
    assert camera_source.definition.default_output_policy["queue"]["drop_policy"] == "latest_only"

    snapshot = registry.get("core.stream_state_snapshot")
    assert snapshot is not None
    snapshot_output = next(
        output for output in snapshot.definition.outputs if output.name == "snapshot"
    )
    assert snapshot_output.preserves_input_contract is True
    assert snapshot_output.payload_keys_allowlist_field == "include_payload_keys"
    assert snapshot_output.artifact_names_allowlist_field == "artifact_names"

    vision_detect = registry.get("vision.detect")
    assert vision_detect is not None
    assert vision_detect.definition.resource_kind == "vision_model"
    assert vision_detect.definition.pressure_behavior == "skip_before_compute"

    vision_track = registry.get("vision.track")
    assert vision_track is not None
    assert vision_track.definition.state_kind == "stateful_per_stream"
    assert vision_track.definition.ordering == "strict"

    stationary_event = registry.get("core.stationary_event")
    assert stationary_event is not None
    assert stationary_event.definition.state_kind == "stateful_per_subject"
    assert stationary_event.definition.default_key_path == "payload.subject.id"

    velocity = registry.get("camera.velocity_estimation")
    assert velocity is not None
    assert velocity.definition.state_kind == "stateful_per_subject"
    assert velocity.definition.ordering == "per_key"

    notify = registry.get("core.notify")
    assert notify is not None
    assert notify.definition.state_kind == "external_side_effect"
    assert notify.definition.pressure_behavior == "block"
    assert notify.definition.idempotency_key_hint == "payload.event_id"

    publish = registry.get("stream.publish_video")
    assert publish is not None
    assert publish.definition.resource_kind == "stream_writer"
    assert publish.definition.pressure_behavior == "reduce_source_rate"


def test_extension_metrics_are_serialized_and_validate_ranges():
    registry = OperatorRegistry()
    definition = registry.register_operator(operator_id="test.external", telemetry_metrics=[{
        "id": "example.score", "label": "Score", "labels": {"pt-BR": "Índice"},
        "minimum": -1, "maximum": 2,
    }])
    metric = definition.model_dump()["telemetry_metrics"][0]
    assert metric["labels"]["pt-BR"] == "Índice"
    assert (metric["minimum"], metric["maximum"]) == (-1, 2)
    for items in [
        [{"id": "bad/id", "label": "Invalid"}],
        [{"id": "test.score", "label": "Invalid", "maximum": 0}],
        [{"id": "test.score", "label": "Invalid", "maximum": float("nan")}],
        [{"id": "test.score", "label": "Duplicate"}] * 2,
    ]:
        with pytest.raises(ValidationError):
            OperatorRegistry().register_operator(operator_id="test.invalid", telemetry_metrics=items)


def test_shared_metric_rejects_incompatible_scales():
    registry = OperatorRegistry()
    metric = {"id": "example.temperature", "label": "Temperature", "minimum": -20, "maximum": 100, "unit": "°C"}
    registry.register_operator(operator_id="test.first", telemetry_metrics=[metric])
    registry.register_operator(operator_id="test.second", telemetry_metrics=[metric])
    with pytest.raises(OperatorRegistrationError, match="Conflicting telemetry"):
        registry.register_operator(operator_id="test.third", telemetry_metrics=[{**metric, "maximum": 200}])
