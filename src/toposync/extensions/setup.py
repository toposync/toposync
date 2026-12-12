"""Publish only the contributions of a successful extension setup."""

from __future__ import annotations

import logging
from collections import ChainMap
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from copy import copy
from typing import Any

from fastapi import APIRouter, FastAPI
from starlette.datastructures import State

from toposync.runtime.registrations import RegistrationBatch

from .base import (
    _SHUTDOWN_CALLBACKS_STATE_KEY,
    register_extension_shutdown_callback,
    run_extension_shutdown_callbacks,
)

logger = logging.getLogger(__name__)


def _route_keys(router: APIRouter) -> set[tuple[str, str]]:
    return {
        (route.path, verb)
        for route in router.routes
        if hasattr(route, "path")
        for verb in getattr(route, "methods", None) or ("websocket",)
    }


@asynccontextmanager
async def extension_setup(
    host: FastAPI, owner: str, *, retention: bool = False,
) -> AsyncIterator[FastAPI]:
    """Stage state assignments and routes without replacing shared host objects.

    Extensions retain the host services they read. Mutations *inside* existing
    objects and external effects need an explicit shutdown callback.
    """
    local: dict[str, Any] = {_SHUTDOWN_CALLBACKS_STATE_KEY: []}
    staged = copy(host)
    staged.state = State(ChainMap(local, host.state._state))
    # Build real routes once, with the live application providing overrides.
    # Their handlers must keep working after the setup scope is discarded.
    staged.router = APIRouter(dependency_overrides_provider=host)
    staged.exception_handlers = dict(host.exception_handlers)
    staged.user_middleware = list(host.user_middleware)
    staged.dependency_overrides = dict(host.dependency_overrides)
    batch = RegistrationBatch(owner)
    with batch.collect():
        try:
            yield staged
            batch.validate()
            if any(hasattr(host.state, key) for key in local if key != _SHUTDOWN_CALLBACKS_STATE_KEY):
                raise ValueError("Extension state name already registered")
            if retention and (staged.routes or batch.proposals or batch.additions):
                raise ValueError("Retention cannot activate an extension")
            if (
                staged.exception_handlers != host.exception_handlers
                or staged.user_middleware != host.user_middleware
                or staged.dependency_overrides != host.dependency_overrides
                or staged.router.on_startup
                or staged.router.on_shutdown
            ):
                raise ValueError("Extension setup cannot replace application-wide handlers")
            if _route_keys(host.router) & _route_keys(staged.router):
                raise ValueError("Extension route already registered")
            callbacks = local[_SHUTDOWN_CALLBACKS_STATE_KEY]
            if not isinstance(callbacks, list) or not all(callable(item) for item in callbacks):
                raise ValueError("Invalid extension shutdown callbacks")
            # Validation is complete. No await or extension code between these writes.
            batch.publish()
            if staged.routes:
                host.router.routes.extend(staged.routes)
                host.openapi_schema = None
            del local[_SHUTDOWN_CALLBACKS_STATE_KEY]
            for key, value in local.items():
                setattr(host.state, key, value)
            for callback in callbacks:
                register_extension_shutdown_callback(host, callback)
            # Long-lived plugin closures must follow future host state changes.
            staged.state = host.state
            staged.router = host.router
        except BaseException:
            for cleanup in reversed(batch.cleanup):
                try:
                    await cleanup()
                except Exception as error:
                    logger.warning("Registration cleanup failed for %s (%s)", owner, type(error).__name__)
            await run_extension_shutdown_callbacks(staged)
            raise
