"""Negotiate gzip only for compiled frontend assets, after routing and authorization."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import gzip
import hashlib
import os
from pathlib import Path
import threading

from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import FileResponse, Response
from starlette.staticfiles import NotModifiedResponse, StaticFiles
from starlette.types import Receive, Scope, Send

_CACHE_LIMIT = 16 * 1024 * 1024
_cache: OrderedDict[bytes, bytes] = OrderedDict()
_cache_size = 0
_cache_lock = threading.Lock()


def _eligible(path: str, size: int) -> bool:
    return 1024 <= size <= 8 * 1024 * 1024 and path.lower().endswith((".js", ".mjs", ".css"))


def _accepts_gzip(headers: Headers) -> bool:
    # Byte ranges refer to the original file. An explicit gzip;q=0 overrides a wildcard.
    if "range" in headers:
        return False
    qualities = {}
    for field in headers.getlist("accept-encoding"):
        for item in field.lower().split(","):
            coding, separator, parameter = item.partition(";")
            coding = coding.strip()
            if coding not in {"gzip", "identity", "*"}:
                continue
            quality = 1.0
            if separator:
                name, _, value = parameter.partition("=")
                try:
                    quality = float(value) if name.strip() == "q" else 0.0
                except ValueError:
                    quality = 0.0
            qualities[coding] = quality if 0 <= quality <= 1 else 0.0
    gzip_quality = qualities.get("gzip", qualities.get("*", 0))
    return gzip_quality > 0 and gzip_quality >= qualities.get("identity", 0)


def _compressed(data: bytes) -> bytes:
    # Called off the event loop. Cache only encoded bytes, never paths, requests or
    # access decisions. Content keys also cover extensions loaded from zip packages.
    global _cache_size
    key = hashlib.sha256(data).digest()
    with _cache_lock:
        if key in _cache:
            _cache.move_to_end(key)
            return _cache[key]
        encoded = gzip.compress(data, compresslevel=5, mtime=0)
        while _cache and (_cache_size + len(encoded) > _CACHE_LIMIT or len(_cache) >= 256):
            _cache_size -= len(_cache.popitem(last=False)[1])
        _cache[key] = encoded
        _cache_size += len(encoded)
        return encoded


class _GzipFileResponse(FileResponse):
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # Conditional requests have already returned a 304 before reaching this point.
        body = await asyncio.to_thread(lambda: _compressed(Path(self.path).read_bytes()))
        self.headers["content-length"] = str(len(body))
        await send({"type": "http.response.start", "status": self.status_code, "headers": self.raw_headers})
        await send({"type": "http.response.body", "body": b"" if scope["method"] == "HEAD" else body})


class FrontendFiles(StaticFiles):
    def file_response(
        self, full_path: str | os.PathLike[str], stat_result: os.stat_result, scope: Scope, status_code: int = 200,
    ) -> Response:
        if status_code != 200 or not _eligible(os.fspath(full_path), stat_result.st_size):
            return super().file_response(full_path, stat_result, scope, status_code)
        request = Headers(scope=scope)
        if not _accepts_gzip(request):
            response = super().file_response(full_path, stat_result, scope, status_code)
            response.headers.add_vary_header("Accept-Encoding")
            return response
        response = _GzipFileResponse(full_path, stat_result=stat_result)
        response.headers["content-encoding"] = "gzip"
        response.headers["vary"] = "Accept-Encoding"
        del response.headers["accept-ranges"]
        response.headers["etag"] = response.headers["etag"][:-1] + '-gzip"'
        if self.is_not_modified(response.headers, request):
            return NotModifiedResponse(response.headers)
        return response


async def extension_asset_response(request: Request, path: str, blob: bytes, media_type: str) -> Response:
    headers = {"Cache-Control": "no-store"}
    if _eligible(path, len(blob)):
        headers["Vary"] = "Accept-Encoding"
        if _accepts_gzip(request.headers):
            blob = await asyncio.to_thread(_compressed, blob)
            headers["Content-Encoding"] = "gzip"
    return Response(content=blob, media_type=media_type, headers=headers)
