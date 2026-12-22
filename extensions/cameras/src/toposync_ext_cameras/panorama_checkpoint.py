"""Ordered panorama checkpoints. Disk work never owns the camera or the event loop."""

from __future__ import annotations

import asyncio
import copy
import json
import os
import tempfile
import time
from collections.abc import Callable
from contextvars import ContextVar
from pathlib import Path
from typing import Any
from weakref import WeakValueDictionary


_measurements: ContextVar[dict[str, float] | None] = ContextVar("checkpoint_timings", default=None)


def write_checkpoint(path: Path, value: Any, *, indent: int | None = None) -> None:
    """Commit private data by replacement only after a complete, synced write."""
    started = time.perf_counter()
    data = json.dumps(value, allow_nan=False, ensure_ascii=False, indent=indent).encode()
    encoded = time.perf_counter()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    handle = tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False)
    temporary = Path(handle.name)
    try:
        with handle:
            handle.write(data)
            handle.flush()
            written = time.perf_counter()
            os.fsync(handle.fileno())
        temporary.replace(path)
        if os.name == "posix":
            descriptor = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        timings = _measurements.get()
        if timings is not None:
            timings.update(serialize=encoded - started, write=written - encoded, confirm=time.perf_counter() - written)
    finally:
        temporary.unlink(missing_ok=True)


class CheckpointWriter:
    """One FIFO per job. Cancellation releases the caller, never the next write."""

    def __init__(self) -> None:
        self._serial = asyncio.Lock()
        self._pending: set[asyncio.Task] = set()
        self.last_timings: dict[str, float] = {}

    async def commit(self, value: dict, write: Callable[[dict], Any]) -> dict:
        start = time.perf_counter()
        snapshot = copy.deepcopy(value)
        copied = time.perf_counter()
        timings = {"copy": copied - start}

        def persist():
            timings["queue"] = time.perf_counter() - copied
            token = _measurements.set(timings)
            try:
                write(snapshot)
            finally:
                _measurements.reset(token)

        async def ordered():
            async with self._serial:
                await asyncio.to_thread(persist)
                timings["total"] = time.perf_counter() - start
                self.last_timings = timings

        task = asyncio.create_task(ordered())
        self._pending.add(task)
        task.add_done_callback(self._finished)
        await asyncio.shield(task)
        return snapshot

    def _finished(self, task: asyncio.Task) -> None:
        self._pending.discard(task)
        if not task.cancelled():
            task.exception()  # An interrupted caller may already be stopping the camera.


_writers: WeakValueDictionary[Path, CheckpointWriter] = WeakValueDictionary()


def writer_for(path: Path) -> CheckpointWriter:
    # Each service uses its event loop to submit writes. Pending tasks keep
    # their writer alive across cancellation and immediate job resumption.
    writer = _writers.get(path)
    if writer is None:
        writer = _writers[path] = CheckpointWriter()
    return writer
