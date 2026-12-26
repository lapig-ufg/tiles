import time

import httpx
import pytest
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.testclient import TestClient

from tests.v2.test_auth import keys, provider
from tests.v2.test_gateway import bearer, token

__all__ = ["keys", "provider"]

GRANT = "/api/v2/tile-grant"
COLLECTIONS = {"collections": [
    {"name": "landsat", "year": list(range(1980, 2100)), "period": ["WET", "DRY", "MONTH"],
     "visparam": ["landsat-tvi-false", "landsat-apagada", "tvi-red"]},
    {"name": "s2_harmonized", "year": [2017, 2018], "period": ["WET"], "visparam": ["tvi-red", "apagada"]},
    {"name": "outra", "year": [2020], "period": ["WET"], "visparam": ["tvi-red"]},
]}


@pytest.fixture
def client(provider, monkeypatch):
    from app.api import tile_grant
    from app.v2.gateway import GatewayConfig, KeycloakGateway

    class Capabilities:
        async def get_capabilities(self):
            return COLLECTIONS

    async def visparams():
        return {"landsat-tvi-false": {}, "tvi-red": {}}

    monkeypatch.setattr(tile_grant, "get_capabilities_provider", Capabilities)
    monkeypatch.setattr(tile_grant, "get_visparams", visparams)
    app = FastAPI()
    app.include_router(tile_grant.router)
    app.add_middleware(CORSMiddleware, allow_origins=["https://tvi.test"], allow_credentials=True)
    app.add_middleware(
        KeycloakGateway, config=GatewayConfig.from_env({}),
        transport=httpx.MockTransport(provider.respond), monotonic=lambda: provider.now,
    )
    return TestClient(app)


def test_permissao_traz_o_que_a_rota_de_imagem_aceita(client, keys):
    response = client.get(GRANT, headers={**bearer(token(keys, sub="ana")), "Origin": "https://tvi.test"})
    assert response.status_code == 200
    body = response.json()
    assert body["person"] == "ana"
    assert body["imagesPerMinute"] == 50000 and body["unlimited"] is False
    assert set(body["layers"]) == {"landsat", "s2_harmonized"}
    landsat = body["layers"]["landsat"]
    assert landsat["visParams"] == ["landsat-tvi-false"]
    assert landsat["years"] == {"start": 1984, "end": time.gmtime().tm_year + 1}
    assert landsat["periods"] == ["WET", "DRY", "MONTH"]
    assert body["layers"]["s2_harmonized"] == {
        "years": {"start": 2017, "end": 2018}, "periods": ["WET"], "visParams": ["tvi-red"]}
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["access-control-allow-origin"] == "https://tvi.test"
    assert response.headers["vary"] == "Origin"


def test_permissao_informa_quanto_resta_do_token(client, keys):
    now = int(time.time())
    remaining = client.get(GRANT, headers=bearer(token(keys, iat=now - 60, exp=now + 10))).json()["tokenSeconds"]
    assert 35 < remaining <= 40  # inclui a tolerância de relógio da entrada da V2
    expired = client.get(GRANT, headers=bearer(token(keys, iat=now - 60, exp=now - 10))).json()["tokenSeconds"]
    assert 15 < expired <= 20


def test_conta_de_servico_nao_conta_como_uma_pessoa(client, keys):
    service = token(keys, azp="tvi-api", preferred_username="service-account-tvi-api")
    assert client.get(GRANT, headers=bearer(service)).json()["unlimited"] is True


def test_permissao_exige_token_valido(client, keys):
    assert client.get(GRANT).status_code == 401
    assert client.get(GRANT, headers=bearer(token(keys, exp=1))).status_code == 401
    assert client.get(GRANT, headers=bearer(token(keys, azp="outro"))).status_code == 403
    assert client.get("/api/tile-grant").status_code == 404
