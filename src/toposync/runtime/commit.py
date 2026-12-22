"""Keep commit and publication consistent when the requesting task is cancelled."""

import asyncio
from collections.abc import Awaitable
from typing import Any


async def wait_for_completion(task: asyncio.Future[Any]) -> bool:
    """Defer cancellation until completion. The caller must inspect task.result()."""
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
        except Exception:
            # Let each caller handle the failure according to its commit boundary.
            break
    return cancelled


async def finish_commit(operation: Awaitable[None]) -> bool:
    """Propagate failures and report cancellation for the caller to re-raise after publication."""
    task = asyncio.ensure_future(operation)
    cancelled = await wait_for_completion(task)
    task.result()
    return cancelled
