"""Authorized activity history over durable occurrences, independent of notification delivery."""
from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from typing import Literal
from urllib.parse import quote

from fastapi import APIRouter, FastAPI, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from ..config_store import composition_revision
from .access import NotificationAccess
from .occurrences import OccurrenceConflict


class ActivityRevision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=1, strict=True)


def install_activity_routes(app: FastAPI) -> None:
    router = APIRouter(prefix="/api/activity", tags=["activity"])

    async def expire_for_read(request):
        history = request.app.state.notifications
        try:
            await history.expire_occurrences(for_read=True)
        except Exception:
            if not history.retention_error:
                raise
            logging.getLogger(__name__).exception("Activity maintenance pending")
        if history.retention_error == "occurrence_storage_unavailable":
            raise HTTPException(503, history.retention_error)

    async def visible(request, identifier, *, write=False):
        access = NotificationAccess(request)
        access.principal("core:occurrences:write" if write else "core:notifications:read")
        store = request.app.state.notifications.occurrences
        await expire_for_read(request)
        try:
            document = await asyncio.to_thread(store.get, identifier, read_filter=access)
        except sqlite3.Error as error:
            raise HTTPException(503, "occurrence_storage_unavailable") from error
        if document is None:
            raise HTTPException(404, "Occurrence unavailable")
        if document["status"] in {"deleted", "expired"}:
            raise HTTPException(410, document["status"])
        return store, document

    async def project(request, document):
        services = request.app.state.services
        private = {"participants": {}, "private_evidence": {"state": "unavailable", "artifacts": []}}
        if "occurrences.private_projection" in services.list_ids():
            private = await services.call("occurrences.private_projection", request=request, document=document)
        # A permission or privacy change during private projection invalidates the response.
        _, current = await visible(request, document["id"])
        if current["revision"] != document["revision"]:
            raise HTTPException(409, "Occurrence changed; refresh the selection")
        inspection = request.app.state.pipeline_inspection
        artifacts = private["private_evidence"]["artifacts"]
        media = request.app.state.notifications.activity_media
        captures = await asyncio.to_thread(media.has_images, document["id"], privacy_revision=document["privacy_revision"]) if media else False
        return {**document, "participants": {key: {**value,
            "identification": private["participants"].get(key, {"status": "unavailable"})}
            for key, value in document["participants"].items()}, "artifacts": artifacts,
            "retention": {
                "event_text": {"state": "retained", "expires_at": document["expires_at"]},
                "images": {"state": "retained" if captures or any(item["has_image"] for item in artifacts) else
                    "not_retained" if private["private_evidence"]["state"] in ("retained", "not_retained") else private["private_evidence"]["state"],
                    "storage": "event_sequences_and_private_gallery", "continuous_recording": False},
                "private_identity": {key: value for key, value in private["private_evidence"].items() if key != "artifacts"},
                "diagnostics": {"state": "ephemeral", "sample_maximum_age_seconds": inspection.maximum_age,
                    "session_lease_seconds": inspection.lease_seconds, "exported": False},
                "video": {"state": "not_recorded", "exported": False}}}

    @router.get("")
    async def activity(request: Request, response: Response, limit: int = Query(50, ge=1, le=250),
                 before: str | None = Query(None, max_length=64),
                 objective_id: str | None = Query(None, min_length=1, max_length=256),
                 order: Literal["newest", "oldest"] = "newest",
                 in_app_only: bool = False,
                 camera_id: str | None = Query(None, min_length=1, max_length=256),
                 area_id: str | None = Query(None, min_length=1, max_length=256),
                 participant_id: str | None = Query(None, min_length=1, max_length=256),
                 created_after: float | None = Query(None, ge=0, allow_inf_nan=False),
                 created_before: float | None = Query(None, ge=0, allow_inf_nan=False),
                 observed_after: float | None = Query(None, ge=0, allow_inf_nan=False),
                 observed_before: float | None = Query(None, ge=0, allow_inf_nan=False),
                 clock_domain: str | None = Query(None, min_length=1, max_length=256)):
        access = NotificationAccess(request)
        access.principal()
        response.headers["Cache-Control"] = "private, no-store"
        try:
            await expire_for_read(request)
            items, cursor = await asyncio.to_thread(request.app.state.notifications.occurrences.list, read_filter=access,
                objective_id=objective_id, order=order, in_app_only=in_app_only,
                limit=limit, before=before, camera_id=camera_id, area_id=area_id, participant_id=participant_id,
                created_after=created_after, created_before=created_before,
                observed_after=observed_after, observed_before=observed_before, clock_domain=clock_domain)
        except sqlite3.Error as error:
            raise HTTPException(503, "occurrence_storage_unavailable") from error
        except OccurrenceConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return {"occurrences": items, "next_cursor": cursor,
            "maintenance_error": request.app.state.notifications.retention_error, "coverage": {
            "basis": "recorded_occurrences", "time_filter": ("recorded_and_observed_at"
                if clock_domain and (created_after is not None or created_before is not None)
                else "observed_at" if clock_domain else "recorded_at"),
            "clock_domain": clock_domain, "matches": "individual_observations", "continuous_video": False,
            "expired_evidence_included": False, "complete_day": False}}

    @router.get("/{identifier}")
    async def detail(request: Request, response: Response, identifier: str):
        store, document = await visible(request, identifier)
        document = await project(request, document)
        response.headers["Cache-Control"] = "private, no-store"
        manage = False
        try:
            NotificationAccess(request).principal("core:occurrences:write")
            manage = True
        except HTTPException as exc:
            if exc.status_code not in (401, 403):
                raise
        return {"occurrence": document, "permissions": {"manage": manage},
            "maintenance_error": request.app.state.notifications.retention_error,
            "revisions": await asyncio.to_thread(store.revisions, identifier), "deliveries": await asyncio.to_thread(store.deliveries, identifier)}

    @router.get("/{identifier}/images")
    async def images(request: Request, response: Response, identifier: str,
                     after: int = Query(0, ge=0), limit: int = Query(60, ge=1, le=120)):
        _, document = await visible(request, identifier)
        media = request.app.state.notifications.activity_media
        page = await asyncio.to_thread(media.page, identifier, after=after, limit=limit,
            privacy_revision=document["privacy_revision"]) if media else {"images": [], "next_cursor": None}
        if media:
            page["capture"] = {"state": await asyncio.to_thread(media.capture_state, document, page)}
        _, current = await visible(request, identifier)
        if current["privacy_revision"] != document["privacy_revision"]:
            raise HTTPException(409, "Occurrence changed; refresh the selection")
        response.headers["Cache-Control"] = "private, no-store"
        for item in page["images"]:
            item["image_href"] = f"images/{item['id']}" if item["available"] else None
        return page

    @router.get("/{identifier}/images/{image_id}")
    async def image(request: Request, identifier: str, image_id: str):
        _, document = await visible(request, identifier)
        runtime = request.app.state.notifications
        media = runtime.activity_media
        if image_id == "best":
            selected = await runtime.best_capture(identifier=identifier, read_filter=NotificationAccess(request))
            if not selected:
                raise HTTPException(404, "Image unavailable")
            image_id = selected["id"]
        blob = await asyncio.to_thread(media.read, identifier, image_id,
            privacy_revision=document["privacy_revision"]) if media else None
        _, current = await visible(request, identifier)
        if blob is None or current["privacy_revision"] != document["privacy_revision"]:
            raise HTTPException(404, "Image unavailable")
        return Response(blob, media_type="image/webp", headers={"Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff"})

    @router.get("/{identifier}/evidence")
    async def evidence(request: Request, response: Response, identifier: str, evidence_id: str = Query(min_length=1, max_length=256)):
        _, document = await visible(request, identifier)
        value = document["evidence"].get(evidence_id)
        if value is None:
            raise HTTPException(404, "Evidence unavailable")
        response.headers["Cache-Control"] = "private, no-store"
        return {"id": evidence_id, "kind": "observation_metadata", "evidence": value}

    @router.get("/{identifier}/evidence/{evidence_id}/map")
    async def evidence_map(request: Request, response: Response, identifier: str, evidence_id: str):
        """Locate immutable evidence only on the exact composition that projected it."""
        _, document = await visible(request, identifier)
        sample = document["evidence"].get(evidence_id)
        if not sample or sample.get("position") is None:
            raise HTTPException(404, "Mapped observation unavailable")
        access = NotificationAccess(request)
        access.principal("core:compositions:read")
        store = request.app.state.config_store
        config = await store.get_config()
        composition = next((item for item in config.compositions if item.id == sample["coordinate_reference"]), None)
        if composition is None:
            raise HTTPException(404, "Composition unavailable")
        try:
            revision = await asyncio.to_thread(composition_revision, composition)
        except (TypeError, ValueError):
            raise HTTPException(409, "Composition revision unavailable") from None
        if revision != sample.get("mapping_revision"):
            raise HTTPException(409, "Composition changed since the observation")
        _, current = await visible(request, identifier)
        if current["evidence"].get(evidence_id) != sample or await store.get_config() is not config:
            raise HTTPException(409, "Observation or composition changed")
        access.principal("core:compositions:read")
        response.headers["Cache-Control"] = "private, no-store"
        return {"composition_id": composition.id, "map_revision": revision,
                "elements": [element.model_dump(mode="json") for element in composition.elements],
                "position": sample["position"]}

    @router.get("/{identifier}/manifest")
    async def manifest(request: Request, identifier: str):
        store, document = await visible(request, identifier)
        document = await project(request, document)
        manifest = {"schema_version": 1, "id": identifier, "name": document["title"],
            "maintenance_error": request.app.state.notifications.retention_error,
            "revision": document["revision"], "objective_id": document["objective_id"],
            "scope": document["scope"], "participants": list(document["participants"].values()),
            "retention": document["retention"], "artifacts": document["artifacts"],
            "coverage": document["coverage"], "evidence": [
                {"id": key, "kind": "observation_metadata", "name": f"{value.get('camera_name') or value['camera_id']} · {value.get('source_name') or value['source_id']} · {value['observed_at']}",
                 "camera_id": value["camera_id"], "source_id": value["source_id"],
                 "href": f"./evidence?evidence_id={quote(key, safe='')}",
                 "uses": [identifier], "expires_at": document["expires_at"]}
                for key, value in document["evidence"].items()],
            "revisions": await asyncio.to_thread(store.revisions, identifier), "deliveries": await asyncio.to_thread(store.deliveries, identifier)}
        return Response(json.dumps(manifest, ensure_ascii=False, allow_nan=False), media_type="application/json",
            headers={"Cache-Control": "private, no-store", "Content-Disposition": f'attachment; filename="occurrence-{identifier}.json"'})

    @router.delete("/{identifier}")
    async def erase(request: Request, response: Response, identifier: str, body: ActivityRevision):
        store, _ = await visible(request, identifier, write=True)
        try:
            await request.app.state.notifications.erase_occurrence(identifier, expected_revision=body.expected_revision)
        except OccurrenceConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        response.headers["Cache-Control"] = "private, no-store"
        return {"id": identifier, "status": "deleted", "external_messages_retracted": False}

    @router.post("/{identifier}/revoke-enrichment")
    async def revoke(request: Request, response: Response, identifier: str, body: ActivityRevision):
        store, _ = await visible(request, identifier, write=True)
        try:
            document = await request.app.state.notifications.revoke_occurrence_enrichment(identifier, expected_revision=body.expected_revision)
        except OccurrenceConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        response.headers["Cache-Control"] = "private, no-store"
        return {"occurrence": document, "external_messages_retracted": False}

    app.include_router(router)
