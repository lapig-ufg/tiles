"""Cache público das imagens da V1, decidido por resposta."""
from starlette.datastructures import MutableHeaders

from app.core.tile_response import TILE_CACHE_CONTROL

_PREFIXES = ("/api/layers/", "/api/imagery/", "/api/aggregation/")


class TileCacheHeaders:
    """Libera cache público só para imagem entregue com sucesso e sem política própria.

    O proxy aplicava essa política a todas as respostas do domínio, inclusive às administrativas, às
    STAC autorizadas e aos erros.
    """

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith(_PREFIXES):
            await self.app(scope, receive, send)
            return

        async def with_policy(message) -> None:
            if message["type"] == "http.response.start" and message["status"] == 200:
                headers = MutableHeaders(scope=message)
                if "cache-control" not in headers and headers.get("content-type", "").startswith("image/"):
                    headers["Cache-Control"] = TILE_CACHE_CONTROL
            await send(message)

        await self.app(scope, receive, with_policy)
