import os
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass

import httpx
from fastapi import HTTPException, Request
from starlette.datastructures import MutableHeaders
from starlette.responses import JSONResponse

from app.caller import calling
from app.v2.auth import PRIVATE_HEADERS, verified_claims
from app.v2.jwks import InstitutionalKeys

PREFIX = "/api/v2/"
ADMIN_ROLE = "tvi_super_admin"
PROFILES = "profiles"
GEE_ADMIN = "admin/gee"
OPEN_PATHS = frozenset({"/health/light", "/metrics"})
READ = {
    "GET": re.compile(
        r"layers/(landsat|s2_harmonized)/[^/]+/[^/]+/[^/]+"
        r"|imagery/[^/]+/catalog|imagery/[^/]+/[^/]+/[^/]+/[^/]+"
        r"|timeseries/(ndwi/)?(landsat|modis|sentinel2)/[^/]+/[^/]+"
        r"|capabilities/|tile-grant"
        r"|bdc/(health|collections|search|best-images)"
        r"|bdc/items/[^/]+/[^/]+|bdc/tiles/[^/]+/[^/]+/[^/]+/[^/]+/[^/]+"
        r"|bdc/selection-jobs/[^/]+"
    ),
}
# Reservadas à tvi-api. As que enfileiram trabalho na origem dependem de ela conferir antes a
# participação na campanha, o que um usuário com o próprio token contornaria chamando daqui; a de
# presença consulta o cache em lote para ela.
EXPLORE = r"explore/(map|scenes|series)"
# Geradas na conta do responsável pela campanha, que a tvi-api envia no corpo do pedido.
CAMPAIGN = r"campaign/(series|mosaic|scene|scenes)"
OWNED = f"{EXPLORE}|{CAMPAIGN}"
SERVICE = {"POST": re.compile(r"layers/stac/(series|tile)/context|bdc/selection-jobs|cache/presence|cog/tile|" + OWNED)}
# A entrada da V2 recusa com o mesmo status quem não é administrador; o motivo separa os casos.
NOT_SERVICE_ACCOUNT = "service_account_required"
REFRESHED_HEADERS = {"X-Tile-Refreshed": "1"}


@dataclass(frozen=True, slots=True)
class Principal:
    client_id: str
    subject: str
    admin: bool
    service: bool = False
    expires_at: float = 0


def _names(raw: str) -> tuple[str, ...]:
    return tuple(part.strip() for part in raw.split(",") if part.strip())


@dataclass(frozen=True, slots=True)
class GatewayConfig:
    clients: tuple[str, ...]
    services: tuple[str, ...]
    audiences: tuple[str, ...]
    v1_public: bool

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "GatewayConfig":
        source = os.environ if environ is None else environ
        public = source.get("TILES_V1_PUBLIC", "true").strip().lower()
        if public not in ("true", "false"):
            raise ValueError("TILES_V1_PUBLIC deve ser true ou false")
        return cls(
            clients=_names(source.get("TILES_V2_CLIENTS", "tvi-app,tvi-api,tvi-sa")),
            services=_names(source.get("TILES_V2_SERVICE_CLIENTS", "tvi-api,tvi-sa")),
            audiences=_names(source.get("TILES_V2_AUDIENCES", "tvi-api,imagery-v2-api")),
            v1_public=public == "true",
        )


def principal(request) -> Principal | None:
    """Identidade validada pela entrada da V2; ausente nas chamadas da V1."""
    return request.scope.get("state", {}).get("principal")


def require_service(request: Request) -> None:
    # A entrada da V2 deixa o administrador passar em qualquer rota, e a V1 pode estar pública.
    identity = principal(request)
    if identity is None:
        raise HTTPException(404)
    if not identity.service:
        raise HTTPException(403, "Operação restrita à conta de serviço",
                            headers={"X-Error-Reason": NOT_SERVICE_ACCOUNT})


def refresh_requested(request) -> bool:
    """Pedido de gerar de novo a imagem guardada, aceito só da conta de serviço."""
    return (bool(getattr(principal(request), "service", False))
            and request.headers.get("x-tile-refresh") == "1")


def _target(path: str) -> str:
    if path == PROFILES or path.startswith(PROFILES + "/"):
        return "/internal/" + path
    if path == GEE_ADMIN or path.startswith(GEE_ADMIN + "/"):
        return "/" + path
    return "/api/" + path


class KeycloakGateway:
    """Expõe toda a API em /api/v2 mediante token do Keycloak e encaminha para a rota da V1.

    O que não estiver na lista de leitura exige o papel de administração, de modo que uma rota
    nova nasce restrita.
    """

    def __init__(
        self, app, config: GatewayConfig | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.app = app
        self.config = config or GatewayConfig.from_env()
        self._transport = transport
        self._monotonic = monotonic
        self._keys: InstitutionalKeys | None = None

    def _provider(self) -> InstitutionalKeys:
        if self._keys is None:
            client = httpx.AsyncClient(
                transport=self._transport, timeout=httpx.Timeout(2.0), trust_env=False,
                headers={"Accept": "application/json", "Accept-Encoding": "identity"},
            )
            self._keys = InstitutionalKeys(client, self._monotonic)
        return self._keys

    async def _authorize(self, scope, path: str) -> Principal:
        claims = await verified_claims(scope, self._provider(), list(self.config.audiences))
        subject = claims["sub"]
        if (
            claims.get("typ") != "Bearer" or claims["azp"] not in self.config.clients
            or not isinstance(subject, str) or not subject
        ):
            raise HTTPException(403, "Cliente não autorizado", headers=PRIVATE_HEADERS)
        access = claims.get("realm_access")
        roles = access.get("roles") if isinstance(access, dict) else None
        admin = isinstance(roles, list) and ADMIN_ROLE in roles
        readable = READ.get(scope["method"])
        # Um usuário também pode receber token emitido para o client: só a conta de serviço conta.
        # Sem o escopo profile não há nome de usuário. O Keycloak só grava client_id (clientId, nas
        # versões anteriores) no token da concessão client_credentials.
        username = claims.get("preferred_username")
        own_account = (
            username == f"service-account-{claims['azp'].lower()}" if username is not None
            else claims["azp"] in (claims.get("client_id"), claims.get("clientId"))
        )
        service = SERVICE.get(scope["method"]) if own_account and claims["azp"] in self.config.services else None
        if not admin and not any(rule and rule.fullmatch(path) for rule in (readable, service)):
            headers = PRIVATE_HEADERS
            if scope["method"] == "POST" and re.fullmatch(OWNED, path):
                headers = {**headers, "X-Error-Reason": NOT_SERVICE_ACCOUNT}
            raise HTTPException(403, "Operação restrita à administração", headers=headers)
        return Principal(claims["azp"], subject, admin,
                         own_account and claims["azp"] in self.config.services, int(claims["exp"]))

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        path = scope["path"]
        protected = path.startswith(PREFIX)
        if scope["type"] == "websocket":
            if protected or not self.config.v1_public:
                await send({"type": "websocket.close", "code": 1008})
                return
            await self.app(scope, receive, send)
            return
        if not protected:
            if self.config.v1_public or path in OPEN_PATHS:
                await self.app(scope, receive, send)
            else:
                await JSONResponse({"detail": "Não encontrado"}, 404, headers=PRIVATE_HEADERS)(scope, receive, send)
            return

        if scope["method"] == "OPTIONS" and any(
            name == b"access-control-request-method" for name, _ in scope["headers"]
        ):
            # O navegador faz a consulta de CORS sem token; o middleware de CORS a responde sozinho.
            await self.app(scope, receive, send)
            return

        relative = path[len(PREFIX):]
        try:
            identity = await self._authorize(scope, relative)
        except HTTPException as error:
            await JSONResponse({"detail": error.detail}, error.status_code, headers=error.headers)(scope, receive, send)
            return

        target = _target(relative)
        raw = scope.get("raw_path")
        inner = {
            **scope,
            "path": target,
            "raw_path": _target(raw[len(PREFIX):].decode("ascii")).encode() if raw else target.encode(),
            "state": {**scope.get("state", {}), "principal": identity},
        }

        async def private(message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["Cache-Control"] = "private, no-store"
            await send(message)

        # A conta de serviço trabalha por todos: contá-la como uma pessoa travaria a plataforma inteira.
        with calling(None if identity.service else identity.subject):
            await self.app(inner, receive, private)
