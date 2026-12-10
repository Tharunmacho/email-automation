"""The inbox sweep, run by the API process itself.

A deployment with no Celery worker still has to finish what a webhook started:
the request that stored an event may have died before processing it, and a
file Meta would not hand over the first time has to be asked for again. This
loop is that, and it is cheap when there is nothing to do: one indexed query.

Where a worker and beat do run, `tasks.sweep_inbox` does the same job; the two
cannot collide, because an event is claimed before it is touched.
"""
from __future__ import annotations

import asyncio

from app.inbox import events
from app.logging_config import get_logger

log = get_logger(__name__)

INTERVAL_SECONDS = 30.0


async def run_forever() -> None:
    while True:
        await asyncio.sleep(INTERVAL_SECONDS)
        try:
            await asyncio.to_thread(events.sweep)
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - the next tick tries again
            log.warning("Inbox sweep failed: %s", err)
