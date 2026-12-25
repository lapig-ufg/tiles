"""Conferência em lote do que está guardado das imagens que a tvi-api usa, e até quando."""
from __future__ import annotations

import asyncio
from collections import Counter
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from app.cache.cache import aexpires_at
from app.cache.request_key import CachedImage, cached_image
from app.core.config import logger
from app.modules.bdc.offline_tiles import read_expiry
from app.modules.bdc.read_pool import read_pool
from app.v2.gateway import principal

MAX_ITEMS = 200
CONCURRENCY = 16
RETRY_AFTER_SECONDS = 30
# A entrada da V2 recusa com o mesmo status quem não é administrador; o motivo separa os casos.
NOT_SERVICE_ACCOUNT = "service_account_required"

router = APIRouter()


class PresenceItem(BaseModel):
    id: str = Field(min_length=1, max_length=200)
    path: str = Field(min_length=1, max_length=500)
    query: dict[str, Any] = Field(default_factory=dict)


class PresenceRequest(BaseModel):
    items: list[PresenceItem] = Field(max_length=MAX_ITEMS)


def require_service(request: Request) -> None:
    # A entrada da V2 deixa o administrador passar em qualquer rota, e a V1 pode estar pública.
    identity = principal(request)
    if identity is None:
        raise HTTPException(404)
    if not identity.service:
        raise HTTPException(403, "Operação restrita à conta de serviço",
                            headers={"X-Error-Reason": NOT_SERVICE_ACCOUNT})


async def _expiry(image: CachedImage, bdc_slots: asyncio.Semaphore) -> float | None:
    for key in image.keys:
        if image.store == "bdc":
            async with bdc_slots:
                expiry = await run_in_threadpool(read_expiry, key)
        else:
            expiry = await aexpires_at(key)
        if expiry is not None:
            return expiry
    return None


def _result(item_id: str, state: str, expiry: float | None = None) -> dict:
    expires_at = None
    if expiry is not None:
        moment = datetime.fromtimestamp(expiry, timezone.utc)
        expires_at = moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    return {"id": item_id, "state": state, "expiresAt": expires_at}


@router.post("/presence", dependencies=[Depends(require_service)])
async def presence(body: PresenceRequest) -> dict:
    """Lista vazia serve para a tvi-api descobrir se o serviço tem a conferência e o refazer."""
    slots = asyncio.Semaphore(CONCURRENCY)
    # Parte do pool de leitura do BDC fica livre para quem inspeciona.
    bdc_slots = asyncio.Semaphore(max(1, read_pool.capacity // 2))

    async def check(item: PresenceItem) -> dict:
        async with slots:
            image = await cached_image(item.path, item.query)
            if image is None:
                return _result(item.id, "unsupported")
            expiry = await _expiry(image, bdc_slots)
            return _result(item.id, "absent" if expiry is None else "present", expiry)

    tasks = [asyncio.create_task(check(item)) for item in body.items]
    try:
        results = await asyncio.gather(*tasks)
    except Exception as exc:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        logger.warning("Conferência de presença interrompida por falha de leitura: {}", type(exc).__name__)
        # Falha de leitura não comprova ausência: devolver "absent" faria refazer o que está guardado.
        raise HTTPException(503, "Armazenamento de imagens indisponível",
                            headers={"Retry-After": str(RETRY_AFTER_SECONDS)}) from exc
    if results:
        states = Counter(result["state"] for result in results)
        logger.info("Conferência de presença: {} presentes, {} ausentes, {} sem suporte",
                    states["present"], states["absent"], states["unsupported"])
    return {"refresh": True, "items": results}
