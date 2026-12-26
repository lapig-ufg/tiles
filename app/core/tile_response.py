"""Resposta HTTP de um tile pronto."""
from __future__ import annotations

from typing import Mapping, Optional

from fastapi.responses import Response

# Só tiles prontos podem ficar no navegador. Erros e quadrículas sem dados saem com
# `no-store`, por isso o cabeçalho é definido aqui e não no proxy, que não os distingue.
TILE_CACHE_CONTROL = "public, max-age=2592000, immutable"


def tile_png_response(png: bytes, headers: Optional[Mapping[str, str]] = None) -> Response:
    """Entrega o PNG inteiro de uma vez.

    `StreamingResponse(io.BytesIO(png))` percorre o PNG "linha a linha": cada byte 0x0A
    vira um bloco enviado à parte, com uma ida ao pool de threads. Um tile de 126 KB
    chegava a cerca de 590 envios.
    """
    return Response(
        content=png,
        media_type="image/png",
        headers={"Cache-Control": TILE_CACHE_CONTROL, **(headers or {})},
    )
