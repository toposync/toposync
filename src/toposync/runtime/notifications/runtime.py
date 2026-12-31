from __future__ import annotations

import asyncio
import datetime as dt
import logging
import sqlite3
import time
import uuid
from collections.abc import Awaitable, Callable
from itertools import islice
from pathlib import Path
from typing import Any, Literal, NamedTuple
from urllib.parse import quote

from ..commit import wait_for_completion
from .access import ReadFilter
from .events import EventBroadcaster
from .occurrences import (
    Contribution, Enrichment, OccurrenceChange, OccurrenceConflict, OccurrenceExpirationFailed, OccurrenceReference,
    OccurrenceStore, Scope,
)
from .store import NotificationRecord, NotificationStore


_CancelCheck = Callable[[], None]


def _iso(ts: float) -> str:
    try:
        return dt.datetime.fromtimestamp(float(ts), tz=dt.UTC).isoformat()
    except Exception:
        return dt.datetime.now(tz=dt.UTC).isoformat()


def _to_public(rec: NotificationRecord) -> dict[str, Any]:
    image_url = f"/files/{rec.image_path}" if rec.image_path else None
    payload = rec.payload
    if payload.get("source") == "occurrences":
        data = payload.get("data")
        document = data.get("occurrence") if isinstance(data, dict) else None
        if isinstance(document, dict):
            if (document.get("capture_requested") and isinstance(document.get("id"), str)
                    and document["id"] == payload.get("occurrence_id")):
                # Resolve at the authorized image request, without delaying the notice
                # or invalidating queued events when a better crop becomes available.
                image_url = f"/api/activity/{quote(document['id'], safe='')}/images/best"
            # Cards need a summary; authorized detail endpoints own the growing evidence history.
            payload = {**payload, "data": {**data, "occurrence": {
                key: value for key, value in document.items() if key not in {"evidence", "enrichments"}
            }}}
    return {
        "id": rec.id,
        "type": rec.type,
        "title": rec.title,
        "description": rec.description,
        "imageUrl": image_url,
        "createdAt": _iso(rec.created_at),
        "updatedAt": _iso(rec.updated_at),
        "priority": rec.priority_bucket,
        **({"seq": rec.seq, "viewed": rec.viewed} if rec.viewed is not None else {}),
        "payload": payload,
    }


class _Invalidation(NamedTuple):
    occurrence_id: str
    target: Literal["notice", "runtime", "derivatives"]
    notification_id: str | None = None


class NotificationsRuntime:
    def __init__(self, *, data_dir: Path) -> None:
        self.store = NotificationStore(data_dir / "notifications" / "notifications.sqlite3")
        self.occurrences = OccurrenceStore(self.store)
        self.broadcaster = EventBroadcaster()
        self.on_live_notification: Callable[[str], None] | None = None
        self.invalidate_occurrence_runtime: Callable[[str], Awaitable[None]] | None = None
        self.invalidate_occurrence_derivatives: Callable[[str], Awaitable[None]] | None = None
        self.retention_error: str | None = None
        self._retention_lock = asyncio.Lock()
        self._pending_invalidations: dict[_Invalidation, None] = {}
        self.activity_media = None
        self._occurrence_recorders: dict[str, tuple[str, str, str]] = {}
        self._occurrence_recorder_lock = asyncio.Lock()

    async def register_occurrence_recorder(self, *, objective_id: str, kind: str, scope: Scope) -> str:
        key = (objective_id, kind, Scope.model_validate(scope).model_dump_json())
        async with self._occurrence_recorder_lock:
            token = uuid.uuid4().hex
            self._occurrence_recorders[token] = key
            return token

    async def visit_cursor(self, *, objective_id: str, kind: str, scope: Scope, episode_id: str, member_id: str,
                           participant_id: str, category: str, clock_domain: str) -> dict | None:
        scope = Scope.model_validate(scope)
        key = (objective_id, kind, scope.model_dump_json())
        async with self._occurrence_recorder_lock:
            if key not in self._occurrence_recorders.values():
                raise OccurrenceConflict("occurrence_recorder_unavailable")
            return await asyncio.to_thread(
                self.occurrences.visit_cursor, objective_id=objective_id, kind=kind, scope=scope,
                episode_id=episode_id, member_id=member_id, participant_id=participant_id,
                category=category, clock_domain=clock_domain,
            )

    async def unregister_occurrence_recorder(self, *, token: str) -> None:
        async with self._occurrence_recorder_lock:
            key = self._occurrence_recorders.pop(token, None)
            if key is None:
                return
            if key not in self._occurrence_recorders.values():
                identifiers = await asyncio.to_thread(self.occurrences.interrupt, key[0], key[1], Scope.model_validate_json(key[2]))
                for identifier in identifiers:
                    await self._publish_occurrence(identifier)

    async def maintain_occurrences(self) -> None:
        while True:
            await asyncio.sleep(60)
            try:
                await self.expire_occurrences()
            except Exception:
                self.retention_error = self.retention_error or "occurrence_retention_unavailable"
                logging.getLogger(__name__).exception("Occurrence retention maintenance unavailable")

    async def _deliver_invalidation(self, item: _Invalidation) -> None:
        if item.target == "notice":
            assert item.notification_id is not None
            self.broadcaster.discard((item.notification_id,))
            self.broadcaster.publish({"op": "invalidate", "notification_id": item.notification_id,
                "occurrence_id": item.occurrence_id})
            return
        callback = (self.invalidate_occurrence_runtime if item.target == "runtime"
                    else self.invalidate_occurrence_derivatives)
        if callback is not None:
            await callback(item.occurrence_id)

    async def _invalidate_batch(self, changes: list[OccurrenceChange], *, retention: bool = False) -> list[Exception]:
        # Keep identifiers only. Always resolve callbacks against the current extension.
        items = list(islice(self._pending_invalidations, 500)) if retention else []
        for change in changes:
            identifier = change.document["id"]
            items.extend(_Invalidation(identifier, "notice", key) for key in change.invalidated_notifications)
            items.extend((_Invalidation(identifier, "runtime"), _Invalidation(identifier, "derivatives")))
        results = await asyncio.gather(*(self._deliver_invalidation(item) for item in items), return_exceptions=True)
        errors = []
        for item, result in zip(items, results, strict=True):
            if retention:
                self._pending_invalidations.pop(item, None)
            if isinstance(result, BaseException):
                if retention:
                    self._pending_invalidations[item] = None
                if isinstance(result, asyncio.CancelledError) and retention:
                    result = RuntimeError("Occurrence invalidation cancelled")
                if not isinstance(result, Exception):
                    raise result
                errors.append(result)
        return errors

    async def _invalidate_occurrence(self, change: OccurrenceChange) -> None:
        errors = await self._invalidate_batch([change])
        if errors:
            raise errors[0]

    def _notify_local(self, record, operation: str) -> None:
        if operation == "insert" and record.priority_bucket != "silent" and self.on_live_notification:
            try:
                self.on_live_notification(record.id)
            except Exception:
                logging.getLogger(__name__).exception("Local notification unavailable")

    async def _publish_occurrence(self, identifier: str, *, live: bool = False, now: float | None = None) -> None:
        published = await asyncio.to_thread(self.occurrences.publish, identifier, now=now)
        if published is not None:
            record, operation = published
            if live:
                self._notify_local(record, operation)
            created = operation in {"insert", "archived"}
            self.broadcaster.publish({"op": "insert" if created else "update", "notification": _to_public(record)},
                include_global=record.priority_bucket != "silent")

    async def record_occurrence(self, contribution: Contribution, *, retention_seconds: float,
                                request_notice: bool = False, show_in_app: bool = False, notice_priority: str = "medium", now: float | None = None,
                                return_change: bool = False, capture_requested: bool | None = None, admit_live_update: bool = False) -> dict | OccurrenceChange:
        change = await asyncio.to_thread(self.occurrences.record, contribution,
            retention_seconds=retention_seconds, request_notice=request_notice, show_in_app=show_in_app, notice_priority=notice_priority, now=now,
            admit_live_update=admit_live_update, capture_requested=capture_requested)
        if change.changed:
            await self._publish_occurrence(change.document["id"], now=now, live=show_in_app and not contribution.replay)
        if change.requested_delivery is not None:
            # This sink records a local simulation receipt; it has no external transport.
            await asyncio.to_thread(self.occurrences.finish_delivery, change.requested_delivery,
                "confirmed", reason="simulated_sink", now=now)
        return change if return_change else change.document

    async def enrichment_allowed(self, reference: OccurrenceReference, *, evidence: dict | None = None) -> bool:
        return await asyncio.to_thread(self.occurrences.enrichment_allowed, reference, evidence=evidence)

    async def enrich_occurrence(self, enrichment: Enrichment, *, now: float | None = None) -> dict:
        change = await asyncio.to_thread(self.occurrences.enrich, enrichment, now=now)
        if change.changed:
            await self._publish_occurrence(change.document["id"], now=now)
        return change.document

    async def erase_occurrence(self, identifier: str, *, expected_revision: int) -> dict:
        change = await asyncio.to_thread(self.occurrences.erase, identifier, expected_revision=expected_revision)
        await self._invalidate_occurrence(change)
        await self._remove_captures(identifier, supplements_only=False)
        return change.document

    def reconcile_supplements(self) -> None:
        """Apply deletions and privacy changes made by an older installation."""
        for identifier, revision in self.activity_media.supplemental_revisions():
            with self.store._lock:
                document = self.occurrences.get(identifier, read_filter=lambda _: True)
                if not document or not document.get("enrichment_allowed") or document.get("privacy_revision") != revision:
                    self.activity_media.remove(identifier, supplements_only=True)

    async def _remove_captures(self, identifier: str, *, supplements_only: bool) -> None:
        if self.activity_media is not None:
            try:
                await asyncio.to_thread(self.activity_media.remove, identifier, supplements_only=supplements_only)
            except OSError:
                self.retention_error = "occurrence_retention_unavailable"
                logging.getLogger(__name__).exception("Activity image deletion pending")

    async def revoke_occurrence_enrichment(self, identifier: str, *, expected_revision: int) -> dict:
        change = await asyncio.to_thread(self.occurrences.revoke_enrichment, identifier, expected_revision=expected_revision)
        await self._invalidate_occurrence(change)
        await self._remove_captures(identifier, supplements_only=True)
        await self._publish_occurrence(identifier)
        return change.document

    async def expire_occurrences(self, *, now: float | None = None, for_read: bool = False) -> int:
        async with self._retention_lock:
            # Reads filter by expiry independently. Leave retries to the maintenance timer.
            if for_read and self.retention_error:
                return 0
            worker = asyncio.create_task(self._expire_batch(now=now, for_read=for_read))
            if await wait_for_completion(worker):
                worker.exception()
                raise asyncio.CancelledError
            return worker.result()

    async def _expire_batch(self, *, now: float | None, for_read: bool) -> int:
        changes = []
        errors = []
        try:
            changes = await asyncio.to_thread(self.occurrences.expire, now=now)
        except OccurrenceExpirationFailed as failure:
            changes = failure.changes
            errors.extend(failure.errors)
        except Exception as error:
            errors.append(error)

        errors.extend(await self._invalidate_batch(changes, retention=True))
        if self.activity_media is not None:
            deferred = set()
            for change in changes:
                identifier = change.document["id"]
                try:
                    await asyncio.to_thread(self.activity_media.remove, identifier)
                except Exception as error:
                    deferred.add(identifier)
                    errors.append(error)
            if not for_read:
                try:
                    await asyncio.to_thread(self.activity_media.maintain, now=now, deferred=frozenset(deferred))
                except Exception as error:
                    errors.append(error)

        if errors or self._pending_invalidations:
            self.retention_error = ("occurrence_storage_unavailable" if any(
                isinstance(error, sqlite3.Error) for error in errors) else "occurrence_retention_unavailable")
            if errors:
                raise errors[0]
        elif not for_read:
            self.retention_error = None
        return len(changes)

    async def capture_failed(self, *, identifier: str):
        def save():
            with self.store._lock:
                document = self.occurrences.get(identifier, read_filter=lambda _: True)
                if document and document["status"] not in {"deleted", "expired"} and document.get("capture_requested"):
                    self.activity_media.failed(identifier, document["expires_at"])
        if self.activity_media is not None:
            await asyncio.to_thread(save)

    async def capture_occurrence(self, *, identifier, evidence, blob, metadata, settings):
        def save():
            # Serialize the final privacy check and media publication with deletion.
            with self.store._lock:
                document = self.occurrences.get(identifier, read_filter=lambda _: True)
                if document is None or document["status"] in {"deleted", "expired"}:
                    return None
                retained = document["evidence"].get(evidence["evidence_id"])
                if retained is None or any(retained.get(key) != evidence.get(key) for key in retained):
                    raise ValueError("Capture must match durable occurrence evidence")
                return self.activity_media.add(document, evidence, blob, metadata, settings)
        if self.activity_media is None:
            raise RuntimeError("Activity image storage is unavailable")
        return await asyncio.to_thread(save)

    def _verified_capture(self, reference: OccurrenceReference, evidence: dict, *, now: float,
                          closed_member: bool = False):
        # Same lock order as publication. A queued write is never a receipt.
        document = self.occurrences.capture_document(reference, evidence, now=now, closed_member=closed_member)
        if document is None:
            return None
        original = self.activity_media.subject_capture(reference, now=now)
        if not original or original.get("member_id") != evidence["member_id"]:
            return None
        return document, original

    async def capture_confirmed(self, *, reference: OccurrenceReference, evidence: dict,
                                closed_member: bool = False) -> bool:
        if self.activity_media is None:
            return False
        reference = OccurrenceReference.model_validate(reference)

        def check():
            with self.store._lock:
                return self._verified_capture(reference, evidence, now=time.time(),
                                              closed_member=closed_member) is not None

        return await asyncio.to_thread(check)

    async def attach_capture(self, *, reference: OccurrenceReference, evidence: dict, attempt_id: str,
                             capture: dict, image) -> str | None:
        """Persist an approved crop, without recording a new observation or sending a notice."""
        from ..pipelines.activity_capture import encode_capture, reserve_capture_bytes, release_capture_bytes
        from .activity_media import SupplementalCapture

        if self.activity_media is None:
            return None
        reference = OccurrenceReference.model_validate(reference)
        evidence = dict(evidence)
        frame = SupplementalCapture(attempt_id=attempt_id, **capture)
        if (frame.camera_id != evidence.get("camera_id") or frame.source_id == evidence.get("source_id")
                or frame.observed_at <= reference.observed_at or frame.observed_at > time.time()):
            return None

        def save():
            with self.store._lock:
                verified = self._verified_capture(reference, evidence, now=time.time())
                if not verified:
                    return None
                policy = verified[1].get("settings")
                if not policy or not policy["captures_enabled"]:
                    return None
            size = len(image) if isinstance(image, (bytes, bytearray)) else image.nbytes
            if size > 16 * 1024 * 1024 or not reserve_capture_bytes(size):
                return None
            try:
                blob, encoded = encode_capture(image, policy["capture_profile"])
            finally:
                release_capture_bytes(size)
            # A close, revocation, expiry or eviction while encoding cancels publication.
            with self.store._lock, self.activity_media.storage._lock:
                now = time.time()
                verified = self._verified_capture(reference, evidence, now=now)
                if not verified or verified[1].get("settings") != policy:
                    return None
                document, original = verified
                return self.activity_media.attach(document, reference, original, frame, blob, encoded, now=now)

        return await asyncio.to_thread(save)

    async def best_capture(self, *, identifier: str, read_filter: ReadFilter) -> dict | None:
        if self.activity_media is None:
            return None

        def select():
            document = self.occurrences.get(identifier, read_filter=read_filter)
            if not document or document["status"] in {"deleted", "expired"}:
                return None
            revision = document["privacy_revision"]
            item = self.activity_media.best(identifier, privacy_revision=revision)
            current = self.occurrences.get(identifier, read_filter=read_filter)
            if not current or current.get("privacy_revision") != revision or not item or time.time() >= item["expires_at"]:
                return None
            return item

        return await asyncio.to_thread(select)

    async def list(
        self,
        *,
        before: int | None = None,
        limit: int = 50,
        priorities: list[str] | tuple[str, ...] | None = None,
        types: list[str] | tuple[str, ...] | None = None,
        query: str | None = None,
        data_filter: dict[str, str] | None = None,
        notification_ids: list[str] | None = None,
        created_after: float | None = None,
        created_before: float | None = None,
        include_silent: bool = False,
        read_filter: ReadFilter | None = None,
    ) -> tuple[list[dict[str, Any]], int | None]:
        return await asyncio.to_thread(
            self.list_sync,
            before=before,
            limit=limit,
            priorities=priorities,
            types=types,
            query=query,
            data_filter=data_filter,
            notification_ids=notification_ids,
            created_after=created_after,
            created_before=created_before,
            include_silent=include_silent,
            read_filter=read_filter,
        )

    def list_sync(
        self,
        *,
        before: int | None = None,
        limit: int = 50,
        priorities: list[str] | tuple[str, ...] | None = None,
        types: list[str] | tuple[str, ...] | None = None,
        query: str | None = None,
        data_filter: dict[str, str] | None = None,
        notification_ids: list[str] | None = None,
        created_after: float | None = None,
        created_before: float | None = None,
        include_silent: bool = False,
        read_filter: ReadFilter | None = None,
        viewer_id: str | None = None,
        ongoing: bool = False,
        cancel_check: _CancelCheck | None = None,
    ) -> tuple[list[dict[str, Any]], int | None]:
        records, next_cursor = self.store.list(
            before=before,
            limit=limit,
            priorities=priorities,
            types=types,
            query=query,
            data_filter=data_filter,
            notification_ids=notification_ids,
            created_after=created_after,
            created_before=created_before,
            include_silent=include_silent,
            read_filter=read_filter,
            viewer_id=viewer_id,
            ongoing=ongoing,
            cancel_check=cancel_check,
        )
        if cancel_check is not None:
            cancel_check()
        return ([_to_public(r) for r in records], next_cursor)

    async def count_by_priority(self) -> dict[str, int]:
        return await asyncio.to_thread(self.store.count_by_priority)

    async def count_summary(self, *, read_filter: ReadFilter | None = None, viewer_id: str = "") -> dict[str, Any]:
        return await asyncio.to_thread(self.count_summary_sync, read_filter=read_filter, viewer_id=viewer_id)

    def count_summary_sync(
        self,
        *,
        read_filter: ReadFilter | None = None,
        viewer_id: str = "",
        filters: dict[str, Any] | None = None,
        include_through_seq: bool = False,
        cancel_check: _CancelCheck | None = None,
    ) -> dict[str, Any]:
        counts = self.store.count_summary(
            viewer_id=viewer_id, read_filter=read_filter, filters=filters or {}, cancel_check=cancel_check,
        )
        if not include_through_seq:
            counts.pop("through_seq")
            counts.pop("selection_revision")
        return counts

    async def mark_all_viewed(self, *, read_filter: ReadFilter | None = None, viewer_id: str = "") -> dict[str, Any]:
        if read_filter is None:
            await asyncio.to_thread(self.store.mark_all_viewed, viewer_id=viewer_id)
        else:
            # A global cursor would also consume other sources if a grant is expanded later.
            await asyncio.to_thread(
                self.store.mark_selection_viewed, viewer_id=viewer_id, read_filter=read_filter,
                filters={}, through_seq=None,
            )
        return await self.count_summary(read_filter=read_filter, viewer_id=viewer_id)

    async def get(self, notification_id: str, *, read_filter: ReadFilter | None = None) -> dict[str, Any] | None:
        return await asyncio.to_thread(self.get_sync, notification_id, read_filter=read_filter)

    async def get_occurrence(self, identifier: str, *, read_filter: ReadFilter) -> dict | None:
        return await asyncio.to_thread(self.occurrences.get, identifier, read_filter=read_filter)

    async def event_visible(self, event: dict, *, read_filter: ReadFilter) -> bool:
        if event.get("op") == "invalidate":
            identifier = event.get("occurrence_id")
            return isinstance(identifier, str) and await asyncio.to_thread(
                self.occurrences.get, identifier, read_filter=read_filter) is not None
        if event.get("op") == "resync":
            identifier = event.get("notification_id")
            # Overflow carries no source data; the stream checks its own permission.
            if identifier is None:
                return True
            return isinstance(identifier, str) and await self.get(identifier, read_filter=read_filter) is not None
        queued = event.get("notification")
        if not isinstance(queued, dict) or not read_filter(queued.get("payload") or {}):
            return False
        current = await self.get(queued.get("id", ""), read_filter=read_filter)
        if current is None:
            return False
        # A queued snapshot must not resurrect content edited or erased since publication.
        for key in ("updatedAt", "title", "description", "imageUrl", "priority"):
            if current.get(key) != queued.get(key):
                return False
        return {key: value for key, value in current["payload"].items() if key != "ephemeral_image_status"} == {
            key: value for key, value in queued.get("payload", {}).items() if key != "ephemeral_image_status"}

    def get_sync(
        self,
        notification_id: str,
        *,
        read_filter: ReadFilter | None = None,
        cancel_check: _CancelCheck | None = None,
    ) -> dict[str, Any] | None:
        rec = self.store.get(notification_id, cancel_check=cancel_check, read_filter=read_filter)
        if cancel_check is not None:
            cancel_check()
        return _to_public(rec) if rec is not None else None

    async def upsert(
        self,
        *,
        type: str,
        title: str,
        description: str = "",
        image_path: str | None = None,
        payload: dict[str, Any] | None = None,
        dedupe_key: str | None = None,
        ephemeral_image: dict[str, Any] | None = None,
        live_pipeline: bool = False,
    ) -> dict[str, Any]:
        rec, operation = await asyncio.to_thread(
            self.store.upsert_for_delivery,
            type=type,
            title=title,
            description=description,
            image_path=image_path,
            payload=payload,
            dedupe_key=dedupe_key,
        )
        if live_pipeline:
            self._notify_local(rec, operation)
        public = _to_public(rec)
        if operation in {"unchanged", "archived"}:
            return public
        self.broadcaster.publish(
            {"op": operation, "notification": public},
            ephemeral_image=ephemeral_image,
            include_global=rec.priority_bucket != "silent",
        )
        return public

    async def erase_derivatives(self, provider: str, scope: str, through: float) -> int:
        changed = await asyncio.to_thread(self.store.erase_derivatives, provider, scope, through)
        self.broadcaster.discard(changed)
        for identifier in changed:
            # The stream checks access to the surviving record before requesting a reload.
            self.broadcaster.publish({"op": "resync", "notification_id": identifier})
        return len(changed)

    async def close_open_pipeline_notifications(
        self,
        *,
        reason: str = "runtime_restart",
        batch_size: int = 500,
    ) -> int:
        reason = str(reason or "").strip() or "runtime_restart"
        closed = 0
        while True:
            records = await asyncio.to_thread(
                self.store.list_open_pipeline_notifications, limit=max(1, int(batch_size))
            )
            if not records:
                break
            for rec in records:
                payload = dict(rec.payload or {})
                payload["lifecycle"] = "close"
                payload["status"] = "closed"
                payload["reason"] = reason

                # Restart supplies no new source sample. Preserve the recorded
                # interval (including a valid zero origin), never add downtime or
                # infer that an unlabelled legacy source timestamp is Unix time.

                await self.upsert(
                    type=rec.type,
                    title=rec.title,
                    description=rec.description,
                    image_path=rec.image_path,
                    payload=payload,
                    dedupe_key=rec.dedupe_key,
                )
                closed += 1
        return closed
