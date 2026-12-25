"""Executor próprio da exploração, para quem explora não atrasar quem inspeciona."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor

from app.caller import FairSlots, submit
from app.core.config import settings
from app.explore.owner import OwnerFailure

WORKERS = int(settings.get("EXPLORE_WORKERS", 16))
MAX_WAITING = 64
_executor = ThreadPoolExecutor(max_workers=WORKERS, thread_name_prefix="explore")
_slots = FairSlots(WORKERS + MAX_WAITING)


async def run(function, *args):
    if not _slots.acquire():
        raise OwnerFailure(503, "service_busy", 2)
    try:
        submitted = submit(_executor, function, *args)
    except BaseException:
        _slots.release()
        raise
    # A desistência de quem pediu não interrompe a thread: a vaga só volta quando o trabalho acaba.
    submitted.add_done_callback(lambda _: _slots.release())
    return await asyncio.wrap_future(submitted)
