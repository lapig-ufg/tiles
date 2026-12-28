import time

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.testclient import TestClient

from tests.v2.test_auth import keys, provider, token as v2_token

__all__ = ["keys", "provider"]

TILE = "layers/landsat/12/10/10"
ADMIN = {"realm_access": {"roles": ["tvi_super_admin"]}}


def token(keys, **overrides):
    return v2_token(keys, **{"aud": ["account", "tvi-api"], "azp": "tvi-app", "typ": "Bearer", **overrides})


def bearer(value):
    return {"Authorization": f"Bearer {value}"}


@pytest.fixture
def build(provider):
    from fastapi import Depends

    from app.api import cache_presence, campaign, explore, tvi_profiles
    from app.caller import current_caller
    from app.core.auth import SuperAdminRequired
    from app.modules.bdc.auth import verify_bdc_service
    from app.v2.gateway import GatewayConfig, KeycloakGateway

    def make(public=True):
        app = FastAPI()

        async def echo(request: Request):
            identity = request.scope["state"].get("principal")
            return {"path": request.url.path, "raw": request.scope["raw_path"].decode(),
                    "client": identity and identity.client_id, "caller": current_caller()}

        for path in ("/api/layers/landsat/{x}/{y}/{z}", "/api/capabilities/", "/health", "/health/light",
                     "/api/bdc/items/{collection}/{item}"):
            app.get(path)(echo)
        app.get("/api/cache/stats", dependencies=[SuperAdminRequired])(echo)
        app.delete("/api/cache/clear", dependencies=[SuperAdminRequired])(echo)
        app.get("/internal/profiles", dependencies=[tvi_profiles.router.dependencies[0]])(echo)
        app.get("/admin/gee/pool")(echo)
        app.post("/api/bdc/selection-jobs", dependencies=[Depends(verify_bdc_service)])(echo)
        app.include_router(cache_presence.router, prefix="/api/cache")
        app.include_router(explore.router, prefix="/api/explore")
        app.include_router(campaign.router, prefix="/api/campaign")

        @app.websocket("/api/cache/ws/monitor")
        async def monitor(ws):
            await ws.accept()

        app.add_middleware(CORSMiddleware, allow_origins=["https://tvi.test"], allow_methods=["*"])
        app.add_middleware(
            KeycloakGateway, config=GatewayConfig.from_env({"TILES_V1_PUBLIC": str(public)}),
            transport=httpx.MockTransport(provider.respond), monotonic=lambda: provider.now,
        )
        return TestClient(app)

    return make


def test_token_do_aplicativo_alcanca_a_imagem_sem_cache_compartilhado(build, keys):
    response = build().get(f"/api/v2/{TILE}?year=2020", headers=bearer(token(keys)))
    assert response.status_code == 200
    assert response.json()["path"] == f"/api/{TILE}"
    assert response.json()["client"] == "tvi-app"
    assert response.headers["cache-control"] == "private, no-store"


@pytest.mark.parametrize("overrides, status", [
    ({"aud": "account"}, 401),
    ({"iss": "https://outro.test/realms/lapig"}, 401),
    ({"exp": 1}, 401),
    ({"signing_key": "second"}, 401),
    ({"azp": "outro-sistema"}, 403),
    ({"typ": "ID"}, 403),
])
def test_recusa_token_invalido_ou_de_outro_cliente(build, keys, overrides, status):
    assert build().get(f"/api/v2/{TILE}", headers=bearer(token(keys, **overrides))).status_code == status


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Basic dGVzdDp0ZXN0"}, {"Authorization": "Bearer x"}])
def test_recusa_ausencia_de_token(build, provider, headers):
    response = build().get(f"/api/v2/{TILE}", headers=headers)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert provider.calls == []


@pytest.mark.parametrize("method, path", [
    ("GET", "cache/stats"), ("DELETE", "cache/clear"), ("GET", "profiles"), ("GET", "admin/gee/pool"),
    ("GET", "rota-futura"), ("GET", "capabilities/admin/refresh"), ("POST", TILE),
])
def test_fora_da_leitura_exige_administracao(build, keys, method, path):
    assert build().request(method, f"/api/v2/{path}", headers=bearer(token(keys))).status_code == 403


@pytest.mark.parametrize("method, path, target", [
    ("GET", "cache/stats", "/api/cache/stats"), ("DELETE", "cache/clear", "/api/cache/clear"),
    ("GET", "profiles", "/internal/profiles"), ("GET", "admin/gee/pool", "/admin/gee/pool"),
])
def test_administracao_dispensa_as_credenciais_da_v1(build, keys, method, path, target):
    response = build().request(method, f"/api/v2/{path}", headers=bearer(token(keys, **ADMIN)))
    assert response.status_code == 200
    assert response.json()["path"] == target


def test_token_unico_substitui_o_segredo_do_bdc(build, keys):
    client = build()
    service = bearer(token(keys, azp="tvi-api", preferred_username="service-account-tvi-api"))
    assert client.post("/api/v2/bdc/selection-jobs", headers=service).status_code == 200
    assert client.post("/api/bdc/selection-jobs", headers=service).status_code in (401, 503)


@pytest.mark.parametrize("claims", [{}, {"azp": "tvi-api", "preferred_username": "ana"}])
def test_usuario_nao_enfileira_trabalho_diretamente(build, keys, claims):
    client = build()
    for path in ("bdc/selection-jobs", "layers/stac/series/context", "layers/stac/tile/context"):
        assert client.post(f"/api/v2/{path}", headers=bearer(token(keys, **claims))).status_code == 403


def test_consulta_de_cors_dispensa_token_sem_alcancar_a_rota(build):
    client = build()
    preflight = {"Origin": "https://tvi.test", "Access-Control-Request-Method": "GET"}
    assert client.options(f"/api/v2/{TILE}", headers=preflight).status_code == 200
    assert client.options(f"/api/v2/{TILE}").status_code == 401


def test_tolera_pequena_diferenca_de_relogio(build, keys):
    now = int(time.time())
    ahead = bearer(token(keys, iat=now + 5, nbf=now + 5, exp=now + 60))
    assert build().get(f"/api/v2/{TILE}", headers=ahead).status_code == 200
    beyond = bearer(token(keys, iat=now + 90, nbf=now + 90, exp=now + 180))
    assert build().get(f"/api/v2/{TILE}", headers=beyond).status_code == 401


def test_identificador_codificado_e_preservado(build, keys):
    response = build().get("/api/v2/bdc/items/S2/a%20b", headers=bearer(token(keys)))
    assert response.json()["raw"] == "/api/bdc/items/S2/a%20b"


def test_v1_fechada_so_mantem_a_verificacao_de_saude(build, keys):
    client = build(public=False)
    for path in (f"/api/{TILE}", "/health", "/internal/profiles", "/docs", "/admin/gee/pool"):
        assert client.get(path, headers=bearer(token(keys, **ADMIN))).status_code == 404
    assert client.get("/health/light").status_code == 200
    assert client.get(f"/api/v2/{TILE}", headers=bearer(token(keys))).status_code == 200


def test_v1_aberta_permanece_como_antes(build):
    assert build().get(f"/api/{TILE}").json()["client"] is None


def test_provedor_indisponivel_nao_libera_acesso(build, keys, provider):
    provider.failure = lambda _: httpx.Response(500)
    assert build().get(f"/api/v2/{TILE}", headers=bearer(token(keys))).status_code == 503


def test_websocket_recusado_na_v2(build):
    from starlette.websockets import WebSocketDisconnect

    with pytest.raises(WebSocketDisconnect), build().websocket_connect("/api/v2/cache/ws/monitor"):
        pass


def test_cota_reconhece_a_pessoa_e_dispensa_a_conta_de_servico(build, keys):
    client = build()

    def caller(path=f"/api/v2/{TILE}", **claims):
        headers = bearer(token(keys, **claims)) if claims else {}
        return client.get(path, headers=headers).json()["caller"]

    ana, bia = caller(sub="ana"), caller(sub="bia")
    assert ana and bia and ana != bia and "ana" not in ana
    assert caller(sub="ana", azp="tvi-api") == ana
    assert caller(sub="svc", azp="tvi-api", preferred_username="service-account-tvi-api") is None
    assert caller(path=f"/api/{TILE}") is None


@pytest.mark.parametrize("claim", ["client_id", "clientId"])
def test_conta_de_servico_sem_o_escopo_profile_e_reconhecida(build, keys, claim):
    client = build()
    service = bearer(token(keys, azp="tvi-api", **{claim: "tvi-api"}))
    assert client.post("/api/v2/bdc/selection-jobs", headers=service).status_code == 200
    assert client.get(f"/api/v2/{TILE}", headers=service).json()["caller"] is None


@pytest.mark.parametrize("claims", [
    {"azp": "tvi-api", "client_id": "outro-client"},
    {"azp": "tvi-api", "client_id": "tvi-api", "preferred_username": "ana"},
    {"azp": "tvi-app", "client_id": "tvi-app"},
])
def test_identificacao_do_client_nao_amplia_quem_enfileira(build, keys, claims):
    headers = bearer(token(keys, **claims))
    assert build().post("/api/v2/bdc/selection-jobs", headers=headers).status_code == 403


def test_conferencia_e_liberada_somente_a_conta_de_servico(build, keys):
    client = build()

    def presence(**claims):
        return client.post("/api/v2/cache/presence", json={"items": []}, headers=bearer(token(keys, **claims)))

    accepted = presence(azp="tvi-api", preferred_username="service-account-tvi-api")
    assert accepted.status_code == 200 and accepted.json() == {"refresh": True, "items": []}
    assert accepted.headers["cache-control"] == "private, no-store"
    assert presence().status_code == 403
    assert presence(azp="tvi-api", preferred_username="ana").status_code == 403
    # O texto separa a recusa da rota, que alcança o administrador, da recusa da entrada da V2, a mesma
    # que um serviço sem a conferência devolve.
    admin = presence(**ADMIN)
    assert admin.status_code == 403 and admin.json() == {"detail": "Operação restrita à conta de serviço"}
    assert presence().json() == {"detail": "Operação restrita à administração"}
    assert client.post("/api/cache/presence", json={"items": []}).status_code == 404


@pytest.mark.parametrize("path", ["explore/map", "explore/scenes", "explore/series"])
def test_exploracao_e_liberada_somente_a_conta_de_servico(build, keys, path):
    client = build()

    def explore(**claims):
        return client.post(f"/api/v2/{path}", json={}, headers=bearer(token(keys, **claims)))

    accepted = explore(azp="tvi-api", preferred_username="service-account-tvi-api")
    assert accepted.status_code == 400
    assert accepted.headers["cache-control"] == "private, no-store"
    for claims in ({}, ADMIN, {"azp": "tvi-api", "preferred_username": "ana"}):
        refused = explore(**claims)
        assert refused.status_code == 403
        assert refused.headers["x-error-reason"] == "service_account_required"
    assert client.post(f"/api/{path}", json={}).status_code == 404


@pytest.mark.parametrize("path", ["campaign/series", "campaign/mosaic", "campaign/scene", "campaign/scenes"])
def test_rotas_de_campanha_sao_liberadas_somente_a_conta_de_servico(build, keys, path):
    client = build()

    def campaign(**claims):
        return client.post(f"/api/v2/{path}", json={}, headers=bearer(token(keys, **claims)))

    accepted = campaign(azp="tvi-api", preferred_username="service-account-tvi-api")
    assert accepted.status_code == 400
    assert accepted.headers["cache-control"] == "private, no-store"
    for claims in ({}, ADMIN, {"azp": "tvi-api", "preferred_username": "ana"}):
        refused = campaign(**claims)
        assert refused.status_code == 403
        assert refused.headers["x-error-reason"] == "service_account_required"
    assert client.post(f"/api/{path}", json={}).status_code == 404


@pytest.mark.parametrize("services, status", [("tvi-api", 422), ("outro-client", 403)])
def test_selecao_bdc_com_corpo_vazio_distingue_o_papel_de_servico(provider, keys, services, status):
    """É com essa chamada que a tvi-api separa o serviço sem a conferência da conta sem o papel."""
    from app.modules.bdc.selection_jobs import create_selection_router
    from app.v2.gateway import GatewayConfig, KeycloakGateway

    def untouched(*args):
        pytest.fail("O corpo vazio não pode enfileirar trabalho")

    app = FastAPI()
    app.include_router(create_selection_router(store_factory=untouched, enqueue=untouched), prefix="/api/bdc")
    app.add_middleware(
        KeycloakGateway, config=GatewayConfig.from_env({"TILES_V2_SERVICE_CLIENTS": services}),
        transport=httpx.MockTransport(provider.respond), monotonic=lambda: provider.now,
    )
    headers = bearer(token(keys, azp="tvi-api", preferred_username="service-account-tvi-api"))
    response = TestClient(app).post("/api/v2/bdc/selection-jobs", json={}, headers=headers)
    assert response.status_code == status
