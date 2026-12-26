"""Request ID middleware + ContextVar para propagação em logs estruturados."""
from __future__ import annotations

import re
from contextvars import ContextVar
from uuid import uuid4

from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

# Valor default `"-"` (não string vazia) para evitar que formatters com
# `{extra[request_id]}` gerem espaços estranhos fora de contexto de request.
request_id_var: ContextVar[str] = ContextVar("request_id", default="-")

# O valor vem do cliente e vai para os logs e para a resposta.
_VALID_ID = re.compile(r"[\w.:-]{1,128}", re.ASCII)


class RequestIdMiddleware:
    """Lê `X-Request-ID` do header; gera UUID v4 se ausente ou fora do formato.

    Propaga via `request_id_var` (contextvar) para que loguru e OTLP
    possam incluir o valor em cada record dentro da corrotina da request.
    Reposta ao cliente o mesmo ID no header de resposta para correlação
    ponta-a-ponta.

    ASGI puro: `BaseHTTPMiddleware` cria uma tarefa e uma fila por requisição,
    custo que pesa no caminho de tile já cacheado.
    """

    def __init__(self, app: ASGIApp, header_name: str = "X-Request-ID") -> None:
        self.app = app
        self.header_name = header_name

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        received = Headers(scope=scope).get(self.header_name, "")
        rid = received if _VALID_ID.fullmatch(received) else str(uuid4())

        async def send_with_id(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)[self.header_name] = rid
            await send(message)

        token = request_id_var.set(rid)
        try:
            await self.app(scope, receive, send_with_id)
        finally:
            request_id_var.reset(token)
