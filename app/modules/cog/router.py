"""Imagens compostas a partir dos arquivos de catálogos que a tvi-api já conferiu."""
from __future__ import annotations

import io
import os
import re
import threading
import time
import traceback
from contextlib import contextmanager
from typing import Annotated, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import Response
from PIL import Image
from pydantic import Field, model_validator

from app.core.config import logger
from app.modules.bdc.encoding import Encoding, content_type
from app.modules.bdc.http import BdcRoute
from app.modules.bdc.offline_tiles import read_shared, render_shared
from app.modules.bdc.selection_jobs import OriginBusy
from app.modules.bdc.transport import ServicePaused
from app.v2.gateway import REFRESHED_HEADERS, refresh_requested, require_service

from .tiles import ComposedTile, renderer, tile_key
from .transport import MAX_SIGNED_LENGTH, Meter, SourceRefused, SourceUnavailable, validate_url

RENDERS = int(os.environ.get("COG_RENDERS", "8"))
WAIT_SECONDS = 15


class TileRequest(ComposedTile):
    background: bool = False
    stored: Literal[True] | None = None
    # Só vale para a imagem que ainda será gerada: a guardada é servida no formato em que está.
    format: Encoding = "png"
    # Os mesmos arquivos com autorização de leitura. Ela muda a cada pedido, e a imagem não.
    signed: Annotated[list[str], Field(min_length=3, max_length=3)] | None = Field(None, repr=False)

    @model_validator(mode="after")
    def _same_files(self) -> "TileRequest":
        for url, address in zip(self.files, self.signed or []):
            validate_url(address, MAX_SIGNED_LENGTH)
            if urlsplit(address)._replace(query="") != urlsplit(url)._replace(query=""):
                raise ValueError("A autorização é de outro arquivo")
        return self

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


class SignedRoute(BdcRoute):
    """A resposta de erro costuma repetir o que recebeu, e aqui isso exporia a autorização de leitura."""

    def invalid(self, exc: RequestValidationError) -> RequestValidationError:
        return RequestValidationError([{name: error[name] for name in ("type", "loc", "msg")}
                                       for error in exc.errors()])


router = APIRouter(route_class=SignedRoute, dependencies=[Depends(require_service)])


def _transparent(data: bytes) -> bool:
    with Image.open(io.BytesIO(data)) as image:
        return "A" in image.getbands() and image.getchannel("A").getbbox() is None


def _generate(tile: ComposedTile, body: TileRequest, meter: Meter):
    started = time.monotonic()
    with admission.enter(body.background):
        data = renderer().render(tile, body.background, body.signed, meter, body.format)
    return data, {"cache": "MISS", "ms": (time.monotonic() - started) * 1000}


@router.post("/tile")
def tile(body: TileRequest, request: Request) -> Response:
    wanted = body.composed()
    key = tile_key(wanted)
    refresh = refresh_requested(request)
    found = None if refresh else read_shared(key)
    meter = Meter()

    def failed(status: int, detail: str, **headers: str) -> HTTPException:
        return HTTPException(status, detail, headers={**headers, "X-Source-Bytes": str(meter.bytes)})

    if found is not None:
        data, stats = found[0], {"cache": "HIT"}
    elif body.stored:
        return Response(status_code=204)
    else:
        try:
            data, stats = render_shared(key, lambda: _generate(wanted, body, meter), refresh)
        except (OriginBusy, ServicePaused) as exc:
            raise failed(503, "Origem ocupada. Aguarde as leituras em andamento.", **{"Retry-After": "2"}) from exc
        except SourceRefused as exc:
            raise failed(422, str(exc)) from exc
        except SourceUnavailable as exc:
            logger.warning("Leitura de acervo externo falhou: {}", exc)
            raise failed(502, "Não foi possível ler o arquivo na origem.") from exc
        except Exception as exc:
            # Quem paga a leitura precisa do volume também quando a composição quebra depois dela.
            # O registro detalhado mostraria as variáveis e os endereços, e com eles a autorização de leitura.
            trace = re.sub(r"\?\S+", "?…", "".join(traceback.format_exception(exc)))
            logger.error("Composição de acervo externo falhou: {}", trace)
            raise failed(500, "Não foi possível compor a imagem.") from exc
    return Response(data, media_type=content_type(data), headers={
        "ETag": f'"{key}"',
        "X-Cache": stats["cache"],
        "X-Shared-Cache": stats.get("shared_cache", "HIT"),
        "X-Source-Bytes": str(meter.bytes),
        "X-Render-Ms": f"{stats.get('ms', 0):.2f}",
        "X-Content-Type-Options": "nosniff",
        **({"X-Tile-Status": "no_data"} if found is None and _transparent(data) else {}),
        **(REFRESHED_HEADERS if stats.get("refreshed") else {}),
    })
