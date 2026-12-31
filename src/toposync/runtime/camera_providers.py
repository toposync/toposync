"""Versioned, in-process camera provider contract shared by independent extensions."""
from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from typing import Any

from .registrations import collecting
from .services import ServiceRegistry

_PREFIX = "cameras.providers.v1."
_PROVIDER_ID = re.compile(r"[a-zA-Z0-9_-]+(?:\.[a-zA-Z0-9_-]+)*")
_OPERATIONS = ("read_signal", "subscribe_objects", "recording_reference", "validate_binding")
Callback = Callable[..., Awaitable[Any]]


class CameraProviderUnavailable(RuntimeError):
    """The requested provider or capability is not installed."""


def _service_id(provider_id: str) -> str:
    if not isinstance(provider_id, str) or not _PROVIDER_ID.fullmatch(provider_id):
        raise CameraProviderUnavailable("Invalid camera provider identifier")
    return _PREFIX + provider_id


def register_camera_provider(
    services: ServiceRegistry,
    *,
    provider_id: str,
    read_signal: Callback | None = None,
    subscribe_objects: Callback | None = None,
    recording_reference: Callback | None = None,
    validate_binding: Callback | None = None,
) -> None:
    batch = collecting()
    if batch is not None and batch.owner != provider_id:
        raise ValueError("A camera provider must belong to the registering extension")
    service_id = _service_id(provider_id)
    if services.has(service_id):
        raise ValueError("Camera provider already registered")
    operations = {
        "read_signal": read_signal,
        "subscribe_objects": subscribe_objects,
        "recording_reference": recording_reference,
        "validate_binding": validate_binding,
    }
    capabilities = tuple(name for name, callback in operations.items()
                         if callback is not None and name != "validate_binding")
    if not capabilities or any(value is not None and not callable(value) for value in operations.values()):
        raise ValueError("Invalid camera provider capabilities")

    async def dispatch(*, operation: str, **kwargs: Any) -> Any:
        if operation == "capabilities":
            return capabilities
        callback = operations.get(operation)
        if callback is None:
            raise CameraProviderUnavailable("Camera provider capability unavailable")
        return await callback(**kwargs)

    services.register(service_id, dispatch)


async def call_camera_provider(
    services: ServiceRegistry, provider_id: str, operation: str, **kwargs: Any,
) -> Any:
    service_id = _service_id(provider_id)
    if operation not in _OPERATIONS or not services.has(service_id):
        raise CameraProviderUnavailable("Camera provider or capability unavailable")
    return await services.call(service_id, operation=operation, **kwargs)


async def camera_provider_capabilities(services: ServiceRegistry, provider_id: str) -> tuple[str, ...]:
    service_id = _service_id(provider_id)
    if not services.has(service_id):
        return ()
    return await services.call(service_id, operation="capabilities")
