"""Imagens compostas a partir dos arquivos de catálogos que a tvi-api já conferiu."""
from __future__ import annotations

import io
import os
import threading
import time
from contextlib import contextmanager
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from PIL import Image
from pydantic import Field

from app.core.config import logger
from app.modules.bdc.http import BdcRoute
from app.modules.bdc.offline_tiles import read_shared, render_shared
from app.modules.bdc.selection_jobs import OriginBusy
from app.modules.bdc.transport import ServicePaused
from app.v2.gateway import REFRESHED_HEADERS, refresh_requested, require_service

from .tiles import ComposedTile, renderer, tile_key
from .transport import SourceRefused, SourceUnavailable

RENDERS = int(os.environ.get("COG_RENDERS", "8"))
WAIT_SECONDS = 15


class TileRequest(ComposedTile):
    background: bool = False
    stored: Literal[True] | None = None

    def composed(self) -> ComposedTile:
        return ComposedTile.model_construct(**{name: getattr(self, name) for name in ComposedTile.model_fields})


class Admission:
    """O preparo de campanhas ocupa no máximo metade das vagas: a outra metade é de quem inspeciona."""

    def __init__(self, total: int, wait: float = WAIT_SECONDS) -> None:
        self._all = threading.BoundedSemaphore(total)
        self._background = threading.BoundedSemaphore(max(1, total // 2))
        self._wait = wait

    @contextmanager
    def enter(self, background: bool):
        deadline = time.monotonic() + self._wait
        slots = [self._background, self._all] if background else [self._all]
        held = []
        try:
            for slot in slots:
                if not slot.acquire(timeout=max(0, deadline - time.monotonic())):
                    raise OriginBusy("Imagens em andamento")
                held.append(slot)
            yield
        finally:
            for slot in reversed(held):
                slot.release()


admission = Admission(RENDERS)
router = APIRouter(route_class=BdcRoute, dependencies=[Depends(require_service)])


def _transparent(data: bytes) -> bool:
    with Image.open(io.BytesIO(data)) as image:
        return image.getchannel("A").getbbox() is None


def _generate(tile: ComposedTile, background: bool):
    started = time.monotonic()
    with admission.enter(background):
        data = renderer().render(tile, background)
    return data, {"cache": "MISS", "ms": (time.monotonic() - started) * 1000}


@router.post("/tile")
def tile(body: TileRequest, request: Request) -> Response:
    wanted = body.composed()
    key = tile_key(wanted)
    refresh = refresh_requested(request)
    found = None if refresh else read_shared(key)
    if found is not None:
        data, stats = found[0], {"cache": "HIT"}
    elif body.stored:
        return Response(status_code=204)
    else:
        try:
            data, stats = render_shared(key, lambda: _generate(wanted, body.background), refresh)
        except (OriginBusy, ServicePaused) as exc:
            raise HTTPException(503, "Origem ocupada. Aguarde as leituras em andamento.",
                                headers={"Retry-After": "2"}) from exc
        except SourceRefused as exc:
            raise HTTPException(422, str(exc)) from exc
        except SourceUnavailable as exc:
            logger.warning("Leitura de acervo externo falhou: {}", exc)
            raise HTTPException(502, "Não foi possível ler o arquivo na origem.") from exc
    return Response(data, media_type="image/png", headers={
        "ETag": f'"{key}"',
        "X-Cache": stats["cache"],
        "X-Shared-Cache": stats.get("shared_cache", "HIT"),
        "X-Render-Ms": f"{stats.get('ms', 0):.2f}",
        "X-Content-Type-Options": "nosniff",
        **({"X-Tile-Status": "no_data"} if found is None and _transparent(data) else {}),
        **(REFRESHED_HEADERS if stats.get("refreshed") else {}),
    })
