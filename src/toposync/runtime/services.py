from __future__ import annotations

import inspect
from typing import Any, Awaitable, Callable

from .registrations import RegistrationTable


Service = Callable[..., Awaitable[Any] | Any]


async def _call(service: Service, **kwargs: Any) -> Any:
    value = service(**kwargs)
    if inspect.isawaitable(value):
        return await value
    return value


class ServiceRegistry:
    def __init__(self) -> None:
        self._bindings = RegistrationTable[Service]()

    @property
    def revision(self) -> int:
        return self._bindings.revision

    @property
    def _services(self) -> dict[str, Service]:
        return self._bindings.visible

    def register(self, service_id: str, service: Service) -> None:
        if not isinstance(service_id, str) or not service_id.strip() or not callable(service):
            raise ValueError("A service requires a non-empty name and a callable")
        self._bindings.register(service_id, service)

    def has(self, service_id: str) -> bool:
        return service_id in self._services

    def list_ids(self, prefix: str = "") -> list[str]:
        return sorted(identifier for identifier in self._services if identifier.startswith(prefix))

    async def call(self, service_id: str, **kwargs: Any) -> Any:
        service = self._services.get(service_id)
        if service is None:
            raise KeyError(f"Unknown service: {service_id}")
        return await _call(service, **kwargs)


async def composition_evidence_current(services: ServiceRegistry | None, payload: dict) -> bool:
    """Validate the composition revision associated with a published observation."""
    if "composition_evidence" not in payload:
        return True
    evidence = payload["composition_evidence"]
    if not isinstance(evidence, dict) or services is None:
        return False
    identifier = evidence.get("validator")
    if not isinstance(identifier, str) or not identifier.startswith("composition_evidence.validate."):
        return False
    try:
        return await services.call(identifier, evidence=evidence) is True
    except Exception:
        # A missing or unavailable geometry provider cannot confirm the observation.
        return False
