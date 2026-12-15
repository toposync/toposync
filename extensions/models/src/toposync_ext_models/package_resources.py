"""Read local glTF 2.0 dependencies without loading a scene or opening any URI."""

from __future__ import annotations

import base64
import json
import math
import re
import struct
import unicodedata
from urllib.parse import unquote

_MAX_BYTES = 64 * 1024 * 1024
_MAX_RESOURCES = 4094  # The package also needs its manifest and the entry file.
_INVALID = "invalid_model_resources"
_BUFFER_TYPES = {"application/octet-stream", "application/gltf-buffer"}
_IMAGE_TYPES = {"image/png", "image/jpeg", "image/webp"}
_UNSAFE_NAME = re.compile(r'[\x00-\x1f\x7f-\x9f/\\%:<>|"*?#]')
_DEVICE = re.compile(r"con|prn|aux|nul|conin\$|conout\$|(?:com|lpt)[1-9¹²³]")
_BASE64 = re.compile(r"[a-zA-Z0-9+/]+={0,2}")
_INVALID_DATA = re.compile(r"[^\x21-\x7e]|[?#]|%(?![a-fA-F0-9]{2})")


def _require(condition: bool) -> None:
    if not condition:
        raise ValueError(_INVALID)


def _name_key(name: str) -> str:
    _require(isinstance(name, str) and 0 < len(name) <= 255 and len(name.encode("utf-8")) <= 255)
    _require(name.strip() == name and not name.startswith(".") and not name.endswith("."))
    _require(_UNSAFE_NAME.search(name) is None)
    key = unicodedata.normalize("NFC", name).lower()
    _require(key != "generation.json" and not _DEVICE.fullmatch(key.partition(".")[0].rstrip()))
    return key


def _embedded_length(uri: str, media_types: set[str]) -> int:
    # Check the encoding without copying or decoding a potentially large texture.
    separator = uri.find(",", 5, 64)
    _require(5 < separator < len(uri) - 1)
    header = uri[5:separator].lower()
    _require(header.removesuffix(";base64") in media_types)
    start = separator + 1
    length = len(uri) - start
    if not header.endswith(";base64"):
        _require(_INVALID_DATA.search(uri, start) is None)
        return length - 2 * uri.count("%", start)
    _require(length % 4 == 0 and _BASE64.fullmatch(uri, start) is not None)
    tail = base64.b64decode(uri[-4:], validate=True)
    _require(base64.b64encode(tail).decode("ascii") == uri[-4:])
    return (length // 4 - 1) * 3 + len(tail)


def _split_glb(data: bytes) -> tuple[bytes, memoryview | None]:
    _require(len(data) >= 20)
    magic, version, size, json_size, kind = struct.unpack_from("<4sIII4s", data)
    _require(magic == b"glTF" and version == 2 and size == len(data))
    end = 20 + json_size
    _require(kind == b"JSON" and json_size % 4 == 0 and end <= size)
    if end == size:
        return data[20:end], None
    _require(end + 8 <= size)
    binary_size, kind = struct.unpack_from("<I4s", data, end)
    _require(kind == b"BIN\0" and binary_size % 4 == 0 and end + 8 + binary_size == size)
    return data[20:end], memoryview(data)[end + 8 :]


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    _require(len(result) == len(pairs))
    return result


def _finite_number(token: str) -> float | int:
    value = float(token)
    _require(math.isfinite(value))
    # JSON permits an integral byte count to be expressed as 4.0 or 4e0.
    return int(value) if value.is_integer() and 0 <= value <= _MAX_BYTES else value


def _read_json(data: bytes) -> dict:
    try:
        document = json.loads(
            data.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_finite_number,
            parse_float=_finite_number,
        )
    except (ValueError, RecursionError):
        raise ValueError(_INVALID) from None
    _require(isinstance(document, dict))
    asset = document.get("asset")
    _require(
        isinstance(asset, dict)
        and asset.get("version") == "2.0"
        and asset.get("minVersion", "2.0") == "2.0"
    )
    return document


def _validate_image_view(image: dict, views: list, buffers: list) -> None:
    index = image["bufferView"]
    _require("uri" not in image and type(index) is int and 0 <= index < len(views))
    view = views[index]
    _require(
        isinstance(view, dict)
        and isinstance(image.get("mimeType"), str)
        and image["mimeType"] in _IMAGE_TYPES
    )
    source = view.get("buffer")
    _require(type(source) is int and 0 <= source < len(buffers))
    offset, size = view.get("byteOffset", 0), view.get("byteLength")
    _require(type(offset) is int and offset >= 0 and type(size) is int and size > 0)
    _require(offset + size <= buffers[source]["byteLength"])


def model_resource_sizes(filename: str, data: bytes) -> dict[str, int]:
    """Map each exact local name to its minimum byte count, buffers before images."""
    try:
        entry_key = _name_key(filename)
        _require(isinstance(data, bytes) and len(data) <= _MAX_BYTES)
        _require(entry_key.endswith((".gltf", ".glb")))
        text, binary = _split_glb(data) if entry_key.endswith(".glb") else (data, None)
        document = _read_json(text)
        buffers = document.get("buffers", [])
        images = document.get("images", [])
        views = document.get("bufferViews", [])
        _require(isinstance(buffers, list) and isinstance(images, list) and isinstance(views, list))

        # Preserve original names. Normalization is only for spotting collisions
        # when the package moves to a different filesystem.
        names: dict[str, str] = {}
        sizes: dict[str, int] = {}

        def include(uri: str, media_types: set[str], minimum_bytes: int) -> None:
            _require(isinstance(uri, str))
            if uri[:5].lower() == "data:":
                _require(_embedded_length(uri, media_types) >= minimum_bytes)
                return
            _require(len(uri) <= 2 + 3 * 255)  # Optional ./ and one escape per byte.
            name = unquote(uri.removeprefix("./"), errors="strict")
            key = _name_key(name)
            _require(key != entry_key)
            previous = names.setdefault(key, name)
            _require(previous == name and len(names) <= _MAX_RESOURCES)
            sizes[name] = max(minimum_bytes, sizes.get(name, 0))

        for index, buffer in enumerate(buffers):
            _require(isinstance(buffer, dict))
            size = buffer.get("byteLength")
            _require(type(size) is int and 0 < size <= _MAX_BYTES)
            if index == 0 and binary is not None:
                _require(
                    "uri" not in buffer
                    and size <= len(binary) <= size + 3
                    and not any(binary[size:])
                )
            else:
                include(buffer.get("uri"), _BUFFER_TYPES, size)
        _require(binary is None or len(buffers) > 0)

        for image in images:
            _require(isinstance(image, dict))
            if "bufferView" in image:
                _validate_image_view(image, views, buffers)
            else:
                include(image.get("uri"), _IMAGE_TYPES, 1)
        return sizes
    except UnicodeError:
        raise ValueError(_INVALID) from None
