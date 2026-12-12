"""Safe HTTP responses shared by the origin and processing server."""

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from toposync.runtime.config_store import (
    ConfigRevisionConflictError,
    ConfigUnavailableError,
    ConfigWriteError,
)


def install_config_error_handler(app: FastAPI) -> None:
    @app.exception_handler(ConfigUnavailableError)
    async def configuration_error(_request: Request, error: ConfigUnavailableError) -> JSONResponse:
        headers = {"Cache-Control": "private, no-store"}
        if isinstance(error, ConfigRevisionConflictError):
            status, code = 409, "config_revision_conflict"
        elif isinstance(error, ConfigWriteError):
            status, code = 503, "config_write_failed"
        else:
            status, code = 503, "config_unavailable"
            headers["X-Toposync-Configuration"] = "degraded"
        return JSONResponse(
            status_code=status, content={"detail": {"error": code}}, headers=headers
        )
