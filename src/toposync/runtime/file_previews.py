"""Bounded, transient thumbnails of user files. The route owns access checks and serialization."""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from io import BytesIO
import os
from pathlib import Path
import stat
from typing import Callable

MAX_SOURCE_BYTES = 12 * 1024 * 1024
MAX_SOURCE_PIXELS = 16_777_216
MAX_EDGE = 384
MAX_CACHE_BYTES = 4 * 1024 * 1024
MAX_ENTRIES = 256
_FORMATS = {".jpeg": "JPEG", ".jpg": "JPEG", ".png": "PNG", ".webp": "WEBP"}
Revision = tuple[int, int, int, int, int]


class PreviewTooLarge(ValueError):
    pass


class UnsupportedPreview(ValueError):
    pass


def _revision(info: os.stat_result) -> Revision:
    if not stat.S_ISREG(info.st_mode):
        raise FileNotFoundError
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


@dataclass(frozen=True, slots=True)
class Preview:
    revision: Revision
    content: bytes
    media_type: str

    def current(self, path: Path) -> bool:
        return self.revision == _revision(path.stat(follow_symlinks=False))


def _encode(source: bytes, source_format: str) -> tuple[bytes, str]:
    from PIL import Image, ImageOps, features

    webp = features.check("webp")
    if source_format == "WEBP" and not webp:
        raise UnsupportedPreview
    try:
        with Image.open(BytesIO(source), formats=(source_format,)) as image:
            if image.width * image.height > MAX_SOURCE_PIXELS:
                raise PreviewTooLarge
            if getattr(image, "n_frames", 1) != 1:
                raise UnsupportedPreview
            # The square bound allows orientation to be corrected on the smaller raster.
            image.thumbnail((MAX_EDGE, MAX_EDGE), Image.Resampling.LANCZOS)
            image = ImageOps.exif_transpose(image)
            alpha = "A" in image.getbands() or "transparency" in image.info
            image = image.convert("RGBA" if alpha else "RGB")
            image.info.clear()
        output = BytesIO()
        if webp:
            image.save(output, "WEBP", quality=72, method=2)
            return output.getvalue(), "image/webp"
        if alpha:
            background = Image.new("RGB", image.size, "white")
            background.paste(image, mask=image.getchannel("A"))
            image = background
        image.save(output, "JPEG", quality=74)
        return output.getvalue(), "image/jpeg"
    except (PreviewTooLarge, Image.DecompressionBombError) as exc:
        raise PreviewTooLarge from exc
    except (OSError, ValueError, SyntaxError, KeyError) as exc:
        raise UnsupportedPreview from exc


class FilePreviews:
    """One serialized worker per app. Cache hits and misses both require a fresh file revision."""

    def __init__(self) -> None:
        self._cache: OrderedDict[Path, Preview] = OrderedDict()
        self._bytes = 0

    def read(self, path: Path, cancel: Callable[[], None]) -> Preview:
        source_format = _FORMATS.get(path.suffix.lower())
        if not source_format:
            raise UnsupportedPreview
        info = path.stat(follow_symlinks=False)
        revision = _revision(info)
        cached = self._cache.get(path)
        if cached:
            if cached.revision == revision:
                self._cache.move_to_end(path)
                return cached
            del self._cache[path]
            self._bytes -= len(cached.content)

        if info.st_size > MAX_SOURCE_BYTES:
            raise PreviewTooLarge
        with path.open("rb") as file:
            if revision != _revision(os.fstat(file.fileno())):
                raise FileNotFoundError
            source = file.read(info.st_size + 1)
            if len(source) != info.st_size or revision != _revision(os.fstat(file.fileno())):
                raise FileNotFoundError
        cancel()
        content, media_type = _encode(source, source_format)
        preview = Preview(revision, content, media_type)
        if not preview.current(path):
            raise FileNotFoundError
        if len(content) <= MAX_CACHE_BYTES:
            while len(self._cache) >= MAX_ENTRIES or self._bytes + len(content) > MAX_CACHE_BYTES:
                _, oldest = self._cache.popitem(last=False)
                self._bytes -= len(oldest.content)
            self._cache[path] = preview
            self._bytes += len(content)
        return preview
