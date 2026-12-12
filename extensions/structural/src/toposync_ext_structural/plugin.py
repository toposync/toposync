from __future__ import annotations

from fastapi import FastAPI

from toposync.extensions import BaseExtension
from toposync.runtime.composition_files import register_package_element
from toposync.runtime.event_bus import EventBus
from toposync.runtime.services import ServiceRegistry


class StructuralExtension(BaseExtension):
    def __init__(self) -> None:
        super().__init__(package="toposync_ext_structural")

    async def setup(self, app: FastAPI, *, bus: EventBus, services: ServiceRegistry) -> None:
        owner = self.manifest().id
        for kind in ("wall", "boundary", "area", "pool"):
            register_package_element(services, owner=owner, element_type=f"{owner}.{kind}")
