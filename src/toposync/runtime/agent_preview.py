"""Read-only composition checks and field protection for delegated editing."""

from __future__ import annotations

import asyncio
import math
from pathlib import Path
import re
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, ConfigDict

from .auth import request_auth_context
from .composition_files import element_files
from .composition_packages import local_path, revision, sanitize
from .config_store import Composition

_MEDIA = re.compile(
    r"snapshot|thumbnail|panorama_url|image_(?:url|data|base64)|^image$|^frame$|stream_url|playback_url",
    re.I,
)
_MEDIA_VALUE = re.compile(
    r"^(?:data:(?:image|video)/|rtsps?://)|/api/(?:streams|cameras)/|/files/", re.I
)


async def preview_asset(request: Request, relative: Path) -> bool:
    """Allow the kit's pending uploads and assets declared by active element providers."""
    image = relative.suffix.lower() in {".jpg", ".jpeg", ".webp", ".png"}
    if len(relative.parts) != 2 or not (image or relative.suffix.lower() in {".gltf", ".bin"}):
        return False
    directory = relative.parts[0]
    if image and directory.startswith(f"kit-{request_auth_context(request).agent_id}-"):
        return True

    state = request.app.state
    root = state.config_store.paths.files_dir.resolve()
    target = f"files/{relative.as_posix()}"

    async def read_model(name: str) -> bytes | None:
        # Only the manifest in the requested directory is needed to resolve textures.
        path = Path(name)
        if path.parent != Path("files") / directory or path.suffix.lower() not in {".gltf", ".glb"}:
            return None
        model = local_path(root.parent, name)
        if model.is_file() and model.stat().st_size <= 64 * 1024 * 1024:
            return await asyncio.to_thread(model.read_bytes)
        return None

    active = await state.config_store.get_active_composition()
    for element in active.elements:
        try:
            files = await element_files(state.services, element.type, element.props, read_model)
        except (ValueError, OSError):
            continue
        if target in files.required or (image and target in files.optional):
            return True
    return False


def etag(composition: Composition) -> str:
    return f'"{revision(composition)}"'


def project(value: Any, scopes: frozenset[str], *, identifier: tuple[str, ...] = ()) -> Any:
    """Apply the same projection on reads and when checking a replacement."""
    if "sensitive" not in scopes:
        value = sanitize(value, identifier=identifier)
    if "images" in scopes:
        return value

    def without_media(item):
        if isinstance(item, dict):
            return {
                key: without_media(child) for key, child in item.items() if not _MEDIA.search(key)
            }
        if isinstance(item, list):
            return [without_media(child) for child in item]
        if isinstance(item, str) and _MEDIA_VALUE.search(item):
            return item if re.fullmatch(r"/files/[^/]+/[^/]+[.]glb", item, re.I) else ""
        return item

    return without_media(value)


def _restore(old, visible, proposed):
    if visible == proposed:
        return old
    if old == visible:
        return proposed
    if isinstance(old, dict) and isinstance(proposed, dict):
        merged = dict(proposed)
        for key, value in old.items():
            if key not in visible:
                merged[key] = value
            elif key in proposed:
                merged[key] = _restore(value, visible[key], proposed[key])
            elif visible[key] != value:
                raise HTTPException(403, "Protected field would be removed")
        return merged
    if isinstance(old, list) and isinstance(proposed, list):
        if all(isinstance(row, dict) and isinstance(row.get("id"), str) for row in old + proposed):
            previous = {row["id"]: (row, public) for row, public in zip(old, visible)}
            return [
                _restore(*previous[row["id"]], row) if row["id"] in previous else row
                for row in proposed
            ]
        if len(proposed) == len(old):
            return [_restore(*items) for items in zip(old, visible, proposed)]
    raise HTTPException(403, "Protected field would be overwritten")


def prepare_candidate(
    current: Composition, proposed: Composition, expected: str | None, scopes: frozenset[str]
) -> Composition:
    if not expected:
        raise HTTPException(428, "Use the ETag from GET /api/composition as If-Match")
    if current.id != proposed.id or expected != etag(current):
        raise HTTPException(
            409, "Active composition changed. Read it again and reapply your edits."
        )
    ids = [element.id for element in proposed.elements]
    if len(set(ids)) != len(ids) or not all(ids):
        raise HTTPException(422, "Each element needs a unique non-empty id")
    try:
        revision(proposed)  # rejects non-finite coordinates, including nested properties
    except ValueError as exc:
        raise HTTPException(422, "Coordinates must be finite") from exc
    if not scopes or "full" in scopes:
        if "meta" not in proposed.model_fields_set:
            return proposed.model_copy(update={"meta": current.meta})
        return proposed
    before = current.model_dump()
    candidate = proposed.model_dump()
    if "meta" not in proposed.model_fields_set:
        candidate["meta"] = project(before["meta"], scopes)
    if project(candidate, scopes) != candidate:
        raise HTTPException(403, "Cannot set protected fields")
    return Composition.model_validate(_restore(before, project(before, scopes), candidate))


class Preview(BaseModel):
    model_config = ConfigDict(extra="forbid")
    composition: Composition
    revision: str
    view: Literal["2d", "3d"] = "2d"


def _measure(props: dict) -> dict:
    def point(value):
        return (float(value["x"]), float(value["z"]))

    try:
        if "a" in props and "b" in props:
            result = {"length_m": math.dist(point(props["a"]), point(props["b"]))}
        elif isinstance(props.get("vertices"), list) and len(props["vertices"]) >= 3:
            points = list(map(point, props["vertices"]))
            area = sum(x * v - z * u for (x, z), (u, v) in zip(points, points[1:] + points[:1]))
            result = {"area_m2": abs(area) / 2}
        elif isinstance(props.get("size"), dict):
            scale = float(props.get("scale", 1))
            result = {f"size_{axis}_m": float(props["size"][axis]) * scale for axis in "xyz"}
        else:
            return {}
        if all(math.isfinite(value) for value in result.values()):
            return result
    except (KeyError, ValueError, OverflowError, TypeError):
        pass
    return {"warning": "Invalid geometry"}


def install_preview(app: FastAPI, require) -> None:
    app.state.composition_preview_checks = {}

    @app.post("/api/compositions/preview", summary="Measure and preview a candidate without saving")
    async def preview(request: Request, body: Preview) -> dict:
        require(request, action="core:compositions:read")
        context = request_auth_context(request)
        current = await app.state.config_store.get_active_composition()
        candidate = prepare_candidate(
            current, body.composition, body.revision, context.agent_scopes
        )
        previous = {e.id: e for e in current.elements}
        elements = {e.id: e for e in candidate.elements}
        return {
            "revision": etag(current),
            "added": sorted(elements.keys() - previous.keys()),
            "removed": sorted(previous.keys() - elements.keys()),
            "changed": sorted(
                key for key in previous.keys() & elements.keys() if previous[key] != elements[key]
            ),
            "measurements": {
                e.id: metrics for e in candidate.elements if (metrics := _measure(e.props))
            },
            "affected": {
                key: check(current, candidate)
                for key, check in app.state.composition_preview_checks.items()
            },
            "render": {
                "page": "/?agent-preview=1",
                "view": body.view,
                "composition": candidate.model_dump(),
            },
        }
