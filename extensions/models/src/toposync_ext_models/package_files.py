from __future__ import annotations

import asyncio
from typing import Any

from toposync.runtime.composition_files import ElementFiles, ReadPackageFile, package_file

from .package_resources import model_resource_sizes


async def model_files(props: dict[str, Any], read: ReadPackageFile) -> ElementFiles:
    directory, model = props.get("dir"), props.get("model")
    entry = package_file(directory, model)
    data = await read(entry)
    if data is None:
        return ElementFiles(required=frozenset({entry}))

    # The document is authoritative, even for old elements without a resources field.
    resources = await asyncio.to_thread(model_resource_sizes, model, data)
    if "resources" in props:
        declared = props["resources"]
        if (
            not isinstance(declared, list)
            or not all(isinstance(name, str) for name in declared)
            or len(declared) != len(resources)
            or set(declared) != set(resources)
        ):
            raise ValueError("model_resources_changed")
    required = {entry}
    for name, minimum_size in resources.items():
        path = package_file(directory, name)
        payload = await read(path)
        if payload is not None and len(payload) < minimum_size:
            raise ValueError("model_resource_incomplete")
        required.add(path)
    optional = set()
    preview = props.get("preview")
    if preview is not None and preview != "":
        path = package_file(directory, preview)
        if path.casefold() in {name.casefold() for name in required}:
            raise ValueError("model_preview_collision")
        optional.add(path)
    return ElementFiles(required=frozenset(required), optional=frozenset(optional))
