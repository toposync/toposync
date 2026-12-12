"""Portable file declarations supplied by the owner of each composition element type."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from .registrations import collecting
from .services import ServiceRegistry

ReadPackageFile = Callable[[str], Awaitable[bytes | None]]


@dataclass(frozen=True, slots=True)
class ElementFiles:
    required: frozenset[str] = field(default_factory=frozenset)
    optional: frozenset[str] = field(default_factory=frozenset)
    extensions: frozenset[str] = field(default_factory=frozenset)


FileResolver = Callable[[dict[str, Any], ReadPackageFile], Awaitable[ElementFiles]]


class MissingElementProvider(ValueError):
    """No active provider can resolve the element or an embedded element."""

    def __init__(self, extension_id: str | None = None):
        self.extension_id = extension_id
        super().__init__("missing_element_provider")


def package_file(directory: str, filename: str) -> str:
    """A user upload is addressed by a single directory and a single local name."""
    for part in (directory, filename):
        if (
            not isinstance(part, str) or not part or part != part.strip()
            or part in (".", "..") or any(c in part for c in ("/", "\\", "\x00", ":"))
        ):
            raise ValueError("invalid_element_file")
    return f"files/{directory}/{filename}"


def _service_name(element_type: str) -> str:
    return f"composition.package.files.{element_type}"


def register_package_element(
    services: ServiceRegistry,
    *,
    owner: str | None,
    element_type: str,
    resolve: FileResolver | None = None,
) -> None:
    """Register exactly one owner. Omitting the resolver declares a type with no files."""
    batch = collecting()
    if batch is not None and batch.owner != owner:
        raise ValueError("Element owner does not match the registering extension")
    if not element_type.strip() or (owner is not None and not owner.strip()):
        raise ValueError("Invalid package element registration")
    identifier = _service_name(element_type)
    if services.has(identifier):
        raise ValueError("Package element already registered")

    async def resolve_files(*, props: dict[str, Any], read: ReadPackageFile) -> ElementFiles:
        files = await resolve(props, read) if resolve else ElementFiles()
        if owner is None:
            return files
        return ElementFiles(files.required, files.optional, files.extensions | {owner})

    services.register(identifier, resolve_files)


async def element_files(
    services: ServiceRegistry, element_type: str, props: dict[str, Any], read: ReadPackageFile,
    *, required_extension: str | None = None,
) -> ElementFiles:
    identifier = _service_name(element_type)
    if not services.has(identifier):
        raise MissingElementProvider(required_extension)
    files = await services.call(identifier, props=props, read=read)
    if (
        not isinstance(files, ElementFiles)
        or (required_extension and required_extension not in files.extensions)
        or files.required & files.optional
    ):
        raise ValueError("invalid_element_files")
    return files


def register_core_package_elements(services: ServiceRegistry) -> None:
    register_package_element(services, owner=None, element_type="com.toposync.core.measurement.line")
