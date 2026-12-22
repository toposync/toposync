"""Resolve product intentions into the existing pipeline and demand contracts."""

from __future__ import annotations

import hashlib
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from . import automatic, automatic_providers
from .automatic import LIVE_OBSERVATION, MAX_MANAGED_PREPARATIONS, AutomaticIntent, AutomaticState
from .config_store import Pipeline, PipelineAlreadyExistsError
from .pipelines.demands import DemandRequest, append_consequence
from .pipelines.recommendations import PipelineActivationError
from .pipelines.runtime import Lifecycle
from .pipelines.templates import camera_names_by_id
from .pipelines.occurrence_sink import RecordActivityParameters
from .pipelines.operators_gates import (
    ScheduleGateConfig,
    _normalize_weekdays,
    evaluate_schedule_gate,
)


class AutomaticController:
    def __init__(
        self, *, store, services, operators, demands, compiler,
        check_compiled_activation=None, preserve_notice_origins=None,
    ):
        self.store, self.services, self.operators = store, services, operators
        self.demands, self.compiler = demands, compiler
        self.check_compiled_activation = check_compiled_activation
        self.config = None
        self.state = AutomaticState()
        self.capabilities = {}
        self.leases = {}
        # Only an explicit creation in this process may notify its starting inventory.
        self._new_visit_intents: set[str] = set()
        self.statuses = {}
        self.managed_rules = {}
        self.preserve_notice_origins = preserve_notice_origins
        self._checked_notice_rules = set()
        self.managed_intents = []
        self.managed_pipelines = []
        self.managed_statuses = {}
        self.last_results = {}
        self._privacy_barrier = None
        self.revoke = None
        self.failed_demands = {}
        self.provider_failures: dict[str, str] = {}
        self._provider_revision = None
        self._catalog_entries = {}
        self._catalog_ready = False
        self.stale_preparations = set()
        self._prepared = False
        self._managed_recheck_at = float("inf")
        self.demands.pipeline_allowed = self.pipeline_allowed

    @property
    def available(self):
        return automatic.AUTOMATIC_AVAILABLE

    def suspended_activities(self, owner):
        return not self.available and self.state.enabled and (
            any(item.requested and item.owner_id == owner for item in self.state.intents)
            or bool(self.state.managed_preparations and self._managed_owner(self.state) == owner)
        )

    def _refresh_providers(self, config):
        revision = (
            hashlib.sha256(config.model_dump_json().encode()).digest(),
            self.services.revision,
            self.operators.revision,
        )
        if revision != self._provider_revision:
            self._provider_revision = revision
            self.provider_failures.clear()
            self._catalog_entries.clear()
            self._catalog_ready = False
            self._prepared = False

    def retry_failed_providers(self):
        # Keep successful catalog results. Targets and diagnostics are fresh on each status read.
        if any(name.startswith("automatic.catalog.") for name in self.provider_failures):
            self._catalog_ready = False
        if not self._catalog_ready or any(name.startswith("automatic.managed.") for name in self.provider_failures):
            self._prepared = False
        self.provider_failures.clear()

    async def _prepare_catalog(self, config):
        if self._catalog_ready:
            return
        record_parameters = RecordActivityParameters.model_json_schema()
        entries = [
            {
                "id": "core.record",
                "kind": "consequence",
                "extension_id": "core",
                "title": {"en": "Record activity locally", "pt-BR": "Registrar atividade local"},
                "operators": ["core.record_occurrence"],
                "required_consents": [],
                "parameters_schema": record_parameters,
                "fields": [
                    {"name": "captures_enabled", "type": "boolean",
                     "title": {"en": "Retain event images", "pt-BR": "Reter imagens do evento"}},
                    {"name": "capture_rate", "type": "number", "step": 1,
                     "title": {"en": "Images per second", "pt-BR": "Imagens por segundo"}},
                    {"name": "capture_profile", "type": "select",
                     "title": {"en": "Image profile", "pt-BR": "Perfil das imagens"},
                     "choices": [{"value": "light", "title": {"en": "Light · up to 320 pixels", "pt-BR": "Leve · até 320 pixels"}},
                                 {"value": "intermediate", "title": {"en": "Intermediate · up to 640 pixels", "pt-BR": "Intermediário · até 640 pixels"}}]},
                    {"name": "capture_retention_hours", "type": "number",
                     "title": {"en": "Image retention (hours)", "pt-BR": "Retenção das imagens (horas)"}},
                    {"name": "capture_max_bytes_per_event", "type": "number", "step": 1,
                     "title": {"en": "Image budget per event (bytes)", "pt-BR": "Orçamento de imagens por evento (bytes)"}},
                    {"name": "retention_days", "type": "number",
                     "title": {"en": "Event and text retention (days)", "pt-BR": "Retenção de eventos e texto (dias)"}},
                    {"name": "notice_priority", "type": "select",
                     "title": {"en": "Notification priority", "pt-BR": "Prioridade do aviso"},
                     "choices": [
                         {"value": "high", "title": {"en": "High", "pt-BR": "Alta"}},
                         {"value": "medium", "title": {"en": "Medium", "pt-BR": "Média"}},
                         {"value": "low", "title": {"en": "Low", "pt-BR": "Baixa"}},
                     ]},
                    {"name": "notice", "type": "select",
                     "title": {"en": "Local notice", "pt-BR": "Aviso local"},
                     "choices": [
                         {"value": "none", "title": {"en": "Record only", "pt-BR": "Somente registrar"}},
                         {"value": "in_app", "title": {"en": "Show in Toposync notifications", "pt-BR": "Mostrar nas notificações do Toposync"}},
                         {"value": "simulated", "title": {"en": "Simulated receipt", "pt-BR": "Recibo simulado"}},
                     ]},
                ],
            }
        ]
        for field in entries[0]["fields"]:
            field.update({key: value for key, value in record_parameters["properties"][field["name"]].items()
                          if key in {"default", "minimum", "maximum"}})
        for identifier in self.services.list_ids("automatic.catalog."):
            if identifier not in self._catalog_entries:
                batch = await self._provider(identifier, automatic_providers.catalog)
                if identifier not in self.provider_failures:
                    self._catalog_entries[identifier] = batch
            entries.extend(self._catalog_entries.get(identifier, []))
        disabled = (
            set(
                config.settings.core.get("extension_management", {}).get(
                    "disabled_extension_ids", []
                )
            )
            if config
            else set()
        )
        found = {}
        for entry in entries:
            if entry["id"] in found:
                found[entry["id"]].update(available=False, reason="duplicate_capability")
                continue
            missing = [
                operator
                for operator in entry.get("operators", [])
                if self.operators.get(operator) is None
                or self.operators.get(operator).owner in disabled
            ]
            found[entry["id"]] = {
                "title": {},
                "required_consents": [],
                **entry,
                "available": not missing and entry["extension_id"] not in disabled,
                "missing_operators": missing,
            }
        self.capabilities = found
        self._catalog_ready = True

    async def _provider(self, identifier, schema, **kwargs):
        if identifier in self.provider_failures:
            return []
        try:
            entries = await self.services.call(identifier, **kwargs)
        except Exception:
            self.provider_failures[identifier] = "provider_unavailable"
            return []
        try:
            return automatic_providers.validate_batch(schema, entries)
        except Exception:
            # Never include extension input, validation text or private settings in diagnostics.
            self.provider_failures[identifier] = "invalid_descriptor"
            return []

    def provider_status(self):
        return {
            "provider_errors": sorted(self.provider_failures),
            "provider_error_reasons": dict(self.provider_failures),
        }

    async def targets(self, config):
        targets = []
        for identifier in self.services.list_ids("automatic.targets."):
            targets.extend(await self._provider(identifier, automatic_providers.targets, configuration=config))
        return targets

    async def discover_managed(self, config, state=None):
        if not self.available:
            return {}
        self._refresh_providers(config)
        if state is None:
            state = AutomaticState.model_validate(config.settings.core.get("automatic", {}))
        return await self._managed_rules(config, state)

    async def _managed_rules(self, config, state):
        rules = {}
        existing = {item.id for item in AutomaticState.model_validate(config.settings.core.get("automatic", {})).intents}
        occupied = {output["key"] for pipeline in config.pipelines for output in pipeline.graph.get("meta", {}).get("outputs", [])}
        for provider in self.services.list_ids("automatic.managed."):
            for item in await self._provider(provider, automatic_providers.managed, configuration=config):
                if item.get("summary", {}).get("live_observation") and not state.observes_sources:
                    continue
                key = item["id"]
                if key in rules or key in existing or "automatic." + key in occupied:
                    continue
                rules[key] = item
        notice_rules = {key: item for key, item in rules.items()
                        if item.get("summary", {}).get("notice_filter") and key not in self._checked_notice_rules}
        if notice_rules and self.preserve_notice_origins:
            await self.preserve_notice_origins(notice_rules, self._managed_owner(self.state))
            self._checked_notice_rules.update(notice_rules)
        # Explicit activities and managed protections get capacity before passive observations.
        return dict(sorted(rules.items(), key=lambda pair: bool(pair[1].get("summary", {}).get("live_observation"))))

    @staticmethod
    def managed_summary(rule):
        return {
            **rule.get("summary", {}),
            "id": rule["id"], "name": rule.get("name", ""), "capability": rule.get("capability", ""),
            "eligible": bool(rule.get("intent")), "sources": rule.get("sources", []), "reason": rule.get("reason"),
        }

    @staticmethod
    def _managed_preparation_upgrades(state, rules):
        return {
            key: rule["preparation"] for key, rule in rules.items()
            if rule.get("preparation") and rule.get("previous_preparation")
            and rule["previous_preparation"] == state.managed_preparations.get(key)
            and rule["preparation"] != rule["previous_preparation"]
        }

    @staticmethod
    def _managed_owner(state):
        if state.managed_owner_id:
            return state.managed_owner_id
        owners = {item.owner_id for item in state.intents}
        return next(iter(owners)) if len(owners) == 1 else ""

    def _managed_intents(self, state, rules):
        owner = self._managed_owner(state)
        return [AutomaticIntent.model_validate({**item["intent"], "owner_id": owner})
                for item in rules.values() if item.get("intent")]

    @property
    def active_intents(self):
        return [*self.state.intents, *self.managed_intents]

    def extension_dependents(self, config):
        dependencies = {}
        for pipeline in [*config.pipelines, *self.managed_pipelines]:
            info = pipeline.graph.get("meta", {}).get("automatic", {})
            extensions = set(info.get("extension_ids", []))
            for node in pipeline.graph.get("nodes", []):
                operator = self.operators.get(node["operator"])
                if operator is not None and operator.owner:
                    extensions.add(operator.owner)
            dependencies[pipeline.name] = extensions
        outputs = {output["key"]: pipeline.name for pipeline in [*config.pipelines, *self.managed_pipelines]
                   for output in pipeline.graph.get("meta", {}).get("outputs", [])}
        dependents = {}
        for pipeline in [*config.pipelines, *self.managed_pipelines]:
            extensions = set(dependencies[pipeline.name])
            binding = pipeline.graph.get("meta", {}).get("result_consumer", {})
            producer = outputs.get(binding.get("request", {}).get("result_key"))
            extensions.update(dependencies.get(producer, set()))
            for extension in extensions - {"core"}:
                dependents.setdefault(extension, []).append({
                    "id": pipeline.name, "name": pipeline.display_name or pipeline.name,
                })
        return dependents

    async def prepare_config(self, config):
        self.config = config
        self.state = AutomaticState.model_validate(config.settings.core.get("automatic", {}))
        if not self.available:
            # Keep the saved state for privacy and historical authorization, without
            # running extension code or deriving new producers in the background.
            self.managed_pipelines.clear()
            self.managed_intents.clear()
            self.statuses = {
                item.id: {"state": "paused", "reason": "automatic_suspended", "requested": item.requested}
                for item in self.state.intents
            }
            return
        self._refresh_providers(config)
        await self._prepare_catalog(config)
        if self._prepared and time.monotonic() < self._managed_recheck_at:
            return
        validators = {key: value.get("preparation_validator") for key, value in self.capabilities.items()}
        stale = set()
        intents = {item.id: item for item in self.state.intents}
        for pipeline in config.pipelines:
            info = pipeline.graph.get("meta", {}).get("automatic", {})
            intent = intents.get(info.get("intent_id"))
            validator = validators.get(intent.capability) if intent else None
            if not validator:
                continue
            try:
                valid = await self.services.call(validator, intent=intent, configuration=config,
                                                 preparation=info.get("preparation"))
            except Exception:
                valid = False
            if valid is not True:
                stale.add(intent.id)
        self.managed_rules = await self._managed_rules(config, self.state)
        self._managed_recheck_at = (time.monotonic() + 15 if self.state.enabled and any(
            item.get("volatile_preparation") for item in self.managed_rules.values()
        ) else float("inf"))
        self.managed_intents = self._managed_intents(self.state, self.managed_rules)
        self.managed_pipelines, self.managed_statuses = await self._plan_managed(self.state, config, self.managed_intents)
        upgraded = self._managed_preparation_upgrades(self.state, self.managed_rules)
        for pipeline in self.managed_pipelines:
            info = pipeline.graph["meta"]["automatic"]
            identifier = info["intent_id"]
            approved = upgraded.get(identifier, self.state.managed_preparations.get(identifier))
            if not approved and not self.state.managed_owner_id and self._managed_owner(self.state):
                # An existing, reviewed physical observation by the same owner qualifies
                # only its own source/geometry. Other legacy installations need review.
                for existing in config.pipelines:
                    previous = existing.graph.get("meta", {}).get("automatic", {})
                    if previous.get("intent_id") in stale or previous.get("intent_id") not in intents:
                        continue
                    previous_intent = intents[previous["intent_id"]]
                    if previous_intent.scope.composition_id != info.get("composition_id"):
                        continue
                    source_keys = [(source["camera_id"], source["source_id"]) for source in info["sources"]]
                    reviewed_keys = [(source.get("camera_id"), source.get("source_id")) for source in previous.get("sources", [])]
                    if reviewed_keys == source_keys and previous.get("preparation"):
                        approved = info["preparation"]
                        break
            if approved != info.get("preparation"):
                stale.add(identifier)
        # An existing approval for a replaced source cannot be bypassed by adding
        # a new dependent projection or protection before reviewing the change.
        for key, rule in self.managed_rules.items():
            for required in rule.get("requires_approval", []):
                previous = self.state.managed_preparations.get(required)
                current = self.managed_rules.get(required, {}).get("preparation")
                if previous and current and previous != current:
                    stale.add(key)
        self.stale_preparations = stale
        self._prepared = True

    def pipeline_allowed(self, pipeline):
        if self.config is None:
            return not automatic.suspended_graph(pipeline.graph)
        outputs = automatic.result_producers([*self.config.pipelines, *self.managed_pipelines])
        nodes, pending, seen = [], [pipeline], set()
        while pending:
            current = pending.pop()
            if current.name in seen:
                continue
            seen.add(current.name)
            info = current.graph.get("meta", {}).get("automatic", {})
            if not self.available and (info.get("intent_id") or info.get("managed")):
                return False
            if info.get("intent_id") in self.stale_preparations:
                return False
            if info.get("status", {}).get("reason") == "extension_unavailable":
                return False
            disabled = self.config.settings.core.get("extension_management", {}).get("disabled_extension_ids", [])
            if set(info.get("extension_ids", [])).intersection(disabled):
                return False
            nodes.extend(current.graph.get("nodes", []))
            for node in current.graph.get("nodes", []):
                if node["operator"] == "core.result_input":
                    producer = outputs.get(node["config"]["key"])
                    if producer is None:
                        return False
                    pending.append(producer)
        policy = self._privacy_barrier or self.state
        cameras = {
            str(node.get("config", {}).get("camera_id"))
            for node in nodes
            if node.get("config", {}).get("camera_id")
        }
        disabled = set(
            self.config.settings.core.get("extension_management", {}).get(
                "disabled_extension_ids", []
            )
        )
        features = set()
        for node in nodes:
            # Result references are expanded by the compiler, not registered as operators.
            if node["operator"] == "core.result_input":
                continue
            operator = self.operators.get(node["operator"])
            if operator is None or operator.owner in disabled:
                return False
            features.update(operator.definition.capabilities)
        if features.intersection(
            {"vision", "tracking", "ai", "audio", "motion"}
        ) and cameras.intersection(policy.blocked_camera_ids):
            return False
        return all(
            policy.permits(feature, list(cameras))
            for feature in ("tracking", "recognition", "audio", "external", "actuation")
            if feature in features
        )

    async def preview(self, state: AutomaticState, config, *, rules=None, check_activation=True):
        if not self.available:
            raise ValueError("automatic_suspended")
        if rules is None:
            rules = await self.discover_managed(config, state)
        await self._prepare_catalog(config)
        # Share one diagnostics context per server for this review only.
        activation_contexts = {} if check_activation else None
        plans, statuses = await self._plan_intents(
            state, config, state.intents, activation_contexts=activation_contexts
        )
        managed, managed_statuses = await self._plan_managed(
            state, config, self._managed_intents(state, rules), activation_contexts=activation_contexts
        )
        return [*plans, *managed], {**statuses, **managed_statuses}

    async def _plan_managed(self, state, config, intents, *, activation_contexts=None):
        plans, statuses = [], {}
        for intent in intents:
            try:
                planned, status = await self._plan_intents(
                    state, config, [intent], managed=True, activation_contexts=activation_contexts
                )
            except (ValueError, RuntimeError, KeyError):
                # Optional provider/configuration errors must not stop unrelated pipelines.
                statuses[intent.id] = {"state": "unavailable", "reason": "invalid_preparation", "sources": []}
            else:
                plans.extend(planned)
                statuses.update(status)
        return plans, statuses

    async def _plan_intents(self, state, config, intents, *, managed=False, activation_contexts=None):
        plans, statuses = [], {}
        for original in intents:
            capability = self.capabilities.get(original.capability)
            consequence = self.capabilities.get(original.consequence.capability)
            if (
                capability is None
                or not capability["available"]
                or consequence is None
                or not consequence["available"]
            ):
                statuses[original.id] = {
                    "state": "unavailable",
                    "reason": "extension_unavailable",
                    "sources": [],
                }
                continue
            if not managed and (capability.get("managed_only") or consequence.get("managed_only")):
                raise ValueError("This activity is managed by its provider")
            if capability.get("kind") != "observation" or consequence.get("kind") != "consequence":
                raise ValueError("Select an observation and a consequence")
            if capability.get("scopes") and original.scope.kind not in capability["scopes"]:
                raise ValueError("This observation requires another scope")
            required = set(capability.get("required_consents", [])) | set(
                consequence.get("required_consents", [])
            )
            if not required <= set(original.consents):
                raise ValueError(
                    "Specific consent required: "
                    + ", ".join(sorted(required - set(original.consents)))
                )
            defaults = state.defaults.get(original.capability, {})
            if not isinstance(defaults, dict):
                raise ValueError("Capability defaults must be an object")
            effective = original.model_copy(
                update={"condition": {**defaults, **original.condition, **original.customizations}}
            )
            plan = await self.services.call(
                capability["planner"], intent=effective, configuration=config
            )
            sources = plan.get("sources", [])
            cameras = [source["camera_id"] for source in sources]
            denied = [
                feature
                for feature in capability.get("required_features", []) + list(required)
                if not state.permits(feature, cameras)
            ]
            if denied or set(cameras).intersection(state.blocked_camera_ids):
                statuses[original.id] = {
                    "state": "blocked",
                    "reason": "privacy_policy",
                    "sources": sources,
                }
                continue
            statuses[original.id] = {
                **plan.get("summary", {}),
                "state": plan.get("state", "preparing"),
                "reason": plan.get("reason"),
                "sources": sources,
                "limitations": plan.get("limitations", []),
            }
            graph = plan.get("graph")
            if graph is None:
                continue
            tracks_visits = automatic.tracks_visits(graph)
            association = effective.condition.get("association")
            scope = {
                "camera_ids": cameras,
                "area_ids": [original.scope.area_id] if original.scope.area_id else [],
                "association_scope": association.get("scope") if isinstance(association, dict) else None,
                **({"place_fingerprint": plan["place_fingerprint"]} if plan.get("place_fingerprint") else {}),
            }
            if original.consequence.capability == "core.record":
                output = next((item for item in graph.get("meta", {}).get("outputs", [])
                               if item["key"] == "automatic." + original.id), None)
                if output is None or "activity_observation" not in output["contract"].get("payload_keys", []):
                    raise ValueError("Recording requires the observation evidence contract")
                effect = {
                    "operator": "core.record_occurrence",
                    "config": {
                        **RecordActivityParameters.model_validate(original.consequence.parameters).model_dump(),
                        "objective_id": original.id,
                        "title": original.name,
                        "kind": original.capability,
                        "enrich": bool(plan.get("enrichment")),
                        "scope": scope,
                    },
                }
            else:
                effect = await self.services.call(
                    consequence["planner"], consequence=original.consequence, configuration=config
                )
                if tracks_visits and effect["operator"] == "core.notify":
                    if len(cameras) > 1 and not scope["association_scope"]:
                        raise ValueError("A shared visit notification requires an association scope")
                    # The reviewed observation determines the full scope, never an individual packet.
                    effect = {**effect, "config": {
                        **effect["config"], "dedupe_by_occurrence": True,
                        "visit_scope": scope,
                    }}
            effect_operator = self.operators.get(effect["operator"])
            if effect_operator is None:
                raise ValueError("Consequence operator unavailable")
            effect["config"] = effect_operator.config_model.model_validate(
                effect["config"]
            ).model_dump(mode="json")
            if effect["operator"] in automatic.VISIT_CONSUMERS:
                # Activation belongs to the lease, not the saved plan or an extension request.
                effect["config"].pop("suppress_initial_inventory", None)
                if not tracks_visits:
                    effect["config"].pop("visit_scope", None)
            graph.setdefault("meta", {})["automatic"] = {
                **({"managed": True} if managed else {}),
                **({"visit_continuity": True, "area_id": original.scope.area_id} if tracks_visits else {}),
                **({"composition_id": original.scope.composition_id} if managed or tracks_visits else {}),
                "intent_id": original.id,
                "revision": original.revision,
                "sources": sources,
                "consequence": effect,
                "enrichment": plan.get("enrichment"),
                "capability": original.capability,
                "status": statuses[original.id],
                "preparation": plan.get("preparation"),
            }
            pipeline = Pipeline(
                name="automatic_" + original.id,
                display_name=original.name,
                enabled=False,
                editor_mode="interactive",
                graph=graph,
            )
            plans.append(pipeline)
        previous_ids = {
            item.id
            for item in AutomaticState.model_validate(
                config.settings.core.get("automatic", {})
            ).intents
        }
        manual = [
            p
            for p in config.pipelines
            if p.graph.get("meta", {}).get("automatic", {}).get("intent_id") not in previous_ids
        ]
        for pipeline in plans:
            info = pipeline.graph["meta"]["automatic"]
            validating = pipeline
            if info.get("enrichment") or activation_contexts is not None:
                output = pipeline.graph["meta"]["outputs"][0]
                source = next(node["id"] for node in pipeline.graph["nodes"] if node["uid"] == output["node_uid"])
                validating = pipeline.model_copy(update={"graph": append_consequence(pipeline.graph,
                    info["consequence"], source=source, enrichment=info.get("enrichment"))})
            compiled = self.compiler.compile_many([validating], catalog=[*manual, *plans]).pipelines[
                0
            ]
            info = pipeline.graph["meta"]["automatic"]
            intent = next(item for item in intents if item.id == info["intent_id"])
            operators = [self.operators.get(node.operator_id) for node in compiled.nodes]
            operators.append(self.operators.get(info["consequence"]["operator"]))
            info["extension_ids"] = sorted({
                self.capabilities[intent.capability]["extension_id"],
                self.capabilities[intent.consequence.capability]["extension_id"],
                *(operator.owner for operator in operators if operator.owner),
            })
            features = {
                feature for operator in operators for feature in operator.definition.capabilities
            }
            sensitive = features.intersection({"recognition", "audio", "external", "actuation"})
            if not sensitive <= set(intent.consents):
                raise ValueError(
                    "Specific consent required: "
                    + ", ".join(sorted(sensitive - set(intent.consents)))
                )
            cameras = [source["camera_id"] for source in info["sources"]]
            if any(
                not state.permits(feature, cameras)
                for feature in sensitive | (features & {"tracking"})
            ):
                raise ValueError("Activity conflicts with the privacy policy")
            if activation_contexts is not None and self.check_compiled_activation is not None:
                # Review is transient. Never persist a readiness result in the graph.
                status = {**statuses[intent.id], "issues": []}
                try:
                    await self.check_compiled_activation(
                        compiled, pipeline.processing_server_id, config, activation_contexts
                    )
                except PipelineActivationError as error:
                    status.update(state="unavailable", reason="activation_failed", issues=error.issues)
                statuses[intent.id] = status
        return plans, statuses

    async def _restrict_before_save(self, config, previous, state):
        # The in-memory privacy barrier precedes preparation, persistence and ordinary plan swaps.
        restrictive = bool(set(state.blocked_camera_ids) - set(previous.blocked_camera_ids)) or any(
            set(features) - set(previous.denied_features.get(scope, []))
            for scope, features in state.denied_features.items()
        )
        if restrictive:
            self.config = config
            policies = [previous, state, self._privacy_barrier or previous]
            self._privacy_barrier = state.model_copy(
                update={
                    "blocked_camera_ids": sorted(
                        {camera for policy in policies for camera in policy.blocked_camera_ids}
                    ),
                    "denied_features": {
                        scope: sorted(
                            {
                                feature
                                for policy in policies
                                for feature in policy.denied_features.get(scope, [])
                            }
                        )
                        for scope in {
                            scope for policy in policies for scope in policy.denied_features
                        }
                    },
                }
            )
            self.demands.expire()
            if self.revoke is not None:
                await self.revoke()

    def camera_privacy(self, owner):
        return {
            "revision": self.state.revision,
            "blocked_camera_ids": self.state.blocked_camera_ids,
            "pending_privacy_restriction": self._privacy_barrier is not None,
            "suspended_activities": self.suspended_activities(owner),
        }

    async def set_camera_privacy(self, *, camera_id, blocked, expected_revision):
        config = await self.store.get_config()
        previous = AutomaticState.model_validate(config.settings.core.get("automatic", {}))
        if previous.revision != expected_revision:
            raise PipelineAlreadyExistsError("camera_privacy_revision_changed")
        if camera_id not in camera_names_by_id(config.settings.extensions):
            raise ValueError("unknown_camera")
        if blocked == (camera_id in previous.blocked_camera_ids) and self._privacy_barrier is None:
            return
        cameras = [item for item in previous.blocked_camera_ids if item != camera_id]
        if blocked:
            cameras.append(camera_id)
        state = AutomaticState.model_validate({**previous.model_dump(), "blocked_camera_ids": cameras})
        await self._restrict_before_save(config, previous, state)
        self.state = await self.store.save_camera_privacy(cameras, expected_config=config)
        # A successful edit to another camera must not undo a pending restriction
        # after a failed write. Only the camera explicitly reviewed can be unblocked.
        if self._privacy_barrier is not None:
            pending = set(self._privacy_barrier.blocked_camera_ids) - set(cameras) - {camera_id}
            self._privacy_barrier = self.state.model_copy(update={
                "blocked_camera_ids": sorted(pending.union(cameras)),
            }) if pending else None

    async def apply(self, state, *, expected_revision, owner, reviewed_preparations=None):
        if not self.available:
            raise ValueError("automatic_suspended")
        config = await self.store.load()
        previous = AutomaticState.model_validate(config.settings.core.get("automatic", {}))
        if previous.revision != expected_revision:
            raise PipelineAlreadyExistsError("Automatic revision changed; refresh before saving")
        if LIVE_OBSERVATION not in state.defaults and LIVE_OBSERVATION in previous.defaults:
            state = state.model_copy(update={"defaults": {
                **state.defaults, LIVE_OBSERVATION: previous.defaults[LIVE_OBSERVATION],
            }})
        previous_by_id = {intent.id: intent for intent in previous.intents}
        intents = []
        for intent in state.intents:
            old = previous_by_id.get(intent.id)
            if old is None and intent.id.startswith("managed_"):
                raise ValueError("Managed activity identifiers are reserved")
            intent = intent.model_copy(update={"owner_id": old.owner_id if old else owner})
            revision = (
                1
                if old is None
                else old.revision
                + (intent.model_dump(exclude={"revision"}) != old.model_dump(exclude={"revision"}))
            )
            intents.append(intent.model_copy(update={"revision": revision}))
        state = state.model_copy(update={"revision": previous.revision + 1, "intents": intents})
        await self._restrict_before_save(config, previous, state)
        rules = await self.discover_managed(config, state)
        # Never trust an owner or an accepted calibration supplied in the JSON body.
        owner_id = previous.managed_owner_id
        if state.enabled and not previous.enabled:
            owner_id = owner
        reviewed_preparations = reviewed_preparations or {}
        approved = {**previous.managed_preparations, **self._managed_preparation_upgrades(previous, rules)}
        for identifier, item in rules.items():
            preparation = item.get("preparation")
            reviewed = reviewed_preparations.get(identifier)
            if reviewed is not None and reviewed != preparation:
                raise PipelineAlreadyExistsError("Managed source preparation changed; review again")
            if preparation and reviewed == preparation and state.enabled:
                owner_id = owner
            if preparation and (reviewed == preparation or (state.enabled and not previous.enabled and identifier not in approved)):
                if identifier in approved or len(approved) < MAX_MANAGED_PREPARATIONS:
                    approved[identifier] = preparation
        previous_owner = self._managed_owner(previous)
        if self.preserve_notice_origins and previous_owner and owner_id != previous_owner:
            await self.preserve_notice_origins(rules, previous_owner)
        state = state.model_copy(update={"managed_owner_id": owner_id, "managed_preparations": approved})
        # Pausing needs no runtime checks. Live demands are checked afresh by the orchestrator.
        plans, statuses = await self.preview(state, config, rules=rules, check_activation=False)
        plans = [pipeline for pipeline in plans if not pipeline.graph["meta"]["automatic"].get("managed")]
        previous_plans = {p.graph["meta"]["automatic"]["intent_id"]: p for p in config.pipelines
                          if p.graph.get("meta", {}).get("automatic")}
        retained_plans = []
        for pipeline in plans:
            info = pipeline.graph["meta"]["automatic"]
            identifier, preparation = info["intent_id"], info.get("preparation")
            reviewed = reviewed_preparations.get(identifier)
            if reviewed is not None and reviewed != preparation:
                raise PipelineAlreadyExistsError("Source preparation changed; review the activity again")
            old = previous_plans.get(identifier)
            old_preparation = old.graph["meta"]["automatic"].get("preparation") if old else None
            if preparation and identifier in previous_by_id and old_preparation != preparation and reviewed != preparation:
                # Pause/privacy buttons must not silently approve another activity's changed sources.
                statuses[identifier].update(state="unavailable", reason="source_preparation_changed")
                if old is None:
                    continue
                pipeline = old.model_copy(deep=True)
                pipeline.graph["meta"]["automatic"].update(revision=info["revision"], status=statuses[identifier])
            retained_plans.append(pipeline)
        for intent in state.intents:
            if statuses[intent.id].get("reason") == "extension_unavailable" and intent.id in previous_plans:
                # Keep dependency evidence and the old contract, but never execute this stale plan.
                old = previous_plans[intent.id].model_copy(deep=True)
                old.display_name = intent.name
                old.graph["meta"]["automatic"].update(revision=intent.revision, status=statuses[intent.id])
                retained_plans.append(old)
        plans = retained_plans
        await self.store.commit_automatic(state, expected_config=config, derived_pipelines=plans)
        self._new_visit_intents.intersection_update(intent.id for intent in state.intents)
        self._new_visit_intents.update(
            info["intent_id"] for pipeline in plans
            if (info := pipeline.graph["meta"]["automatic"]).get("visit_continuity")
            and info["intent_id"] not in previous_by_id
        )
        self.config = await self.store.load()
        self.state, self.statuses = state, statuses
        self._privacy_barrier = None
        return state

    def _scheduled(self, intent):
        condition = {
            **self.state.defaults.get(intent.capability, {}),
            **intent.condition,
            **intent.customizations,
        }
        raw = condition.get("schedule")
        if raw is None:
            return True
        schedule = ScheduleGateConfig.model_validate(raw)
        if not schedule.enabled:
            return True
        timezone = schedule.timezone or self.config.settings.core.get("timezone")
        if not timezone:
            raise ValueError("Installation timezone is required for a schedule")
        now = datetime.now(ZoneInfo(timezone))
        return evaluate_schedule_gate(
            now=now,
            weekdays=set(_normalize_weekdays(schedule.weekdays)),
            start_time=schedule.start_time,
            end_time=schedule.end_time,
        ).is_open

    async def synchronize(self, config):
        if not self.available:
            for identifier in self.leases.values():
                self.demands.release(identifier, "automatic_suspended")
            self.leases.clear()
            return
        # The orchestrator already prepared this revision before binding its managed pipelines.
        remaining_slots = MAX_MANAGED_PREPARATIONS - len(self.state.managed_preparations)
        additions = {}
        if self.state.enabled and self.state.managed_owner_id and remaining_slots > 0:
            new_sources = {info["intent_id"]: info["preparation"] for pipeline in self.managed_pipelines
                           if (info := pipeline.graph["meta"]["automatic"]).get("preparation")
                           and info["intent_id"] not in self.state.managed_preparations}
            additions = dict(list(new_sources.items())[:remaining_slots])
        upgrades = self._managed_preparation_upgrades(self.state, self.managed_rules)
        if additions or upgrades:
            await self.store.remember_managed_sources(config, additions, upgrades=upgrades)
            self._prepared = False
        active = set()
        by_intent = {
            p.graph["meta"]["automatic"]["intent_id"]: p
            for p in [*config.pipelines, *self.managed_pipelines]
            if p.graph.get("meta", {}).get("automatic")
        }
        for intent in self.active_intents:
            pipeline = by_intent.get(intent.id)
            info = pipeline.graph["meta"]["automatic"] if pipeline else {}
            status = dict(
                info.get("status")
                or self.managed_statuses.get(intent.id)
                or self.statuses.get(intent.id)
                or {"state": "unavailable", "reason": "preparation_required", "sources": []}
            )
            if not self.state.enabled or not intent.requested:
                status.update(
                    state="paused",
                    reason="automatic_paused" if not self.state.enabled else "activity_paused",
                )
            elif intent.id in self.managed_rules and not intent.owner_id:
                status.update(state="blocked", reason="owner_review_required")
            elif any(
                not self.capabilities.get(identifier, {}).get("available", False)
                for identifier in (intent.capability, intent.consequence.capability)
            ):
                status.update(state="unavailable", reason="extension_unavailable")
            elif intent.id in self.stale_preparations:
                if intent.id in self.managed_rules and remaining_slots == 0 and intent.id not in self.state.managed_preparations:
                    status.update(state="waiting", reason="resource_capacity")
                else:
                    status.update(state="unavailable", reason="source_preparation_changed")
            elif pipeline is not None and not self.pipeline_allowed(pipeline):
                status.update(state="blocked", reason="privacy_or_extension")
            elif pipeline is not None:
                try:
                    scheduled = self._scheduled(intent)
                except (ValueError, KeyError):
                    status.update(state="unavailable", reason="schedule_invalid")
                    scheduled = None
                if scheduled is False:
                    status.update(state="outside_schedule", reason="schedule_closed")
                elif scheduled is True:
                    output_key = pipeline.graph["meta"]["outputs"][0]["key"]
                    current = self.demands.outputs.get(output_key)
                    if current is None:
                        status.update(state="unavailable", reason="result_unavailable")
                    else:
                        identifier = self.leases.get(intent.id)
                        signature = (self.state.revision, current[2])
                        try:
                            if self.failed_demands.get(intent.id) == signature:
                                raise PermissionError(
                                    "Review the unavailable demand before retrying"
                                )
                            if identifier not in self.demands.demands:
                                if len(self.demands.demands) >= self.demands.maximum_demands:
                                    status.update(state="waiting", reason="resource_capacity")
                                    self.statuses[intent.id] = status
                                    continue
                                _, output, revision = current
                                demand = self.demands.open(
                                    intent.owner_id,
                                    DemandRequest(
                                        consumer_id="automatic:" + intent.id,
                                        purpose="automatic",
                                        result_key=output_key,
                                        contract=output.contract,
                                        production_revision=revision,
                                        lease_seconds=30,
                                        payload_keys=output.contract.payload_keys,
                                        artifacts=[*output.contract.artifacts, *output.contract.optional_artifacts],
                                    ),
                                )
                                identifier = demand.id
                                self.leases[intent.id] = identifier
                            else:
                                self.demands.renew(identifier)
                            demand = self.demands.demands[identifier]
                            effect = info["consequence"]
                            if info.get("visit_continuity"):
                                # Retain the lease's activation decision across renewals and edits.
                                restored = (
                                    intent.id not in self._new_visit_intents if demand.consequence is None
                                    else demand.consequence["config"].get("suppress_initial_inventory", False)
                                )
                                self._new_visit_intents.discard(intent.id)
                                if restored:
                                    effect = automatic.restored_visit_consumer(effect)
                            if demand.consequence != effect or demand.enrichment != info.get("enrichment"):
                                demand.consequence = effect
                                demand.enrichment = info.get("enrichment")
                                self.demands.revision += 1
                                self.demands.changed()
                            active.add(intent.id)
                            observed = (
                                demand.latest is not None
                                and demand.latest.lifecycle != Lifecycle.CLOSE
                            ) or bool(intent.id in self.managed_rules and demand.received)
                            status.update(
                                state="active" if observed else "waiting",
                                reason=None if observed else "observation_pending",
                            )
                            if demand.last_received_at is not None:
                                self.last_results[intent.id] = {
                                    "at": demand.last_received_at,
                                    "received": demand.received,
                                }
                        except (ValueError, PermissionError):
                            self.failed_demands[intent.id] = signature
                            status.update(state="blocked", reason="demand_unavailable")
            status.update(requested=intent.requested, last_result=self.last_results.get(intent.id))
            self.statuses[intent.id] = status
        for intent_id, identifier in list(self.leases.items()):
            if intent_id not in active:
                self.demands.release(identifier, "automatic_paused")
                del self.leases[intent_id]
        retained = {intent.id for intent in self.active_intents}
        self.statuses = {key: value for key, value in self.statuses.items() if key in retained}
        self.last_results = {
            key: value for key, value in self.last_results.items() if key in retained
        }
        self.failed_demands = {
            key: value for key, value in self.failed_demands.items() if key in retained
        }

    async def add_diagnostics(self, snapshot):
        if self._privacy_barrier is not None:
            return
        groups = {}
        for intent in self.active_intents:
            activity = snapshot["activities"].get(intent.id, {})
            capability = self.capabilities.get(intent.capability, {})
            provider = capability.get("diagnostics_provider")
            if provider and capability.get("available") and activity.get("state") in {"active", "waiting"}:
                effective = intent.model_copy(update={"condition": {
                    **self.state.defaults.get(intent.capability, {}), **intent.condition, **intent.customizations,
                }})
                groups.setdefault(provider, []).append(effective)
        for provider, intents in groups.items():
            entries = await self._provider(provider, automatic_providers.diagnostics, intents=intents, configuration=self.config)
            allowed = {intent.id for intent in intents}
            reported = set()
            for entry in entries:
                if entry["id"] in allowed and isinstance(entry.get("diagnostics"), dict):
                    snapshot["activities"][entry["id"]]["diagnostics"] = entry["diagnostics"]
                    for rule in snapshot.get("managed", ()):
                        if rule["id"] == entry["id"]:
                            rule["diagnostics"] = entry["diagnostics"]
                            if entry.get("state") in {"active", "unavailable"}:
                                rule.update(state=entry["state"], reason=entry.get("reason"))
                                snapshot["activities"][entry["id"]].update(state=rule["state"], reason=rule["reason"])
                    reported.add(entry["id"])
            for identifier in allowed - reported:
                snapshot["activities"][identifier]["diagnostics_unavailable"] = True

    def live_observations(self, composition_id=None):
        if not self.available or not self.state.enabled or self._privacy_barrier is not None:
            return {}
        observations = {}
        for key, rule in self.managed_rules.items():
            if not rule.get("summary", {}).get("live_observation") or key in self.stale_preparations:
                continue
            if composition_id is not None and rule["summary"].get("composition_id") != composition_id:
                continue
            identifier = self.leases.get(key)
            if not identifier or not self.demands.allowed(identifier):
                continue
            demand = self.demands.demands[identifier]
            latest = demand.latest
            if latest is not None and latest.age_ms() < 1000:
                value = latest.payload.get("live_observation")
                if isinstance(value, dict):
                    observations[key] = {**value, "last_detection_at": demand.last_detection_at,
                                         "composition_id": rule["summary"].get("composition_id")}
        return observations

    def snapshot(self, activation_errors=None, runtime_error=None, *, activation_issues=None):
        activities = {key: dict(value) for key, value in self.statuses.items()}
        for intent_id, identifier in self.leases.items():
            pipeline_name = "demand_" + identifier
            reason = (activation_errors or {}).get(pipeline_name) or runtime_error
            if reason and intent_id in activities:
                activities[intent_id].update(state="unavailable", reason="activation_failed")
                if issues := (activation_issues or {}).get(pipeline_name):
                    activities[intent_id]["issues"] = issues
        live = self.live_observations()
        for key, rule in self.managed_rules.items():
            status = activities.get(key)
            if rule.get("summary", {}).get("live_observation") and status and status.get("state") in {"active", "waiting"}:
                if key in live:
                    status.update(state="active", reason=None, live=live[key])
                elif status.get("reason") != "resource_capacity":
                    status.update(state="waiting", reason="observation_pending")
        return {
            "available": self.available,
            "configuration": {**self.state.model_dump(mode="json"), "enabled": self.available and self.state.enabled},
            "managed": [{
                **self.managed_summary(item),
                **(activities.get(key) if key in activities else {
                    "state": "unavailable" if self.state.enabled else "paused",
                    "reason": item.get("reason") or "preparation_required",
                }),
            } for key, item in self.managed_rules.items()],
            "activities": activities,
            "activation_errors": {
                name: "Pipeline cannot be enabled" for name in (activation_errors or {})
            },
            "pending_privacy_restriction": self._privacy_barrier is not None,
            "captured_at": time.time(),
            **self.provider_status(),
        }
