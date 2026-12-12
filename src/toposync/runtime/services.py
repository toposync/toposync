from __future__ import annotations

import inspect
from typing import Any, Awaitable, Callable


Service = Callable[..., Awaitable[Any] | Any]


async def _call(service: Service, **kwargs: Any) -> Any:
    value = service(**kwargs)
    if inspect.isawaitable(value):
        return await value
    return value


class ServiceRegistry:
    def __init__(self) -> None:
        self._services: dict[str, Service] = {}

    def register(self, service_id: str, service: Service) -> None:
        self._services[service_id] = service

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
