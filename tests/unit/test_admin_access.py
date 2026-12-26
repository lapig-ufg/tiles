import asyncio
import hashlib
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from app.core import auth


def test_senha_exige_registro_e_valor():
    digest = hashlib.sha256(b"segredo").hexdigest()
    assert auth.password_matches("segredo", "segredo")
    assert auth.password_matches(digest, "segredo")
    assert auth.password_matches("sénha", "sénha")
    for stored, given in (("", ""), (None, ""), (None, "x"), ("segredo", ""), ("segredo", "outro"), (digest, digest)):
        assert not auth.password_matches(stored, given)


@pytest.mark.parametrize("record, status", [
    ({"role": "super-admin"}, 401),
    ({"role": "super-admin", "password": ""}, 401),
    ({"role": "super-admin", "password": "segredo"}, 200),
    ({"role": "viewer", "password": "segredo"}, 403),
])
def test_rotas_do_pool_exigem_administrador(monkeypatch, record, status):
    from app.api import gee_admin

    class Users:
        def find(self, query):
            assert query["active"] == {"$ne": False}
            return self

        async def to_list(self, length=None):
            return [{"username": "ana", **record}]

    class Pool:
        def get_metrics(self):
            return {}

    monkeypatch.setattr(auth, "get_users_collection", AsyncMock(return_value=Users()))
    monkeypatch.setattr(gee_admin, "_get_pool", Pool)
    app = FastAPI()
    app.include_router(gee_admin.router)
    client = TestClient(app)
    password = "segredo" if record.get("password") else ""
    assert client.get("/admin/gee/pool", auth=("ana", password)).status_code == status
    for method, path in (("GET", "pool"), ("GET", "workers"), ("POST", "reload"), ("POST", "cooldown/conta")):
        assert client.request(method, f"/admin/gee/{path}").status_code == 401


def test_recarga_de_capacidades_exige_administrador():
    from app.api.capabilities import router

    route = next(r for r in router.routes if isinstance(r, APIRoute) and r.path.endswith("/admin/refresh"))
    assert auth.verify_admin in [dependency.call for dependency in route.dependant.dependencies]


@pytest.mark.parametrize("environment, allowed", [("development", True), ("production", False), (None, False)])
def test_monitor_so_dispensa_credencial_em_desenvolvimento_declarado(monkeypatch, environment, allowed):
    from types import SimpleNamespace

    from app.api import cache

    monkeypatch.setattr(cache, "settings", {} if environment is None else {"TILES_ENV": environment})
    socket = SimpleNamespace(query_params={}, headers={})
    assert asyncio.run(cache._validate_ws_auth(socket)) is allowed


def test_registro_mantem_cada_mensagem_em_uma_linha():
    from app.core.config import logger

    lines = []
    sink = logger.add(lines.append, format="{message}")
    try:
        logger.info("visparam={}", "x\r\n[ forjada ]\u2028\x1b[31m")
    finally:
        logger.remove(sink)
    assert lines == ["visparam=x\\r\\n[ forjada ]\\u2028\\x1b[31m\n"]


@pytest.mark.parametrize("layer, image, accepted", [
    ("s2_harmonized", "COPERNICUS/S2_HARMONIZED/20240703T133839_20240703T133840_T22KFG", True),
    ("landsat", "LANDSAT/LC08/C02/T1_L2/LC08_223071_20240703", True),
    ("landsat", "COPERNICUS/S2_HARMONIZED/20240703T133839_20240703T133840_T22KFG", False),
    ("s2_harmonized", "projects/outra-equipe/assets/privado", False),
    ("s2_harmonized", "users/fulano/privado", False),
    ("s2_harmonized", "COPERNICUS/S2_HARMONIZED/../../projects/x", False),
    ("landsat", "LANDSAT/LC08/C02/T1_L2/LC08_223071_20240703\n", False),
])
def test_imagem_restrita_ao_catalogo_publico_da_camada(layer, image, accepted):
    from fastapi import HTTPException

    from app.api.imagery import _validate_image_id

    if accepted:
        assert _validate_image_id(layer, image) == image
    else:
        with pytest.raises(HTTPException):
            _validate_image_id(layer, image)


def test_implantacao_nao_contem_credenciais():
    from pathlib import Path

    import yaml

    text = Path("config/swarm/prod.compose.yml").read_text()
    stack = yaml.safe_load(text)

    def values(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if key in ("S3_ACCESS_KEY", "S3_SECRET_KEY"):
                    yield value
                yield from values(value)
        elif isinstance(node, list):
            for value in node:
                if isinstance(value, str) and value.startswith("--basic-auth="):
                    yield value.removeprefix("--basic-auth=")
                yield from values(value)

    found = list(values(stack))
    assert found and all(value.startswith("${") and ":?" in value for value in found)


@pytest.mark.parametrize("headers, status", [
    ({}, 200),
    ({"Sec-Fetch-Site": "same-origin"}, 200),
    ({"Sec-Fetch-Site": "none"}, 200),
    ({"Origin": "http://testserver"}, 200),
    ({"Sec-Fetch-Site": "cross-site"}, 403),
    ({"Sec-Fetch-Site": "same-site"}, 403),
    ({"Origin": "https://outro.lapig.iesa.ufg.br"}, 403),
    ({"Origin": "null"}, 403),
])
def test_credencial_do_navegador_so_vale_na_propria_origem(monkeypatch, headers, status):
    class Users:
        def find(self, query):
            assert query["active"] == {"$ne": False}
            return self

        async def to_list(self, length=None):
            return [{"username": "ana", "role": "super-admin", "password": "segredo"}]

    monkeypatch.setattr(auth, "get_users_collection", AsyncMock(return_value=Users()))
    app = FastAPI(dependencies=[auth.SuperAdminRequired])
    app.post("/purge")(lambda: {})
    assert TestClient(app).post("/purge", auth=("ana", "segredo"), headers=headers).status_code == status


def test_monitor_recusa_pagina_de_outra_origem(monkeypatch):
    from types import SimpleNamespace

    from app.api import cache
    from app.core import mongodb

    record = {"username": "ana", "password": "segredo", "role": "super-admin", "type": "admin"}
    users = SimpleNamespace(find_one=AsyncMock(return_value=record))
    monkeypatch.setattr(cache, "settings", {})
    monkeypatch.setattr(mongodb, "get_database", lambda: SimpleNamespace(users=users))
    query = {"username": "ana", "password": "segredo"}

    def allowed(headers):
        return asyncio.run(cache._validate_ws_auth(SimpleNamespace(query_params=query, headers=headers)))

    assert allowed({"host": "tiles.test"})
    assert not allowed({"host": "tiles.test", "origin": "https://outro.test"})
