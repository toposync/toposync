"""Scoped geometry review and short, user-initiated checks of an existing observation."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
import math
import re
import secrets
import time
from typing import Annotated

from fastapi import Body, HTTPException, Query, Request, Response

from .line_barriers import resolve_barriers


_ID = Annotated[str, Query(min_length=1, max_length=256, pattern=r"^[^*]+$")]
_HASH = Annotated[str, Query(pattern=r"^[0-9a-f]{64}$")]
_TEST_SECONDS = 90


@dataclass
class PassageTest:
    target: tuple[str, ...]
    start: float
    finish_at: float | None = None
    result: str | None = None


def _drawing_source(props):
    # Preserve authored numbers for a comparison with pending edits in the element editor.
    return [[props[point]["x"], props[point]["z"]] for point in ("a", "b")] + [
        props.get("drawing_tolerance_m"),
        [
            [
                o.get(key)
                for key in (
                    "id",
                    "kind",
                    "passage_kind",
                    "center_m",
                    "width_m",
                    "drawing_tolerance_m",
                )
            ]
            for o in props.get("openings", [])
            if o["kind"] == "door"
        ],
    ]


def _bin_interval(place, barrier):
    if not isinstance(place, str):
        return None
    if place.startswith("opening:"):
        opening = next((o for o in barrier.openings if o.id == place[8:]), None)
        return (opening.start_m, opening.end_m) if opening else None
    match = re.fullmatch(r"0:([0-9]{1,10})", place)
    if not match:
        return None
    width = max(1.0, 4 * barrier.drawing_tolerance_m)
    start = int(match[1]) * width
    end = min(start + width, barrier.lengths[0])
    return (start, end) if start < end else None


def _display_bins(items, ambiguous, barrier):
    counts = {}
    for item in items:
        interval = _bin_interval(item["location_bin"], barrier)
        if interval:
            key = (*interval, "situated")
            counts[key] = counts.get(key, 0) + item["passages"]
    for item in ambiguous:
        start = max(0, item["start_m"])
        end = min(barrier.lengths[0], item["end_m"])
        if end > start:
            counts[(start, end, "ambiguous")] = item["passages"]
    # Never plot isolated observations. The supporting suggestion also spans several days.
    return [
        {"start_m": start, "end_m": end, "kind": kind, "passages": count}
        for (start, end, kind), count in sorted(counts.items())
        if count >= 3
    ]


def _sample_result(store, scope_id, barrier, opening, start, end):
    with store._transaction(time.time()) as db:
        rows = list(
            db.execute(
                "SELECT place,hint,eligible,policy FROM seen "
                "WHERE scope=? AND instant>=? AND instant<=? AND expires>? LIMIT 2",
                (scope_id, start, end, time.time()),
            )
        )
    if not rows:
        return "unobserved"
    if len(rows) != 1:
        return "multiple"
    place, hint, qualified, policy = rows[0]
    if not qualified:
        return "unqualified"
    if policy == "permitted" and place == f"opening:{opening.id}":
        return "in_opening"
    if policy == "ambiguous" and hint == opening.id:
        return "at_edge"
    if policy == "restricted" and (interval := _bin_interval(place, barrier)):
        width = max(1.0, 4 * barrier.drawing_tolerance_m)
        if interval[0] >= opening.start_m - width and interval[1] <= opening.end_m + width:
            return "nearby_restricted"
    return "inconclusive"


def install_passage_review_routes(app, store, authorize):
    # Sessions are process-local. A restart ends a test without changing any learned data or geometry.
    sessions = OrderedDict()

    async def review_target(
        request, camera, composition_id, barrier_id, opening_id, scope_id, *, test=False
    ):
        from .unusual_passage import current_profile_scope

        authorize(request, camera, configure_camera=test)
        config = await app.state.config_store.get_config()
        composition = next((c for c in config.compositions if c.id == composition_id), None)
        barriers, _ = resolve_barriers(composition, [barrier_id])
        barrier = next((b for b in barriers if b.id == barrier_id and b.kind == "wall"), None)
        opening = (
            next((o for o in barrier.openings if o.id == opening_id), None) if barrier else None
        )
        if opening:
            current = current_profile_scope(config, camera, composition_id)
            review = await asyncio.to_thread(
                store.review,
                camera,
                composition_id,
                barrier_id,
                opening_id,
                scope_id,
                current=current,
            )
            if review is not None:
                return (
                    barrier,
                    opening,
                    review,
                    next(e.props for e in composition.elements if e.id == barrier_id),
                )
        raise HTTPException(404, "Passage review unavailable")

    @app.get("/api/cameras/passage-profile/review")
    async def review(
        request: Request,
        response: Response,
        camera_id: _ID,
        composition_id: _ID,
        barrier_id: _ID,
        opening_id: _ID,
        scope_id: _HASH,
    ):
        barrier, opening, summary, props = await review_target(
            request, camera_id, composition_id, barrier_id, opening_id, scope_id
        )
        try:
            authorize(request, camera_id, configure_camera=True)
            can_test = True
        except HTTPException as error:
            if error.status_code != 403:
                raise
            can_test = False
        response.headers["Cache-Control"] = "private, no-store"
        return {
            "barrier_id": barrier.id,
            "barrier_name": barrier.name,
            "opening_id": opening.id,
            "opening_name": opening.name,
            "geometry_revision": barrier.revision,
            "scope_id": scope_id,
            "vertices": [p.model_dump() for p in barrier.vertices],
            "drawing_source": _drawing_source(props),
            "source_id": summary["source_id"],
            "view_id": summary["view_id"],
            "category": summary["category"],
            "length_m": barrier.lengths[0],
            "start_m": opening.start_m,
            "end_m": opening.end_m,
            "drawing_tolerance_m": opening.drawing_tolerance_m
            if opening.drawing_tolerance_m is not None
            else barrier.drawing_tolerance_m,
            "days": summary["days"],
            "passages": summary["passages"],
            "can_test": can_test,
            "bins": _display_bins(summary["bins"], summary["ambiguous_bins"], barrier),
        }

    @app.post("/api/cameras/passage-profile/review/test")
    async def start(
        request: Request,
        camera_id: _ID,
        composition_id: _ID,
        barrier_id: _ID,
        opening_id: _ID,
        scope_id: _HASH,
    ):
        await review_target(
            request, camera_id, composition_id, barrier_id, opening_id, scope_id, test=True
        )
        user = request.state.auth_context.principal.user_id
        target = (user, camera_id, composition_id, barrier_id, opening_id, scope_id)
        now = time.time()
        for token, session in list(sessions.items()):
            if now > session.start + _TEST_SECONDS + 120:
                del sessions[token]
            elif (
                session.target == target
                and session.finish_at is None
                and now <= session.start + _TEST_SECONDS
            ):
                return {"token": token, "seconds": math.ceil(session.start + _TEST_SECONDS - now)}
        while len(sessions) >= 128:
            sessions.popitem(last=False)
        token = secrets.token_urlsafe(24)
        sessions[token] = PassageTest(target=target, start=now)
        return {"token": token, "seconds": _TEST_SECONDS}

    @app.post("/api/cameras/passage-profile/review/test/finish")
    async def finish(
        request: Request,
        camera_id: _ID,
        composition_id: _ID,
        barrier_id: _ID,
        opening_id: _ID,
        scope_id: _HASH,
        token: Annotated[str, Body(embed=True, min_length=32, max_length=32)],
    ):
        barrier, opening, _, _ = await review_target(
            request, camera_id, composition_id, barrier_id, opening_id, scope_id, test=True
        )
        target = (
            request.state.auth_context.principal.user_id,
            camera_id,
            composition_id,
            barrier_id,
            opening_id,
            scope_id,
        )
        entry = sessions.get(token)
        now = time.time()
        if not entry or entry.target != target or now > entry.start + _TEST_SECONDS + 120:
            raise HTTPException(404, "Test unavailable")
        if entry.finish_at is None:
            entry.finish_at = min(now, entry.start + _TEST_SECONDS)
        if entry.result is None:
            observed = await asyncio.to_thread(
                _sample_result,
                store,
                scope_id,
                barrier,
                opening,
                entry.start,
                entry.finish_at,
            )
            if entry.result is None:
                entry.result = observed
        return {"result": entry.result}
