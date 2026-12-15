"""Authenticated discovery and the operation boundary for agent service accounts."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from hashlib import sha256
from importlib.resources import files
import json
import unicodedata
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


def _policies(package: str) -> dict[str, tuple[str, ...]]:
    """Explicit method/path pairs keep new routes closed until their owner classifies them."""
    if not package:
        return {}
    try:
        path = files(package).joinpath("agent_routes.json")
        if not path.is_file():
            return {}
        groups = json.loads(path.read_text(encoding="utf-8"))
        policies = {}
        for key, routes in groups.items():
            effect, *options = key.split()
            if effect not in {"read", "write", "action", "admin", "session", "internal"} or set(
                options
            ) - {"images", "sensitive"}:
                raise ValueError(key)
            if not isinstance(routes, list):
                raise ValueError(key)
            for route in routes:
                if route in policies or not isinstance(route, str):
                    raise ValueError(route)
                policies[route] = (effect, *options)
        return policies
    except (AttributeError, TypeError, ValueError, ImportError, OSError):
        return {}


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
    policy: tuple[str, ...] = ()

    @property
    def required(self) -> tuple[str, ...]:
        if not self.policy:
            return ("pending",)
        effect, *extras = self.policy
        permission = {"write": "operate", "action": "operate", "admin": "full"}.get(effect, effect)
        return (permission, *extras)

    @property
    def required_action(self) -> str | None:
        if not isinstance(_original(self.route), APIRoute):
            return None
        return (self.route.openapi_extra or {}).get("x-toposync-action")

    def summary(self, *, modern: bool = False) -> dict[str, Any]:
        route = self.route
        return {
            "id": self.identifier,
            "method": self.method,
            "path": route.path_format,
            "extension": self.origin,
            "summary": getattr(route, "summary", None) or route.name.replace("_", " "),
            "access": self.required[-1 if self.required[0] == "read" else 0]
            if modern
            else self.access or "pending",
            "effect": self.policy[0] if self.policy else "pending",
            "requires": list(self.required),
            "detail_path": f"{CATALOG_PATH}/{self.identifier}",
        }


def build_catalog(app: FastAPI, core_routes: set[int]) -> dict[RouteKey, Operation]:
    """Index actual routes once, after all extension setup tasks have completed."""
    manager: ExtensionManager = app.state.extensions
    operations = {}
    policies = {None: _policies(__package__)}
    app.state.agent_elements = {}
    for record in manager.public_extensions():
        loaded = manager.get(record["id"])
        package = getattr(loaded.plugin, "package", "") if loaded else ""
        if not package:
            continue
        try:
            templates = files(package).joinpath("agent_elements.json")
            if templates.is_file():
                items = json.loads(templates.read_text(encoding="utf-8"))
                if isinstance(items, list) and items:
                    app.state.agent_elements[record["id"]] = items
        except (AttributeError, TypeError, ValueError, ImportError, OSError):
            continue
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
        if eligible and extension and origin not in policies:
            loaded = manager.get(extension.extension_id)
            policies[origin] = _policies(getattr(loaded.plugin, "package", "")) if loaded else {}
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
            policy = ()
            if eligible:
                policy = policies[origin].get(f"{method} {route.path}", ())
                if not policy and access:
                    policy = ("read",) if access == "read" else ("read", access)
            operations[id(candidate), index, method] = Operation(
                route, method, extension, access, origin, identifier, policy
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
    if "v2" in scopes:
        actions = [
            "extensions:list",
            "settings:read",
            "compositions:read",
            "files:read",
            "notifications:read",
            "notifications:stream",
            "devices:read",
            "pipelines:read",
            "pipelines:compile",
            "pipelines:runtime:read",
            "processing_servers:read",
        ]
        if "operate" in scopes:
            actions.extend(
                [
                    "compositions:write",
                    "compositions:manage",
                    "files:write",
                    "pipelines:write",
                    "pipelines:runtime:write",
                    "settings:write",
                    "occurrences:write",
                ]
            )
            for resource, verbs in {
                "camera": ["control", "configure"],
                "area": ["control", "edit"],
            }.items():
                for verb in verbs:
                    grants[(f"core:{resource}:{verb}", f"core:{resource}")] = ["*"]
            grants[("core:events:emit", "core:event")] = ["device.action_requested"]
            grants[("vision:identities:write", "core:global")] = ["*"]
        for action in actions:
            grants[(f"core:{action}", "core:global")] = ["*"]
        if "images" in scopes:
            for purpose in ["read", "player"] + (
                ["manual", "inspection"] if "operate" in scopes else []
            ):
                grants[(f"core:pipeline_results:{purpose}", "core:pipeline_result")] = ["*"]
    for operation in app.state.api_catalog.values():
        if "v2" in scopes:
            if not set(operation.required).issubset(scopes):
                continue
        elif operation.access not in scopes:
            continue
        if operation.extension:
            extensions.add(operation.extension.extension_id)
        elif operation.origin is None and operation.required_action:
            # Only core-owned routes can contribute global actions to a preset.
            grants[(operation.required_action, "core:global")] = ["*"]
    if "operate" in scopes and extensions:
        grants[("core:extension:settings:write", "core:extension")] = sorted(extensions)
    if "v2" in scopes:
        extensions.update(app.state.agent_elements)
    if extensions:
        grants[("core:extension:use", "core:extension")] = sorted(extensions)
    return grants


def _authorize_operation(request: Request, operation: Operation) -> None:
    auth: AuthRuntime = request.app.state.auth
    context = request_auth_context(request)
    principal = auth.require_authenticated(context)
    if not principal.is_agent and principal.role in {"owner", "admin"}:
        return  # Administrative inventory includes unclassified operations.
    if context.agent_scopes:
        missing = [scope for scope in operation.required if scope not in context.agent_scopes]
        if missing:
            raise HTTPException(403, {"code": "agent_permission_required", "requires": missing})
    elif not operation.access:
        raise HTTPException(403, "Operation not available")
    elif principal.is_agent:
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
    if request.method == "GET" or request_auth_context(request).agent_scopes:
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
                        request.state.agent_operation = operation.identifier
                        _authorize_operation(request, operation)
                        return
                    break
                break
    raise HTTPException(403, "Operation not available")


def _visible(request: Request) -> Iterator[Operation]:
    principal = request.app.state.auth.require_authenticated(request_auth_context(request))
    inventory = not principal.is_agent and principal.role in {"owner", "admin"}
    for operation in request.app.state.api_catalog.values():
        if (
            not inventory
            and not operation.access
            and not request_auth_context(request).agent_scopes
        ):
            continue
        try:
            _authorize_operation(request, operation)
        except HTTPException as error:
            if error.status_code != 403:
                raise
        else:
            yield operation


_TASKS = {
    "planta": "composition",
    "composicao": "composition",
    "espaco": "composition",
    "foto": "snapshot",
    "imagem": "image",
    "fluxo": "pipeline",
    "fluxos": "pipeline",
    "previa": "preview",
    "panoramica": "panorama",
    "notificacoes": "notifications",
    "historico": "history",
    "evento": "event",
    "eventos": "events",
    "silencioso": "silent",
    "silenciosos": "silent",
    "transmissao": "stream",
    "transmissoes": "transmissions",
    "salvar": "put",
    "listar": "get",
    "editar": "patch",
    "criar": "post",
    "apagar": "delete",
}


def _use_v2(request: Request) -> bool:
    context = request_auth_context(request)
    return bool(
        context.agent_scopes or (context.principal and context.principal.role in {"owner", "admin"})
    )


def _normalize(value: str) -> str:
    return "".join(
        c
        for c in unicodedata.normalize("NFKD", value.strip().casefold())
        if not unicodedata.combining(c)
    )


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
        term = _normalize(q)
        modern = _use_v2(request)
        items = []
        for operation in _visible(request):
            item = operation.summary(modern=modern)
            if method and method.upper() != item["method"]:
                continue
            if extension and extension != (item["extension"] or "core"):
                continue
            if (
                access
                and access != item["access"]
                and not (modern and access in operation.required)
            ):
                continue
            if term:
                haystack = _normalize(
                    " ".join(
                        str(item[key] or "")
                        for key in ("id", "method", "path", "summary", "extension", "effect")
                    )
                )
                if term not in haystack and not all(
                    _TASKS.get(word, word) in haystack for word in term.split()
                ):
                    continue
            items.append(item)
        items.sort(key=lambda item: (item["id"].casefold() != term, item["path"], item["method"]))
        end = offset + limit
        return {
            **(
                {"scopes": sorted(request_auth_context(request).agent_scopes - {"v2"})}
                if request_auth_context(request).agent_scopes
                else {}
            ),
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
            item = operation.summary(modern=_use_v2(request))
            route = operation.route
            item["example"] = {"method": operation.method, "path": route.path_format}
            item["verify"] = (
                "Read back the affected resource or follow the job ID. Check observed state before retrying."
            )
            if route.path in {"/api/composition", "/api/compositions/preview"}:
                item["geometry"] = {
                    "units": "metres",
                    "floor": "XZ",
                    "elevation": "Y",
                    "rotation": "radians",
                    "elements": app.state.agent_elements,
                    "installed_types": [
                        key.removeprefix("composition.package.files.")
                        for key in app.state.services.list_ids("composition.package.files.")
                    ],
                    "instructions": "Assign unique element ids. Preserve unknown props, other elements and meta.",
                }
                item["verify"] = (
                    "GET /api/composition again. Compare the ETag and the changed elements."
                )
                if operation.method == "POST":
                    item["example"]["body"] = {
                        "composition": "<edited GET /api/composition JSON>",
                        "revision": "<ETag including quotes>",
                        "view": "3d",
                    }
                    item["verify"] = (
                        "Review measurements, changes and affected mappings before saving. "
                        "In a fresh browser without cookies inject window.toposyncPreview = result.render "
                        "before navigating to base_url + result.render.page. Only allow same-origin GET, "
                        "adding the Bearer outside the page for /api/extensions, /extensions/ and authorized /files/. "
                        "Block redirects. Wait for main[data-preview] and svg or canvas, check data-missing-types "
                        "and capture a PNG after assets settle. Close the context."
                    )
                elif operation.method == "PUT":
                    item["example"].update(
                        headers={"If-Match": "<ETag including quotes>"},
                        body="<edited GET /api/composition JSON>",
                    )
            if operation.method == "WEBSOCKET":
                item["verify"] = (
                    "Use the signed WebSocket URL returned by the playback operation, never the kit token in a URL."
                )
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
                    contract = path[operation.method.lower()]
                    responses = contract["responses"]
                    sample = contract.get("x-toposync-example")
                    if sample is not None:
                        item["example"]["body"] = sample
                    if contract.get("x-toposync-verify"):
                        item["verify"] = contract["x-toposync-verify"]
                    if route.path == "/api/composition" and operation.method == "PUT":
                        contract.setdefault("parameters", []).append({
                            "in": "header", "name": "If-Match", "required": True,
                            "schema": {"type": "string"},
                            "description": "Quoted ETag from GET /api/composition",
                        })
                        responses["409"] = {"description": "Read the active composition and reapply your edits"}
                        responses["428"] = {"description": "Missing revision"}
                    responses.setdefault(
                        "401", {"description": "Missing, expired or revoked token"}
                    )
                    responses.setdefault("403", {"description": "Operation or resource denied"})
                item["schema"] = schema
            else:
                item["schema"] = None
            return item
        raise HTTPException(404, "Unknown operation")
