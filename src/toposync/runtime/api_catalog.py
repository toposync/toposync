"""Authenticated discovery and the operation boundary for agent service accounts."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from hashlib import sha256
import re
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request, routing
from fastapi.openapi.utils import get_openapi
from fastapi.routing import APIRoute, APIWebSocketRoute
from starlette.routing import Match

from toposync.extensions.manager import ExtensionAuthRoute, ExtensionManager
from toposync.runtime.auth import (
    AGENT_ACTION,
    AGENT_RESOURCE,
    AuthRuntime,
    request_auth_context,
)

CATALOG_PATH = "/api/catalog"
AGENT_READ = {"x-toposync-agent": "read"}
RouteKey = tuple[int, int, str]


def _routes(candidate: Any) -> Iterator[Any]:
    """Keep inclusion prefixes and schema overrides on both flat and nested FastAPI routers."""
    contexts = getattr(routing, "iter_route_contexts", None)
    if contexts is None or isinstance(candidate, (APIRoute, APIWebSocketRoute)):
        yield candidate
    else:
        yield from contexts([candidate])


def _original(route: Any) -> Any:
    return getattr(route, "original_route", route)


@dataclass(frozen=True)
class Operation:
    # An APIRoute, APIWebSocketRoute or their effective FastAPI RouteContext.
    route: Any
    method: str
    extension: ExtensionAuthRoute | None
    access: str | None
    origin: str | None
    identifier: str

    @property
    def required_action(self) -> str | None:
        if not isinstance(_original(self.route), APIRoute):
            return None
        return (self.route.openapi_extra or {}).get("x-toposync-action")

    def summary(self) -> dict[str, Any]:
        route = self.route
        return {
            "id": self.identifier,
            "method": self.method,
            "path": route.path_format,
            "extension": self.origin,
            "summary": getattr(route, "summary", None) or route.name.replace("_", " "),
            "access": self.access or "pending",
            "detail_path": f"{CATALOG_PATH}/{self.identifier}",
        }


def build_catalog(app: FastAPI, core_routes: set[int]) -> dict[RouteKey, Operation]:
    """Index actual routes once, after all extension setup tasks have completed."""
    manager: ExtensionManager = app.state.extensions
    operations = {}
    identifiers: set[str] = set()
    entries = (
        (candidate, index, route)
        for candidate in app.routes
        for index, route in enumerate(_routes(candidate))
    )
    for candidate, index, route in entries:
        original = _original(route)
        if not isinstance(original, (APIRoute, APIWebSocketRoute)):
            continue
        core = id(candidate) in core_routes
        matches = {rule.extension_id: rule for rule in manager.matching_auth_routes(route.path)}
        extension = next(iter(matches.values())) if not core and len(matches) == 1 else None
        # The module can contradict prefix ownership but cannot confer it. Never
        # let discovery order decide which extension gets an ambiguous operation.
        origin = None if core else manager.catalog_origin(route.endpoint)
        if not core and not origin:
            origin = extension.extension_id if extension else "unregistered"
        eligible = (
            not matches
            if core
            else (
                extension is not None
                and extension.extension_id == origin
                and manager.is_ready(extension.extension_id)
            )
        )
        access = None
        if (
            isinstance(original, APIRoute)
            and route.methods == {"GET"}
            and route.include_in_schema
            and route.path.startswith("/api/")
            and eligible
        ):
            declared = (route.openapi_extra or {}).get("x-toposync-agent")
            if declared in ("read", "images", "sensitive"):
                access = declared

        methods = sorted(route.methods) if isinstance(original, APIRoute) else ["WEBSOCKET"]
        for method in methods:
            identifier = (
                route.unique_id if isinstance(original, APIRoute) and len(methods) == 1 else ""
            )
            if identifier in identifiers or not re.fullmatch(r"[a-zA-Z0-9_-]+", identifier):
                digest = sha256(f"{method} {route.path}".encode()).hexdigest()[:16]
                identifier = f"{method.lower()}_{digest}"
                suffix = 1
                while identifier in identifiers:
                    suffix += 1
                    identifier = f"{method.lower()}_{digest}_{suffix}"
            identifiers.add(identifier)
            operations[id(candidate), index, method] = Operation(
                route, method, extension, access, origin, identifier
            )
    return operations


def agent_grants(app: FastAPI, scopes: list[str]) -> dict[tuple[str, str], list[str]]:
    """Compile the preset into the same action/resource rules as a local user."""
    grants = {
        (AGENT_ACTION, AGENT_RESOURCE): scopes,
        # Per-resource checks also apply inside summaries and notification counts.
        ("core:camera:read", "core:camera"): ["*"],
        ("core:area:read", "core:area"): ["*"],
    }
    extensions = set()
    for operation in app.state.api_catalog.values():
        if operation.access not in scopes:
            continue
        if operation.extension:
            extensions.add(operation.extension.extension_id)
        elif operation.origin is None and operation.required_action:
            # Only core-owned routes can contribute global actions to a preset.
            grants[(operation.required_action, "core:global")] = ["*"]
    if extensions:
        grants[("core:extension:use", "core:extension")] = sorted(extensions)
    return grants


def _authorize_operation(request: Request, operation: Operation) -> None:
    auth: AuthRuntime = request.app.state.auth
    context = request_auth_context(request)
    principal = auth.require_authenticated(context)
    if not principal.is_agent and principal.role in {"owner", "admin"}:
        return  # Administrative inventory includes unclassified operations.
    if not operation.access:
        raise HTTPException(403, "Operation not available")
    if principal.is_agent:
        auth.authorize(
            context=context,
            action=AGENT_ACTION,
            resource_type=AGENT_RESOURCE,
            resource_selector=operation.access,
        )
    if operation.extension:
        extension = operation.extension
        auth.authorize(
            context=context,
            action=extension.action,
            resource_type=extension.resource_type,
            resource_selector=extension.extension_id,
        )
    if operation.required_action:
        auth.authorize(context=context, action=operation.required_action)


def authorize_agent_request(request: Request) -> None:
    # Follow the router's first full match, including shadowing and method checks.
    # Do not infer permission from a URL prefix, handler name or HTTP verb.
    if request.method == "GET":
        for candidate in request.app.routes:
            match, _ = candidate.matches(request.scope)
            if match == Match.FULL:
                for index, route in enumerate(_routes(candidate)):
                    if route is not candidate and route.matches(request.scope)[0] != Match.FULL:
                        continue
                    operation = request.app.state.api_catalog.get(
                        (id(candidate), index, request.method)
                    )
                    # Re-check identity if a router changed after the catalog was built.
                    if (
                        operation is not None
                        and _original(operation.route) is _original(route)
                        and operation.route.path == route.path
                    ):
                        _authorize_operation(request, operation)
                        return
                    break
                break
    raise HTTPException(403, "Operation not available")


def _visible(request: Request) -> Iterator[Operation]:
    principal = request.app.state.auth.require_authenticated(request_auth_context(request))
    inventory = not principal.is_agent and principal.role in {"owner", "admin"}
    for operation in request.app.state.api_catalog.values():
        if not inventory and not operation.access:
            continue
        try:
            _authorize_operation(request, operation)
        except HTTPException as error:
            if error.status_code != 403:
                raise
        else:
            yield operation


def install_catalog_routes(app: FastAPI) -> None:
    @app.get(
        CATALOG_PATH,
        openapi_extra=AGENT_READ,
        summary="Search the API catalog",
        description="Search by id, path, method, summary or extension. Follow detail_path for one contract.",
    )
    async def catalog(
        request: Request,
        q: str = Query("", max_length=200),
        method: str = Query("", max_length=16),
        extension: str = Query("", max_length=150),
        access: str = Query("", max_length=32),
        offset: int = Query(0, ge=0),
        limit: int = Query(20, ge=1, le=100),
    ) -> dict[str, Any]:
        term = q.casefold().strip()
        items = []
        for operation in _visible(request):
            item = operation.summary()
            if method and method.upper() != item["method"]:
                continue
            if extension and extension != (item["extension"] or "core"):
                continue
            if access and access != item["access"]:
                continue
            if term and not any(
                term in str(item[key] or "").casefold()
                for key in ("id", "method", "path", "summary", "extension")
            ):
                continue
            items.append(item)
        items.sort(key=lambda item: (item["id"].casefold() != term, item["path"], item["method"]))
        end = offset + limit
        return {
            "total": len(items),
            "offset": offset,
            "limit": limit,
            "next_offset": end if end < len(items) else None,
            "items": items[offset:end],
        }

    @app.get(
        CATALOG_PATH + "/{operation_id}",
        openapi_extra=AGENT_READ,
        summary="Get one operation and its OpenAPI schema",
    )
    async def operation_detail(request: Request, operation_id: str) -> dict[str, Any]:
        for operation in _visible(request):
            if operation.identifier != operation_id:
                continue
            item = operation.summary()
            route = operation.route
            if isinstance(_original(route), APIRoute) and route.include_in_schema:
                # Generate only this route. A global schema leaks unrelated components
                # and can be stale when extensions register during startup.
                schema = get_openapi(title=app.title, version=app.version, routes=[route])
                path = schema["paths"][route.path_format]
                schema["paths"][route.path_format] = {
                    operation.method.lower(): path[operation.method.lower()]
                }
                if request_auth_context(request).agent_token:
                    schema.setdefault("components", {})["securitySchemes"] = {
                        "agent": {"type": "http", "scheme": "bearer"}
                    }
                    schema["security"] = [{"agent": []}]
                    responses = path["get"]["responses"]
                    responses.setdefault(
                        "401", {"description": "Missing, expired or revoked token"}
                    )
                    responses.setdefault("403", {"description": "Operation or resource denied"})
                item["schema"] = schema
            else:
                item["schema"] = None
            return item
        raise HTTPException(404, "Unknown operation")
