from __future__ import annotations

from fastapi import FastAPI

from toposync.extensions import BaseExtension
from toposync.runtime.composition_files import register_package_element
from toposync.runtime.event_bus import EventBus
from toposync.runtime.services import ServiceRegistry

from .generation import install_generation_routes


class ModelsExtension(BaseExtension):
    def __init__(self) -> None:
        super().__init__(package="toposync_ext_models")

    async def setup(self, app: FastAPI, *, bus: EventBus, services: ServiceRegistry) -> None:  # noqa: ARG002
        from .package_files import model_files

        register_package_element(
            services, owner=self.manifest().id, element_type="com.toposync.models.gltf", resolve=model_files,
        )
        install_generation_routes(app)

