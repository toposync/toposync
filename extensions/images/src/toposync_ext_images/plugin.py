from __future__ import annotations

from fastapi import FastAPI

from toposync.extensions import BaseExtension
from toposync.runtime.composition_files import ElementFiles, package_file, register_package_element
from toposync.runtime.event_bus import EventBus
from toposync.runtime.services import ServiceRegistry


async def image_files(props, read):
    path = package_file(props.get("dir"), props.get("file"))
    return ElementFiles(optional=frozenset({path}))


class ImagesExtension(BaseExtension):
    def __init__(self) -> None:
        super().__init__(package="toposync_ext_images")

    async def setup(self, app: FastAPI, *, bus: EventBus, services: ServiceRegistry) -> None:  # noqa: ARG002
        register_package_element(
            services, owner=self.manifest().id, element_type="com.toposync.images.image", resolve=image_files,
        )

