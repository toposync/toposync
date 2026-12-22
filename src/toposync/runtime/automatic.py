"""Persisted product intent; extension providers own capability semantics and graphs."""

from __future__ import annotations

import hashlib
import json
import uuid
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

MAX_MANAGED_PREPARATIONS = 4096
LIVE_OBSERVATION = "core.live_observation"
VISIT_CONSUMERS = frozenset({"core.record_occurrence", "core.notify"})
# Release policy, deliberately independent of saved preferences and client input.
AUTOMATIC_AVAILABLE = False


def tracks_visits(graph: dict) -> bool:
    """Opt-in producer contract. Older saved graphs keep their original behavior."""
    nodes = graph.get("nodes")
    return isinstance(nodes, list) and any(
        isinstance(node, dict) and isinstance(node.get("config"), dict)
        and node["config"].get("visit_continuity_seconds") is not None
        for node in nodes
    )


def restored_visit_consumer(node: dict) -> dict:
    """Bind recovery to the running consumer, never the saved or shared producer."""
    if node.get("operator") not in VISIT_CONSUMERS:
        return node
    return {**node, "config": {**node.get("config", {}), "suppress_initial_inventory": True}}


def result_producers(pipelines):
    # Drafts also pass here before the compiler reports schema errors.
    producers = {}
    for pipeline in pipelines:
        meta = pipeline.graph.get("meta")
        if isinstance(meta, dict) and isinstance(meta.get("outputs"), list):
            for output in meta["outputs"]:
                if isinstance(output, dict) and isinstance(output.get("key"), str):
                    producers[output["key"]] = pipeline
    return producers


def suspended_graph(graph: dict, producers=None) -> bool:
    """Follow aliases to their saved producer, including legacy managed results."""
    if AUTOMATIC_AVAILABLE:
        return False
    pending, seen = [graph], set()
    while pending:
        current = pending.pop()
        meta = current.get("meta")
        origin = meta.get("automatic") if isinstance(meta, dict) else None
        if isinstance(origin, dict) and (origin.get("intent_id") or origin.get("managed")):
            return True
        if not isinstance(current.get("nodes"), list):
            continue
        for node in current["nodes"]:
            if not isinstance(node, dict) or node.get("operator") != "core.result_input":
                continue
            config = node.get("config")
            key = config.get("key") if isinstance(config, dict) else None
            if not isinstance(key, str) or key in seen:
                continue
            seen.add(key)
            producer = producers.get(key) if producers else None
            if producer is not None:
                pending.append(producer.graph)
            elif key.startswith("automatic."):
                # Managed providers are never instantiated during suspension.
                # A real manual producer with a similar key is still independent.
                return True
    return False


SensitiveFeature = Literal["tracking", "recognition", "audio", "external", "actuation"]


class AutomaticValue(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, str_strip_whitespace=True)


class AutomaticScope(AutomaticValue):
    kind: Literal["camera", "image_region", "physical_area"] = "camera"
    camera_ids: list[str] = Field(default_factory=list, max_length=64)
    excluded_camera_ids: list[str] = Field(default_factory=list, max_length=64)
    composition_id: str = Field(default="", max_length=128)
    area_id: str = Field(default="", max_length=128)
    region: dict[str, JsonValue] | None = None

    def place_fingerprint(self) -> str | None:
        if self.kind == "camera":
            return None
        place = [self.kind, self.composition_id, self.area_id, self.region]
        return hashlib.sha256(json.dumps(place, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    @model_validator(mode="after")
    def validate_target(self):
        if self.kind in ("camera", "image_region") and len(self.camera_ids) != 1:
            raise ValueError("Select exactly one camera for this scope")
        if self.kind == "physical_area" and not (self.composition_id and self.area_id):
            raise ValueError("A physical area requires a composition and area reference")
        if (self.kind == "image_region") != (self.region is not None):
            raise ValueError("Only image regions require captured region geometry")
        for values in (self.camera_ids, self.excluded_camera_ids):
            if len(values) != len(set(values)) or any(
                not value or len(value) > 128 for value in values
            ):
                raise ValueError("Camera references must be unique nonempty identifiers")
        return self


class AutomaticConsequence(AutomaticValue):
    capability: str = Field(default="core.record", min_length=1, max_length=128)
    parameters: dict[str, JsonValue] = Field(default_factory=dict)


class AutomaticIntent(AutomaticValue):
    id: str = Field(default_factory=lambda: uuid.uuid4().hex, pattern=r"^[a-z0-9_]{1,64}$")
    revision: int = Field(default=1, ge=1)
    name: str = Field(min_length=1, max_length=160)
    capability: str = Field(min_length=1, max_length=128)
    scope: AutomaticScope
    requested: bool = True
    owner_id: str = Field(default="", max_length=128)
    condition: dict[str, JsonValue] = Field(default_factory=dict)
    consequence: AutomaticConsequence = Field(default_factory=AutomaticConsequence)
    customizations: dict[str, JsonValue] = Field(default_factory=dict)
    consents: list[SensitiveFeature] = Field(default_factory=list, max_length=5)

    @model_validator(mode="after")
    def finite_bounded_intent(self):
        if any(ord(character) < 32 for character in self.name):
            raise ValueError("Control characters are not allowed in names")
        if len(json.dumps(self.model_dump(), allow_nan=False).encode()) > 65536:
            raise ValueError("Activity configuration exceeds its size limit")
        return self


class AutomaticState(AutomaticValue):
    revision: int = Field(default=0, ge=0)
    enabled: bool = False
    intents: list[AutomaticIntent] = Field(default_factory=list, max_length=128)
    # Server-owned source authorizations survive restarts and are independent of derived geometry.
    managed_owner_id: str = Field(default="", max_length=128)
    managed_preparations: dict[str, str] = Field(default_factory=dict, max_length=MAX_MANAGED_PREPARATIONS)
    defaults: dict[str, JsonValue] = Field(default_factory=dict)
    blocked_camera_ids: list[str] = Field(default_factory=list, max_length=256)
    denied_features: dict[str, list[SensitiveFeature]] = Field(default_factory=dict, max_length=256)

    @model_validator(mode="after")
    def unique_intents(self):
        if len({item.id for item in self.intents}) != len(self.intents):
            raise ValueError("Duplicate activity identifier")
        if len(json.dumps(self.model_dump(), allow_nan=False).encode()) > 2 * 1024 * 1024:
            raise ValueError("Automatic configuration exceeds its size limit")
        return self

    @property
    def observes_sources(self) -> bool:
        preference = self.defaults.get(LIVE_OBSERVATION)
        return isinstance(preference, dict) and preference.get("enabled") is True

    @property
    def awaiting_initial_owner(self) -> bool:
        return (self.revision == 0 and self.enabled and self.observes_sources
                and not self.managed_owner_id and not self.intents and not self.managed_preparations)

    def permits(self, feature: SensitiveFeature, camera_ids: list[str]) -> bool:
        return not any(
            feature in self.denied_features.get(scope, []) for scope in ["*", *camera_ids]
        )
