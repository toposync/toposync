"""Persistence boundary for streaming settings. Never call a runtime under the file lock."""

import os
from collections.abc import Callable
from typing import Any

from fastapi import HTTPException
from pydantic import ValidationError

from toposync.runtime.config_store import AppConfig, ConfigRevisionConflictError, ConfigStore

from ..streaming.ffmpeg_binary import ffmpeg_available
from ..streaming.mediamtx_binary import find_installed_mediamtx_binary
from ..streaming.platform import detect_mediamtx_platform
from .models import (
    EXTENSION_ID,
    StreamingExtensionSettings,
    Transmission,
    parse_streaming_settings,
)


def _stored(raw: Any) -> StreamingExtensionSettings:
    try:
        return parse_streaming_settings(raw)
    except ValidationError:
        raise HTTPException(status_code=503, detail="Invalid stored streaming settings") from None


def settings_in(snapshot: AppConfig) -> StreamingExtensionSettings:
    return _stored(snapshot.settings.extensions.get(EXTENSION_ID))


async def load_settings(store: ConfigStore) -> StreamingExtensionSettings:
    return settings_in(await store.get_config())


def _can_start_on_first_run() -> bool:
    """Do not download executables or start a processing server on first run."""
    if str(os.getenv("TOPOSYNC_ROLE") or "").strip().lower() == "processing":
        return False
    try:
        engine = find_installed_mediamtx_binary(platform=detect_mediamtx_platform())
        return engine is not None and os.access(engine, os.X_OK) and ffmpeg_available()
    except (OSError, RuntimeError):
        return False


async def ensure_streaming_settings_defaults(store: ConfigStore) -> dict[str, Any]:
    snapshot = await store.get_config()
    raw = snapshot.settings.extensions.get(EXTENSION_ID)
    settings = _stored(raw)
    if raw is None and snapshot.profile_generation >= 1 and _can_start_on_first_run():
        settings.engine.enabled = True
    normalized = settings.model_dump(mode="json")
    if raw == normalized:
        return normalized
    return await store.update_extension_settings(
        EXTENSION_ID, lambda _: normalized, expected_config=snapshot,
    )


def validated_settings(values: dict[str, Any]) -> StreamingExtensionSettings:
    try:
        return StreamingExtensionSettings.model_validate(values)
    except ValidationError:
        raise HTTPException(status_code=422, detail="Invalid streaming settings") from None


async def _commit(
    store: ConfigStore,
    change: Callable[[StreamingExtensionSettings], StreamingExtensionSettings],
    *,
    expected: AppConfig | None = None,
) -> StreamingExtensionSettings:
    def update(raw: dict[str, Any]) -> dict[str, Any]:
        current = _stored(raw)
        candidate = change(current)
        return candidate.model_dump(mode="json")

    try:
        saved = await store.update_extension_settings(EXTENSION_ID, update, expected_config=expected)
    except ConfigRevisionConflictError:
        raise HTTPException(status_code=409, detail="Configuration changed. Reload before saving.") from None
    return _stored(saved)


async def save_validated(
    store: ConfigStore, settings: StreamingExtensionSettings, *, expected: AppConfig
) -> StreamingExtensionSettings:
    """A candidate depending on cameras, pipelines or hosts must still be current."""
    return await _commit(store, lambda _: settings, expected=expected)


async def set_enabled(
    store: ConfigStore, enabled: bool, *, sidecar: bool = False
) -> StreamingExtensionSettings:
    def change(current: StreamingExtensionSettings) -> StreamingExtensionSettings:
        target = current.engine.mse_sidecar if sidecar else current.engine
        target.enabled = enabled
        return current

    return await _commit(store, change)


def find_transmission(settings: StreamingExtensionSettings, transmission_id: str) -> Transmission:
    for item in settings.transmissions:
        if item.id == transmission_id:
            return item
    raise HTTPException(status_code=404, detail="Transmission not found")


async def change_transmission(
    store: ConfigStore,
    *,
    previous: Transmission | None = None,
    replacement: Transmission | None = None,
    expected: AppConfig | None = None,
) -> StreamingExtensionSettings:
    """Change one item and preserve unrelated edits. A stale target cannot be resurrected."""
    def change(current: StreamingExtensionSettings) -> StreamingExtensionSettings:
        items = list(current.transmissions)
        position = 0
        if previous is not None:
            existing = find_transmission(current, previous.id)
            if existing != previous:
                raise HTTPException(status_code=409, detail="Transmission changed. Reload before saving.")
            position = items.index(existing)
            items.pop(position)
        if replacement is not None:
            if any(
                item.host_server_id == replacement.host_server_id and item.path == replacement.path
                for item in items
            ):
                raise HTTPException(status_code=409, detail="Transmission path already in use on this host")
            items.insert(position, replacement)
        return validated_settings({**current.model_dump(mode="python"), "transmissions": items})

    return await _commit(store, change, expected=expected)
