"""Read the retained capture markers without retrieving media or using the legacy 40k cap."""

from __future__ import annotations

import base64
import bisect
import hashlib
import heapq
import json
import math
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from .telemetry import METRIC_STORE_IMAGE, PipelineTelemetryStore, capture_world
from ..notifications.access import ReadFilter, retained
from ..notifications.store import NotificationStore

CaptureMode = Literal["items", "groups", "bins", "spatial", "cameras"]
Marker = dict[str, Any]
Link = dict[str, Any]
Key = tuple[float, str]
GroupKey = tuple[Any, ...]


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) and len(value) <= 512 else ""


def _object(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _evidence_paths(payload: dict, image_path: str | None):
    for items in _object(payload.get("stored_images")).values():
        if isinstance(items, list):
            for image in items:
                if isinstance(image, dict) and isinstance(image.get("rel_path"), str):
                    if image["rel_path"] == image_path:
                        image_path = None
                    yield image["rel_path"], image
    if image_path:
        yield image_path, {}


def _trail_positions(payload: dict) -> dict[int, dict | None]:
    """Index exact frame times once per notice, never interpolate or borrow another track."""
    positions: dict[int, dict | None] = {}
    if _object(payload.get("event")).get("duration_status") == "clock_changed":
        return positions

    def add(points):
        if not isinstance(points, list):
            return
        for sample in points:
            timestamp = _object(sample).get("ts")
            if type(timestamp) not in (int, float) or not 0 <= timestamp < 1e12:
                continue
            key = int(timestamp * 1000)
            point = capture_world(sample)
            if positions.setdefault(key, point) != point:
                positions[key] = None

    add(payload.get("trail"))
    # Cadence reducers retain observations that are absent from the simplified
    # trail. A group's member paths are not positions of the group itself.
    history = _object(payload.get("spatial_history"))
    trails = history.get("trails")
    subject = _object(payload.get("subject")) or _object(_object(payload.get("data")).get("subject"))
    identity = _text(payload.get("subject_id")) or _text(subject.get("id"))
    if identity and _text(subject.get("id")) in ("", identity) and (
        history.get("version") == 1 and isinstance(trails, list)
    ):
        for trail in trails:
            if _object(trail).get("subject_id") == identity:
                add(trail.get("points"))
    return positions


def _notification_links(identifier: str, payload: dict, image_path: str | None):
    data = _object(payload.get("data"))
    # A notice can join several cameras. Its most recent camera and position
    # do not identify the origin of each attached file.
    scope = _object(payload.get("access_scope")).get("camera_ids")
    single = not isinstance(scope, list) or len(scope) <= 1
    notice_camera = _text(data.get("camera_id") or payload.get("camera_id"))
    scoped_camera = _text(scope[0]) if isinstance(scope, list) and len(scope) == 1 else ""
    notice_camera = notice_camera or scoped_camera
    known_source = (
        single and notice_camera and (not scoped_camera or scoped_camera == notice_camera)
    )
    trail = None
    for path, image in _evidence_paths(payload, image_path):
        camera = _text(image.get("camera_id"))
        name = _text(image.get("camera_name"))
        if single and (not camera or camera == notice_camera):
            camera = camera or notice_camera
            name = name or _text(data.get("camera_name") or payload.get("camera_name"))
        link: Link = {
            "notification_id": identifier,
            "camera_id": camera or None,
            "camera_name": name or None,
            "world": capture_world(image.get("world"), _text(image.get("composition_id"))),
        }
        # A subject anchor describes the latest packet, never all photos of a moving subject.
        if known_source and camera == notice_camera and "world" not in image:
            if trail is None:
                trail = _trail_positions(payload)
            stored = image.get("stored_ts_ms")
            if stored is None and trail:
                # Legacy cover paths have only the marker time. For ordinary attachments
                # cache one matched point instead of retaining the entire trajectory.
                link["trail"] = trail
            elif type(stored) is int and stored in trail:
                link["trail"] = {stored: trail[stored]}
        yield path, link


def _strings(document):
    pending = [document]
    while pending:
        value = pending.pop()
        if isinstance(value, str):
            yield value.removeprefix("/files/")
        elif isinstance(value, dict):
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)


class CaptureLinks:
    """Cache only the unrestricted projection, never a viewer-specific access decision."""

    def __init__(self) -> None:
        self._mutex = threading.Lock()
        self._version = None
        self._expires = 0.0
        self._links: dict[str, Link] = {}

    def read(
        self,
        store: NotificationStore,
        *,
        access: ReadFilter,
        unrestricted: bool,
        cancel: Callable[[], None],
        notification_id: str | None = None,
    ) -> dict[str, Link]:
        if not unrestricted:
            # Shared evidence must still pass every referring notice's access checks.
            return self._scan(store, access, False, cancel, notification_id)[0]
        if notification_id is not None:
            # A focused owner lookup needs only one indexed record, not the global projection.
            record = store.get(notification_id, read_filter=access, cancel_check=cancel)
            if not record or record.id != notification_id or record.priority_bucket == "silent":
                return {}
            return dict(_notification_links(record.id, record.payload, record.image_path))
        with self._mutex:
            cancel()
            # Both local changes and commits from a second process invalidate the projection.
            revision = store.capture_revision()
            if revision != self._version or self._expires <= time.time():
                self._links, self._expires = self._scan(store, access, True, cancel)
                self._version = revision
            return self._links

    @staticmethod
    def _scan(
        store: NotificationStore,
        access: ReadFilter,
        unrestricted: bool,
        cancel: Callable[[], None],
        notification_id: str | None = None,
    ):
        links: dict[str, Link] = {}
        denied: set[str] = set()
        expires = math.inf
        # NotificationAccess tests retention per record and authorizes the complete
        # scope. Reuse identical scope checks only within this request.
        permissions: dict[str, bool] = {}

        def visible(payload: dict) -> bool:
            if not retained(payload):
                return False
            if unrestricted:
                return True  # The route already required NotificationAccess.principal().
            key = json.dumps(payload.get("access_scope"), separators=(",", ":"))
            if key not in permissions:
                permissions[key] = access(payload)
            return permissions[key]

        def visit(identifier, image_path, payload, priority):
            nonlocal expires
            if priority == "silent" or not visible(payload):
                if not unrestricted:
                    # file_visible requires all references to be authorized, even shared media.
                    denied.update(_strings(payload))
                    if image_path:
                        denied.add(image_path)
                return
            if notification_id is not None and identifier != notification_id:
                return
            if payload.get("source") == "occurrences":
                expires = min(expires, payload["data"]["occurrence"]["expires_at"])
            for path, link in _notification_links(identifier, payload, image_path):
                previous = links.get(path)
                if previous is None or previous.get("notification_id") == identifier:
                    links[path] = link
                elif "alternatives" in previous:
                    previous["alternatives"][identifier] = link
                else:
                    # No single notice owns a shared file. Keep its references separate
                    # so a later bell selection can still identify the matching one.
                    links[path] = {"alternatives": {previous["notification_id"]: previous, identifier: link}}

        store.visit_capture_references(visit, cancel_check=cancel)
        for path in denied:
            links.pop(path, None)
        return links, expires


def _selected_links(links: dict[str, Link], identifiers: set[str], cancel: Callable[[], None]) -> dict[str, Link]:
    """Intersect already authorized references without mutating the shared cache."""
    selected = {}
    for index, (path, link) in enumerate(links.items()):
        if index % 512 == 0:
            cancel()
        if link.get("notification_id") in identifiers:
            selected[path] = link
        elif "alternatives" in link:
            choices = link["alternatives"]
            matching = choices.keys() & identifiers
            if matching:
                # The file is in the selection even if its attribution is still ambiguous.
                selected[path] = choices[next(iter(matching))] if len(matching) == 1 else {}
    return selected


def camera_sources(pipelines) -> dict[str, str]:
    sources = {}
    for pipeline in pipelines:
        nodes = pipeline.graph.get("nodes")
        if not isinstance(nodes, list):
            continue
        origins = [
            _text(_object(node.get("config")).get("camera_id"))
            for node in nodes
            if isinstance(node, dict) and node.get("operator") == "camera.source"
        ]
        if len(origins) == 1 and origins[0]:
            sources[pipeline.name] = origins[0]
    return sources


def _group_id(key: GroupKey) -> str:
    # An identifier, not a capability. Every drill-down re-applies all permissions.
    payload = json.dumps(key, separators=(",", ":")).encode()
    return key[0] + hashlib.sha256(payload).hexdigest()[:32]


def _cursor(key: Key) -> str:
    return base64.urlsafe_b64encode(json.dumps(key, ensure_ascii=False).encode()).decode()


def parse_cursor(value: str | None) -> Key | None:
    if value is None:
        return None
    try:
        pair = json.loads(base64.b64decode(value, altchars=b"-_", validate=True))
        if (
            isinstance(pair, list)
            and len(pair) == 2
            and type(pair[0]) in (int, float)
            and 0 < pair[0] < 1e12
            and isinstance(pair[1], str)
            and pair[1]
        ):
            return pair[0], pair[1]
    except (ValueError, RecursionError):
        pass
    raise ValueError("Invalid capture cursor")


def _event_key(path: str, pipeline: str, marker: Marker, link: Link) -> GroupKey:
    if notice := link.get("notification_id"):
        return ("n", notice)
    if event := marker.get("event_id"):
        return ("e", pipeline, marker.get("event_origin"), event)
    return ("i", path)


_LEGACY_CAMERA_EVENT = re.compile(r"(grp|evt):camera:([A-Za-z0-9_-]{1,40}):[^:]+:[^:]+:[^:]+")


def _legacy_camera(marker: Marker) -> str | None:
    # Older store_images markers kept the camera in both the event identity
    # and the original filename. Never guess from just one or a flow's current graph.
    event = _LEGACY_CAMERA_EVENT.fullmatch(_text(marker.get("event_id")))
    if not event or event[2] == "no_camera":
        return None
    camera = event[2]
    fields = marker["rel_path"].rpartition("/")[2].split("__", 5)
    subject = "group_event" if event[1] == "grp" else "event"
    if (
        len(fields) == 6
        and fields[1] == camera
        and fields[4] == subject
        and 0 < marker["ts"] < 1e12
        and fields[0] == str(int(marker["ts"] * 1000))
    ):
        return camera
    return None


def _camera_key(camera: str | None, inferred: bool) -> GroupKey:
    return ("c", camera, inferred)


def _space_key(world: dict | None, camera: str | None, inferred: bool) -> GroupKey:
    if world:
        return (
            "w",
            world["composition_id"],
            math.floor(world["x"] * 2),
            math.floor(world["z"] * 2),
        )
    return ("s", camera, inferred)


@dataclass(frozen=True, slots=True)
class CaptureQuery:
    mode: CaptureMode = "items"
    after: float | None = None
    before: float | None = None
    pipeline_names: frozenset[str] = frozenset()
    camera_ids: frozenset[str] = frozenset()
    group_ids: frozenset[str] = frozenset()
    linked_only: bool = False
    notification_id: str | None = None
    bins: int = 64
    limit: int = 60
    cursor: Key | None = None


def capture_page(
    store: PipelineTelemetryStore | None,
    query: CaptureQuery,
    *,
    links: dict[str, Link],
    inferred_cameras: dict[str, str],
    unrestricted: bool,
    allow_world: bool,
    cancel: Callable[[], None],
    matching_notice_ids: set[str] | None = None,
) -> dict:
    """Identity is the retained file path. Sort ties by that same stable key."""
    rows: dict[str, tuple[float, str, Marker]] = {}
    partial = store is None
    start = query.after or 0
    end = query.before if query.before is not None else math.inf
    if matching_notice_ids is not None:
        links = _selected_links(links, matching_notice_ids, cancel)
    whole_notice = (
        query.notification_id is not None and query.after is None and query.before is None
        and not query.camera_ids and not query.pipeline_names and not query.group_ids
    )
    requires_notice = (
        query.notification_id is not None
        or query.linked_only
        or matching_notice_ids is not None
        or not unrestricted
    )

    def recorded_camera(marker: Marker, link: Link) -> str | None:
        if not unrestricted:
            return link.get("camera_id")
        return marker.get("camera_id") or link.get("camera_id") or _legacy_camera(marker)

    if store and (links or not requires_notice):
        for pipeline, markers, ordered, saturated in store.capture_sources(query.pipeline_names):
            cancel()
            truncated = saturated and (not ordered or markers[0]["ts"] >= start)
            if unrestricted and truncated and query.notification_id is None:
                partial = True
            first, last = 0, len(markers)
            if ordered:
                first = bisect.bisect_left(markers, start, key=lambda marker: marker["ts"])
                last = bisect.bisect_left(markers, end, key=lambda marker: marker["ts"])
            for index in range(first, last):
                if index % 512 == 0:
                    cancel()
                item = markers[index]
                path = item["rel_path"]
                if requires_notice:
                    link = links.get(path)
                    if link is None or (
                        query.notification_id is not None
                        and link.get("notification_id") != query.notification_id
                    ):
                        continue
                ts = item["ts"]
                if item["metric_id"] != METRIC_STORE_IMAGE or not start <= ts < end:
                    continue
                if query.camera_ids:
                    camera = recorded_camera(item, links.get(path, {}))
                    if (camera or inferred_cameras.get(pipeline)) not in query.camera_ids:
                        continue
                # Restricted viewers cannot observe saturation of another camera.
                if not whole_notice:
                    partial = partial or truncated
                if path not in rows or (ts, pipeline) > rows[path][:2]:
                    rows[path] = ts, pipeline, item

    if whole_notice:
        # Only a whole-notice view can compare all accessible references to the
        # index. Missing markers do not imply that the original files are gone.
        partial = partial or len(rows) < len(links)

    def position(path: str):
        _, pipeline, marker = rows[path]
        link = links.get(path, {})
        camera = recorded_camera(marker, link)
        point = marker.get("world") if unrestricted else None
        if not point and camera == link.get("camera_id"):
            point = link.get("world")
            if not point and "trail" in link and 0 <= marker["ts"] < 1e12:
                point = link["trail"].get(int(marker["ts"] * 1000))
        inferred = not camera and pipeline in inferred_cameras
        return camera or inferred_cameras.get(pipeline), inferred, (point if allow_world else None)

    def event(path: str):
        _, pipeline, marker = rows[path]
        return _event_key(path, pipeline, marker, links.get(path, {}))

    def group(path: str, kind: str):
        if kind == "c":
            return _camera_key(*position(path)[:2])
        if kind == "s":
            camera, inferred, point = position(path)
            return _space_key(point, camera, inferred)
        return event(path)

    if query.group_ids:
        kinds = {"c" if g[0] == "c" else "s" if g[0] in "sw" else "e" for g in query.group_ids}
        accepted: dict[GroupKey, bool] = {}

        def matches(path):
            for kind in kinds:
                key = group(path, kind)
                if key not in accepted:
                    accepted[key] = _group_id(key) in query.group_ids
                if accepted[key]:
                    return True
            return False

        for index, path in enumerate(tuple(rows)):
            if index % 512 == 0:
                cancel()
            if not matches(path):
                del rows[path]

    def capture(path: str):
        _, pipeline, marker = rows[path]
        link = links.get(path, {})
        camera, inferred, point = position(path)
        return {
            **marker,
            "pipeline_name": pipeline,
            "camera_id": camera,
            "camera_inferred": inferred,
            "world": point,
            "notification_id": link.get("notification_id"),
            "camera_name": link.get("camera_name") if camera == link.get("camera_id") else None,
            "group_id": _group_id(event(path)),
        }

    earliest = min((value[0] for value in rows.values()), default=None)
    response = {
        "markers": [],
        "groups": [],
        "bins": [],
        "total": len(rows),
        "group_count": 0,
        "matched_notifications": matching_notice_ids is not None,
        "partial": partial,
        "earliest_ts": earliest,
        "next_cursor": None,
    }
    if query.mode == "bins":
        bins = [0] * query.bins
        base = query.after if query.after is not None else (earliest or 0)
        if query.before is None:
            # An unbounded notification includes its last sample in the final bin.
            end = max((row[0] for row in rows.values()), default=base)
            if end == base:
                end = base + 1
        edges = [base + (end - base) * i / query.bins for i in range(1, query.bins)]
        for i, (ts, _, _) in enumerate(rows.values()):
            if i % 512 == 0:
                cancel()
            bins[bisect.bisect_right(edges, ts)] += 1
        response["bins"] = bins
        response["group_count"] = sum(bool(n) for n in bins)
        return response

    cancel()
    candidates = ((row[0], path) for path, row in rows.items())
    if query.mode == "items":
        if query.cursor is not None:
            candidates = (key for key in candidates if key < query.cursor)
        page = heapq.nlargest(query.limit + 1, candidates)
        response["markers"] = [capture(path) for _, path in page[: query.limit]]
        if len(page) > query.limit:
            response["next_cursor"] = _cursor(page[query.limit - 1])
        return response

    keys = sorted(candidates, reverse=True)
    kind = {"groups": "e", "spatial": "s", "cameras": "c"}[query.mode]
    counts: dict[GroupKey, int] = {}
    samples: dict[GroupKey, list[str]] = {}
    last_key = None
    more = False
    for index, key in enumerate(keys):
        if index % 512 == 0:
            cancel()
        path = key[1]
        identifier = group(path, kind)
        if identifier not in counts and (query.cursor is None or key < query.cursor):
            if len(samples) < query.limit:
                samples[identifier] = []
                last_key = key
            else:
                more = True
        counts[identifier] = counts.get(identifier, 0) + 1
        if identifier in samples and len(samples[identifier]) < 4:
            samples[identifier].append(path)
    response["groups"] = [
        {
            "id": _group_id(identifier),
            "count": counts[identifier],
            "markers": [capture(path) for path in paths],
        }
        for identifier, paths in samples.items()
    ]
    response["group_count"] = len(counts)
    if more and last_key:
        response["next_cursor"] = _cursor(last_key)
    return response
