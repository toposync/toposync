"""Resolve the same authorized history selection for pages, counts and read receipts."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException, Query, Request

from ..auth import authorize_request, request_auth_context
from .access import NotificationAccess, ReadFilter
from .automatic_origin import matches_automatic_notice
from .store import parse_data_filter
from .time_query import resolve_history_time


@dataclass(frozen=True, slots=True)
class HistoryRequest:
    viewer_id: str
    read_filter: ReadFilter
    metadata_only: bool
    filters: dict[str, Any]
    search: dict[str, Any] | None = None


async def history_request(
    request: Request,
    priority: list[str] | None = Query(default=None),
    notification_type: list[str] | None = Query(default=None, alias="type"),
    query: str | None = None,
    automatic_rule_id: str | None = Query(default=None, min_length=1, max_length=128),
    data_filter: str | None = Query(default=None, max_length=8192),
    created_after: float | None = Query(default=None, ge=0, allow_inf_nan=False),
    created_before: float | None = Query(default=None, ge=0, allow_inf_nan=False),
) -> HistoryRequest:
    authorize_request(request, action="core:notifications:read")
    if created_after is not None and created_before is not None and created_after >= created_before:
        raise HTTPException(422, "Notification time interval must have positive duration")
    try:
        filters = parse_data_filter(data_filter)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    context = request_auth_context(request)
    viewer_id = context.principal.user_id
    metadata_only = bool(context.agent_scopes and "images" not in context.agent_scopes)
    if metadata_only and (query or filters or automatic_rule_id):
        raise HTTPException(403, {"code": "agent_permission_required", "requires": ["images"]})
    access = NotificationAccess(request)
    read_filter: ReadFilter = access
    if automatic_rule_id is not None:
        controller = request.app.state.automatic
        rule = controller.managed_rules.get(automatic_rule_id, {})
        selection = rule.get("summary", {}).get("notice_filter")
        no_matches = {"notification_ids": [], "created_after": created_after}
        if not selection and controller.available:
            return HistoryRequest(viewer_id, access, metadata_only, no_matches)
        # Suspended providers no longer discover rules. Verify origin and access scope anyway.
        selection = selection or {}
        if any(key in filters and filters[key] != value for key, value in selection.items()):
            return HistoryRequest(viewer_id, access, metadata_only, no_matches)
        try:
            filters = parse_data_filter({**filters, **selection})
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        owner_id = controller._managed_owner(controller.state)

        def matches_selection(payload: dict[str, Any]) -> bool:
            return access(payload) and matches_automatic_notice(payload, automatic_rule_id, owner_id)

        read_filter = matches_selection

    search = None
    if query and (created_after is not None or created_before is not None):
        query, _ = resolve_history_time(query, None, explicit_range=True)
    elif query:
        settings = await request.app.state.config_store.get_settings()
        query, interpretation = resolve_history_time(query, settings.core.get("timezone"))
        if interpretation and interpretation.get("reason"):
            search = {"mode": "literal", "status": "degraded", **interpretation}
            return HistoryRequest(viewer_id, access, metadata_only, {"notification_ids": []}, search)
        if interpretation:
            created_after = interpretation["time_range"]["created_after"]
            created_before = interpretation["time_range"]["created_before"]
            search = {"mode": "literal", "status": "ready", **interpretation}

    return HistoryRequest(viewer_id, read_filter, metadata_only, {
        "priorities": priority,
        "types": notification_type,
        "query": query,
        "data_filter": filters,
        "created_after": created_after,
        "created_before": created_before,
    }, search)
