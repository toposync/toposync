"""Task-local changes made by one extension setup, including calls through host services."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Generic, TypeVar

T = TypeVar("T")
_current: ContextVar[RegistrationBatch | None] = ContextVar("registration_batch", default=None)


class RegistrationBatch:
    """A setup may see its own proposals. Other tasks see only committed registrations."""

    def __init__(self, owner: str) -> None:
        self.owner = owner
        self.proposals: dict[RegistrationTable[Any], dict[str, Any]] = {}
        self.additions: list[Callable[[], None]] = []
        self.cleanup: list[Callable[[], Awaitable[None]]] = []
        self.closed = False
        self.published = False

    @contextmanager
    def collect(self) -> Iterator[None]:
        token = _current.set(self)
        try:
            yield
        finally:
            # Tasks created during startup inherit the context. Do not retain the
            # application or allow a failed task to register more resources later.
            self.closed = True
            self.proposals.clear()
            self.additions.clear()
            self.cleanup.clear()
            _current.reset(token)

    def validate(self) -> None:
        for table, proposed in self.proposals.items():
            if proposed.keys() & table.committed.keys():
                raise ValueError("Extension registration already exists")
            if table.validate is not None:
                table.validate(table.committed, proposed)

    def publish(self) -> None:
        # Called synchronously after validation. No plugin code runs in this phase.
        for table, proposed in self.proposals.items():
            table.committed.update(proposed)
            table.revision += 1
        for add in self.additions:
            add()
        self.published = True


def collecting() -> RegistrationBatch | None:
    batch = _current.get()
    if batch is None or batch.published:
        return None
    if batch.closed:
        raise RuntimeError("Extension registration is closed")
    return batch


class RegistrationTable(Generic[T]):
    def __init__(
        self, validate: Callable[[dict[str, T], dict[str, T]], None] | None = None,
    ) -> None:
        self.committed: dict[str, T] = {}
        self.revision = 0
        self.validate = validate

    @property
    def visible(self) -> dict[str, T]:
        batch = _current.get()
        if batch is not None and not batch.closed and not batch.published:
            proposed = batch.proposals.get(self)
            if proposed:
                return self.committed | proposed
        return self.committed

    def register(self, name: str, value: T) -> None:
        batch = collecting()
        if batch is None:
            self.committed[name] = value
            self.revision += 1
            return
        proposed = batch.proposals.setdefault(self, {})
        if name in self.committed or name in proposed:
            raise ValueError(f"Registration already exists: {name}")
        proposed[name] = value
