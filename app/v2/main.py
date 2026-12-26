import asyncio
import time
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass

import httpx
from fastapi import FastAPI, Request
from starlette.concurrency import run_in_threadpool
from starlette.middleware.base import RequestResponseEndpoint
from starlette.requests import ClientDisconnect
from starlette.routing import Match, get_route_path
from starlette.responses import JSONResponse, Response

from app.v2.auth import PRIVATE_HEADERS, Operation, require
from app.v2.config import V2Config
from app.v2.jwks import InstitutionalKeys
from app.v2.manifest_routes import router as manifest_routes

from app.v2.science_routes import router as science_routes

READINESS_PATH = "/api/v2/imagery/readiness"
MAX_HEADER_BYTES = 32 * 1024
MAX_HEADER_COUNT = 64
REQUEST_BODY_TIMEOUT = 2


@dataclass(frozen=True, slots=True)
class V2Dependencies:
    oidc_transport: httpx.AsyncBaseTransport | None = None
    monotonic: Callable[[], float] = time.monotonic


def create_app(config: V2Config | None = None, dependencies: object = None) -> FastAPI:
    auth_dependencies = dependencies if isinstance(dependencies, V2Dependencies) else V2Dependencies()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with httpx.AsyncClient(
            transport=auth_dependencies.oidc_transport,
            timeout=httpx.Timeout(2.0),
            headers={"Accept": "application/json", "Accept-Encoding": "identity"},
            trust_env=False,
        ) as oidc_client:
            app.state.oidc_keys = InstitutionalKeys(oidc_client, auth_dependencies.monotonic)
            from app.v2.manifest_store import Store

            app.state.manifest_store = Store(app.state.config)
            from app.v2.science_runtime import Science
            app.state.science = Science(app.state.manifest_store)
            try:
                yield
            finally:
                app.state.science.close()
                app.state.manifest_store.close()

    app = FastAPI(
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
        redirect_slashes=False,
        strict_content_type=False,
    )
    app.state.config = V2Config.from_env() if config is None else config
    app.state.dependencies = dependencies
    app.include_router(manifest_routes)
    app.include_router(science_routes)

    @app.middleware("http")
    async def close_v2(request: Request, call_next: RequestResponseEndpoint) -> Response:
        path = get_route_path(request.scope)
        if path != "/api/v2" and not path.startswith("/api/v2/"):
            return await call_next(request)

        headers = request.scope["headers"]
        if len(headers) > MAX_HEADER_COUNT or sum(len(name) + len(value) for name, value in headers) > MAX_HEADER_BYTES:
            return JSONResponse({"detail": "Cabeçalhos excedem o limite"}, 431, headers=PRIVATE_HEADERS)

        readiness_request = request.method == "GET" and path == READINESS_PATH
        if not readiness_request and not any(route.matches(request.scope)[0] == Match.FULL for route in (*manifest_routes.routes, *science_routes.routes)):
            return JSONResponse({"detail": "API V2 indisponível"}, 503, headers=PRIVATE_HEADERS)

        if request.method == "GET":
            if any(
                name == b"transfer-encoding" or name == b"content-length" and value != b"0"
                for name, value in headers
            ):
                return JSONResponse({"detail": "Corpo da requisição não permitido"}, 413, headers=PRIVATE_HEADERS)
            try:
                async with asyncio.timeout(REQUEST_BODY_TIMEOUT):
                    async for chunk in request.stream():
                        if chunk:
                            return JSONResponse(
                                {"detail": "Corpo da requisição não permitido"}, 413, headers=PRIVATE_HEADERS
                            )
            except (TimeoutError, ClientDisconnect):
                return JSONResponse({"detail": "Requisição incompleta"}, 408, headers=PRIVATE_HEADERS)

        response = await call_next(request)
        response.headers.update(PRIVATE_HEADERS)
        return response

    @app.get("/healthz")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get(READINESS_PATH, dependencies=[require(Operation.IMAGERY_READ)])
    async def readiness(request: Request) -> JSONResponse:
        from app.v2.capabilities import inspect
        capabilities = await run_in_threadpool(inspect, request.app.state.manifest_store, request.app.state.science)
        return JSONResponse(capabilities, status_code=200 if any(capabilities["sources"].values()) else 503,
                            headers=PRIVATE_HEADERS)

    return app
