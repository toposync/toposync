"""An origin-side passage history shared by the automatic and manual consumers."""

import asyncio
from dataclasses import replace
from datetime import datetime
from functools import lru_cache
import logging
import sqlite3
import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import FastAPI, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from toposync.extensions import register_extension_shutdown_callback
from toposync.runtime.auth import AuthContext, AuthRuntime
from toposync.runtime.pipelines.execution import TransformOperatorRuntime
from toposync.runtime.services import composition_evidence_current

from .passage_notification_privacy import (
    erase_passage_notices,
    passage_derivative_tag,
    register_passage_notice_privacy,
)
from .passage_profile import MAX_RETENTION_DAYS, WINDOW_DAYS, PassageProfileStore, _clock, initial_decision


class UnusualPassageConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    learning_enabled: bool = True
    behavioral_alerts_enabled: bool = False
    categories: list[str] = Field(default_factory=list, max_length=64)
    retention_days: int = Field(default=WINDOW_DAYS, ge=1, le=MAX_RETENTION_DAYS)


@lru_cache(maxsize=16)
def _profile(data_dir):
    return PassageProfileStore(data_dir)


def _comparison_clock(event, decision):
    if not (decision["unusual_time"] or decision["unusual_location_at_time"]):
        return None
    instant, zone, width = (
        event.get("occurred_at"),
        decision.get("timezone"),
        decision.get("period_hours"),
    )
    if (
        not _clock(instant)
        or not zone
        or type(width) is not int
        or not 1 <= width <= 24
        or 24 % width
    ):
        return None
    try:
        local = datetime.fromtimestamp(instant, ZoneInfo(zone))
    except (TypeError, ValueError, OverflowError, ZoneInfoNotFoundError):
        return None
    start = local.hour // width * width
    return local, start, start + width


def _add_context(event, decision):
    restricted = event.get("policy") == "restricted"
    label = event.get("opening_name") or event.get("barrier_name") or event.get("barrier_id")
    translations = dict(event.get("notice_translations") or {})
    support = decision["support"]
    clock = _comparison_clock(event, decision)
    for locale in ("pt-BR", "en"):
        current = dict(translations.get(locale) or {})
        portuguese = locale == "pt-BR"
        title = (
            (current.get("title") or event.get("notice_title") or str(label))
            if restricted
            else (f"Passagem incomum em {label}" if portuguese else f"Unusual passage at {label}")
        )
        terms = (
            {
                "unusual_location": "trecho pouco utilizado",
                "unusual_time": "horário incomum",
                "unusual_location_at_time": "trecho incomum neste horário",
            }
            if portuguese
            else {
                "unusual_location": "rarely used section",
                "unusual_time": "unusual time",
                "unusual_location_at_time": "unusual section at this time",
            }
        )
        reasons = ", ".join(terms[r] for r in decision["reasons"])
        explanations = []
        if decision["unusual_location"]:
            explanations.append(
                (
                    f"Em períodos com cobertura de toda a barreira, {support['location_passages']} "
                    f"de {support['located_passages']} passagens localizadas usaram esse trecho"
                    if portuguese
                    else f"During full barrier coverage, {support['location_passages']} "
                    f"of {support['located_passages']} located passages used this section"
                )
            )
        if decision["unusual_time"] or decision["unusual_location_at_time"]:
            count = (
                support["location_period_passages"]
                if decision["unusual_location_at_time"]
                else support["period_passages"]
            )
            prefix = ""
            if clock:
                local, start, end = clock
                if portuguese:
                    until = "meia-noite" if end == 24 else f"{end:02d}h"
                    prefix = f"Passagem às {local:%Hh%M} (horário local). Entre {start:02d}h e {until}, houve "
                else:
                    until = "midnight" if end == 24 else f"{end:02d}:00"
                    prefix = f"Passage at {local:%H:%M} local time. Between {start:02d}:00 and {until}, the record shows "
            hours = support["period_hours"]
            section = decision["unusual_location_at_time"]
            explanations.append(
                prefix
                + (
                    f"{count} {'passagem' if count == 1 else 'passagens'}"
                    f"{' nesse trecho' if section else ''} em {hours:g} "
                    f"{'hora' if hours == 1 else 'horas'} de observação"
                    if portuguese
                    else f"{count} {'passage' if count == 1 else 'passages'}"
                    f"{' in this section' if section else ''} in {hours:g} observed "
                    f"{'hour' if hours == 1 else 'hours'}"
                )
            )
            if "nearby_days" in support:
                days = support["nearby_days"]
                explanations.append(
                    f"cobertura próxima a este horário em {days} dias"
                    if portuguese
                    else f"coverage near this time on {days} days"
                )
        totals = (
            f"Referência ponderada de {support['days']} dias."
            if portuguese
            else f"Weighted baseline across {support['days']} days."
        )
        summary = f"{reasons.capitalize()}. {'. '.join(s[:1].upper() + s[1:] for s in explanations)}. {totals}"
        base = current.get("description") if restricted else None
        translations[locale] = {
            "title": title,
            "description": f"{base} {summary}" if base else summary,
        }
    return {
        **event,
        "notice_translations": translations,
        "notice_title": translations["pt-BR"]["title"],
        "notice_description": translations["pt-BR"]["description"],
    }


class UnusualPassageRuntime(TransformOperatorRuntime):
    def __init__(self, config, dependencies):
        self.config = UnusualPassageConfig.model_validate(config)
        self.dependencies = dependencies
        self._store = None
        self._closed = False

    async def shutdown(self):
        self._closed = True
        if self._store is not None:
            self._store.release_writer(self)

    async def run(self, context):
        if "exposure" not in context.inputs:
            return await super().run(context)

        async def read_exposure():
            while not context.is_cancelled():
                packet = await context.read(port="exposure")
                if packet is not None:
                    try:
                        await self.process_packet(packet, context)
                    except Exception as error:
                        context.metrics.record_error(error)
                        context.logger.exception("Passage exposure could not be recorded")

        consumer = asyncio.create_task(read_exposure())
        try:
            await super().run(context)
        finally:
            consumer.cancel()
            await asyncio.gather(consumer, return_exceptions=True)

    async def process_packet(self, packet, context):
        exposure = packet.payload.get("passage_exposure")
        event = packet.payload.get("line_crossing")
        if not isinstance(exposure, dict) and not isinstance(event, dict):
            return []
        evidence = packet.payload.get("composition_evidence")
        value = exposure if isinstance(exposure, dict) else event
        fields = (
            ("composition_id", "composition_id"),
            ("barrier_id", "element_id"),
            ("geometry_revision", "revision"),
            ("camera_id", "camera_id"),
            ("source_id", "source_id"),
            ("view_id", "calibrated_view_id"),
        )
        if (
            not isinstance(evidence, dict)
            or evidence.get("validator") != "composition_evidence.validate.cameras_line_crossing"
            or not any(evidence.get(key) is not None for key in ("map_revision", "panorama_revision"))
            or any(not value.get(key) or value[key] != evidence.get(ref) for key, ref in fields)
            or not await composition_evidence_current(self.dependencies.services, packet.payload)
        ):
            return []
        if isinstance(exposure, dict) and not self.config.learning_enabled:
            return []
        restricted = isinstance(event, dict) and event.get("policy") == "restricted"
        if (
            isinstance(event, dict)
            and self.config.categories
            and event.get("category") not in self.config.categories
        ):
            return []
        evaluated_at = time.time()
        try:
            if self._closed:
                return []
            config_store = self.dependencies.config_store
            store = self._store = _profile(config_store.paths.data_dir)
            zone = (await config_store.get_settings()).core.get("timezone")
            if isinstance(exposure, dict):
                if self.config.categories:
                    exposure = {
                        **exposure,
                        "categories": [
                            c for c in exposure.get("categories", []) if c in self.config.categories
                        ],
                    }
                    if not exposure["categories"]:
                        return []
                await asyncio.to_thread(
                    store.record_exposure, exposure, zone, self.config.retention_days, writer=self
                )
                return []
            decision = await asyncio.to_thread(
                store.decide,
                event,
                zone,
                self.config.retention_days,
                learn=self.config.learning_enabled, writer=self,
            )
        except (sqlite3.Error, OSError, ValueError, ZoneInfoNotFoundError) as error:
            if getattr(context, "metrics", None) is not None:
                context.metrics.record_error(error)
            if isinstance(exposure, dict):
                return []
            decision = initial_decision("history_unavailable")
        contextual = bool(decision["reasons"]) and self.config.behavioral_alerts_enabled
        updated = _add_context(event, decision) if contextual else event
        return [
            replace(
                packet,
                metadata={
                    **packet.metadata,
                    "notification_derivative": passage_derivative_tag(event, evaluated_at),
                },
                payload={
                    **packet.payload,
                    "line_crossing": updated,
                    "unusual_passage": {
                        **decision,
                        "should_notify": bool(restricted or contextual),
                    },
                },
            )
        ]


def register_unusual_passage(registry):
    registry.register_operator(
        operator_id="camera.unusual_passage",
        description="Assess a crossing against comparable observed places and civil hours.",
        config_model=UnusualPassageConfig,
        inputs=[{"name": "in", "required": True}, {"name": "exposure", "required": False}],
        outputs=[{"name": "out"}],
        capabilities=["camera", "tracking", "origin_only"],
        execution_mode="in_event_loop",
        max_concurrency=1,
        state_kind="stateful_per_stream",
        ordering="strict",
        share_strategy="never",
        produces_payload_keys=["line_crossing", "unusual_passage"],
        owner="com.toposync.cameras",
        runtime_factory=lambda config, dependencies: UnusualPassageRuntime(config, dependencies),
    )


def current_profile_scope(config, camera, identifier, *, automatic=False):
    from .line_barriers import resolve_barriers
    from .processing.composition_revision import calibration_revision
    from .pipelines.postprocess import _parse_mapping_control_point_sets_from_props

    composition = next((item for item in config.compositions if item.id == identifier), None)
    if composition is None:
        return lambda *_: False
    selected = [] if automatic else [e.id for e in composition.elements]
    barriers = {item.id: item.revision for item in resolve_barriers(composition, selected)[0]}
    elements = [item for item in composition.elements if item.props.get("camera_id") == camera]
    if len(elements) != 1:
        return lambda *_: False
    props = elements[0].props
    views = {v.id: calibration_revision(v) for v in _parse_mapping_control_point_sets_from_props(props)}
    panorama = props.get("panorama_mapping") or {}
    source_id = None
    if automatic:
        from toposync.runtime.automatic import AutomaticScope
        from .automatic import resolve_sources

        scope = AutomaticScope(kind="camera", camera_ids=[camera], composition_id=identifier)
        sources, _, _ = resolve_sources(scope, config, project_camera=True)
        if not sources:
            return lambda *_: False
        source_id = sources[0]["source_id"]

    def current(barrier, revision, mapping, source, view):
        return (
            (not source_id or source == source_id)
            and barriers.get(barrier) == revision
            and (
                (view in views and mapping == views[view])
                or (
                    panorama.get("status") == "ready"
                    and source == panorama.get("source_id")
                    and view == panorama.get("job_id")
                    and mapping == str(panorama.get("revision"))
                )
            )
        )

    return current


def install_passage_profiles(app: FastAPI, services):
    store = _profile(app.state.config_store.paths.data_dir)
    notifications = getattr(app.state, "notifications", None)
    if notifications is not None:
        register_passage_notice_privacy(notifications)

    def authorize(request, camera, *, configure_camera=False):
        auth = getattr(request.app.state, "auth", None)
        context = getattr(request.state, "auth_context", None)
        if not isinstance(auth, AuthRuntime) or not isinstance(context, AuthContext):
            raise HTTPException(401, "Authentication required")
        auth.authorize(
            context=context,
            action="core:extension:use",
            resource_type="core:extension",
            resource_selector="com.toposync.cameras",
        )
        auth.authorize(context=context, action="core:compositions:read")
        auth.authorize(
            context=context,
            action="core:camera:read",
            resource_type="core:camera",
            resource_selector=camera,
        )
        if configure_camera:
            auth.authorize(
                context=context,
                action="core:camera:configure",
                resource_type="core:camera",
                resource_selector=camera,
            )

    async def current_scope(camera, identifier, *, automatic=False):
        return current_profile_scope(
            await app.state.config_store.get_config(), camera, identifier, automatic=automatic
        )

    from .passage_review import install_passage_review_routes

    install_passage_review_routes(app, store, authorize)

    @app.get("/api/cameras/passage-profile")
    async def read(
        request: Request,
        response: Response,
        camera_id: str = Query(min_length=1, max_length=256, pattern=r"^[^*]+$"),
        composition_id: str = Query(min_length=1, max_length=256, pattern=r"^[^*]+$"),
    ):
        authorize(request, camera_id)
        result = await asyncio.to_thread(
            store.describe,
            camera_id,
            composition_id,
            current=await current_scope(camera_id, composition_id),
        )
        try:
            authorize(request, camera_id, configure_camera=True)
            result["can_erase"] = True
        except HTTPException as error:
            if error.status_code != 403:
                raise
            result["can_erase"] = False
        response.headers["Cache-Control"] = "private, no-store"
        return result

    @app.delete("/api/cameras/passage-profile")
    async def erase(
        request: Request,
        camera_id: str = Query(min_length=1, max_length=256, pattern=r"^[^*]+$"),
        composition_id: str = Query(min_length=1, max_length=256, pattern=r"^[^*]+$"),
    ):
        authorize(request, camera_id, configure_camera=True)
        cutoff = await asyncio.to_thread(store.erase, camera_id, composition_id)
        await erase_passage_notices(app.state.notifications, camera_id, composition_id, cutoff)
        return {"deleted": True}

    async def status(*, camera_id, composition_id):
        return await asyncio.to_thread(
            store.status,
            camera_id,
            composition_id,
            current=await current_scope(camera_id, composition_id, automatic=True),
            zone_name=(await app.state.config_store.get_settings()).core.get("timezone"),
        )

    services.register("cameras.passage_history.status", status)

    async def retention():
        while True:
            try:
                await asyncio.to_thread(store.expire)
            except (OSError, sqlite3.Error):
                logging.getLogger(__name__).exception("Passage profile retention failed")
            await asyncio.sleep(60)

    cleaner = asyncio.create_task(retention())

    async def shutdown():
        cleaner.cancel()
        await asyncio.gather(cleaner, return_exceptions=True)

    register_extension_shutdown_callback(app, shutdown)
