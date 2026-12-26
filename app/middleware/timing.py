"""Tempo de resposta no header e métricas Prometheus de tiles."""
from __future__ import annotations

import time

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.config import logger
from app.core.metrics import observe_request


class TimingMiddleware:
    """ASGI puro pelo mesmo motivo de `RequestIdMiddleware`."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = time.monotonic()

        async def send_with_timing(message: Message) -> None:
            if message["type"] == "http.response.start":
                duration = time.monotonic() - started
                headers = MutableHeaders(scope=message)
                headers["X-Response-Time"] = f"{duration:.3f}"
                # `observe_request` ignora paths fora dos layers (health, metrics,
                # root) — sem label cardinality explosion.
                try:
                    observe_request(
                        path=scope["path"],
                        status_code=message["status"],
                        error_reason=headers.get("X-Error-Reason"),
                        duration_seconds=duration,
                    )
                except Exception:  # nunca quebrar request por falha de métrica
                    logger.exception("Falha ao observar métrica")
            await send(message)

        await self.app(scope, receive, send_with_timing)
