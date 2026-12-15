"""Validate each Automatic provider's complete response before publishing any entry."""

import json
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    TypeAdapter,
    field_serializer,
    model_validator,
)

from .automatic import AutomaticIntent, AutomaticScope, SensitiveFeature


Identifier = Annotated[str, Field(pattern=r"\S")]
Translations = dict[Identifier, str]


class Descriptor(BaseModel):
    # Preserve presentation metadata owned by extensions, but only if safe to serialize.
    model_config = ConfigDict(extra="allow", strict=True, allow_inf_nan=False)
    __pydantic_extra__: dict[str, JsonValue]


class Choice(Descriptor):
    value: Identifier
    title: Translations


class InputField(Descriptor):
    name: Identifier
    type: Literal["text", "number", "boolean", "multiple", "select"]
    title: Translations
    required: bool = False
    minimum: float | None = None
    maximum: float | None = None
    step: float | None = Field(default=None, gt=0)
    choices: list[Choice] = Field(default_factory=list)
    default: JsonValue = None

    @model_validator(mode="after")
    def validate_input(self):
        values = {choice.value for choice in self.choices}
        if self.type in ("select", "multiple"):
            if "choices" not in self.model_fields_set or len(values) != len(self.choices):
                raise ValueError("Choice fields require a list of unique options")
        if self.minimum is not None and self.maximum is not None and self.maximum < self.minimum:
            raise ValueError("Inverted input range")
        if self.default is None:
            return self
        if self.type == "select" and not (isinstance(self.default, str) and self.default in values):
            raise ValueError("Invalid selected option")
        if self.type == "multiple" and not (
            isinstance(self.default, list)
            and all(isinstance(value, str) and value in values for value in self.default)
        ):
            raise ValueError("Invalid selected options")
        if self.type == "boolean" and not isinstance(self.default, bool):
            raise ValueError("Invalid checkbox default")
        if self.type == "text" and not isinstance(self.default, str):
            raise ValueError("Invalid text default")
        if self.type == "number" and (
            type(self.default) not in (int, float)
            or self.minimum is not None
            and self.default < self.minimum
            or self.maximum is not None
            and self.default > self.maximum
        ):
            raise ValueError("Invalid number default")
        return self


class ConfigurationPanel(Descriptor):
    operator: Identifier
    field: Identifier
    minimum_sources: int = Field(ge=0)
    title: Translations | None = None


class Capability(Descriptor):
    id: Identifier
    extension_id: Identifier
    kind: Literal["observation", "consequence"]
    planner: Identifier
    operators: list[Identifier] = Field(default_factory=list)
    title: Translations = Field(default_factory=dict)
    scopes: list[Identifier] = Field(default_factory=list)
    required_consents: list[SensitiveFeature] = Field(default_factory=list)
    required_features: list[Identifier] = Field(default_factory=list)
    managed_only: bool = False
    live_observation: bool = False
    advanced: bool = False
    preparation_validator: Identifier | None = None
    diagnostics_provider: Identifier | None = None
    managed_status_operator: Identifier | None = None
    resource_operator: Identifier | None = None
    resource_hint: Translations | None = None
    resource_consent_fields: list[Identifier] = Field(default_factory=list)
    fields: list[InputField] = Field(default_factory=list)
    resource_fields: list[InputField] = Field(default_factory=list)
    configuration_panels: list[ConfigurationPanel] = Field(default_factory=list)


class Source(Descriptor):
    camera_id: Identifier
    source_id: Identifier
    camera_name: str | None = None
    source_name: str | None = None
    clock_domain: str | None = None
    coverage: str | None = None


class Target(Descriptor):
    id: Identifier
    name: str
    scope: AutomaticScope
    sources: list[Source]
    scope_operator: Identifier | None = None
    reason: str | None = None

    @field_serializer("scope")
    def complete_scope(self, scope: AutomaticScope):
        # The target editor needs all defaulted scope fields even for a minimal camera target.
        return scope.model_dump(mode="json")


class Summary(Descriptor):
    live_observation: bool = False
    notice_filter: dict[Identifier, str] | None = None


class ManagedRule(Descriptor):
    id: str = Field(pattern=r"^managed_[a-z0-9_]+$", max_length=64)
    name: str = ""
    capability: Identifier | None = None
    intent: AutomaticIntent | None = None
    sources: list[Source] = Field(default_factory=list)
    summary: Summary = Field(default_factory=Summary)
    preparation: Identifier | None = None
    previous_preparation: Identifier | None = None
    volatile_preparation: bool = False
    requires_approval: list[Identifier] = Field(default_factory=list)
    reason: str | None = None

    @model_validator(mode="after")
    def validate_reference(self):
        if self.intent and self.intent.id != self.id:
            raise ValueError("Managed activity references must agree")
        return self


class Diagnostic(Descriptor):
    id: Identifier
    diagnostics: dict[Identifier, dict[str, JsonValue]]
    state: str | None = None
    reason: str | None = None


catalog = TypeAdapter(list[Capability])
targets = TypeAdapter(list[Target])
managed = TypeAdapter(list[ManagedRule])
diagnostics = TypeAdapter(list[Diagnostic])


def validate_batch(schema: TypeAdapter, entries) -> list[dict]:
    batch = schema.validate_python(entries, strict=True)
    if schema is catalog:
        # Only the host may provide the built-in capability. Reject the whole
        # malformed batch before it can disable or shadow a valid descriptor.
        identifiers = {item.id for item in batch}
        if "core.record" in identifiers or len(identifiers) != len(batch):
            raise ValueError("Duplicate or reserved Automatic capability")
    # Reject invalid Unicode here too, before the entire response is serialized by the host.
    return json.loads(schema.dump_json(batch, exclude_unset=True))
