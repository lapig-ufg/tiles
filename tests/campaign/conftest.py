"""Chamador, Google e conta de serviço simulados para as rotas de campanha."""
import hashlib

import ee
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.explore import owner
from app.utils import ee_compute
from app.v2.gateway import Principal
from tests.explore.fakes import PROJECT, TOKEN, Response, Visualized, coordinator, credential
from tests.unit.test_cache_presence import settle, world

__all__ = ["world"]

CAMPAIGN = "2f0c0a3e-6f0b-4b7e-9d53-0d2a7b1c9e11"
CALLERS = {"service": Principal("tvi-api", "s", False, True), "user": Principal("tvi-app", "u", False),
           "admin": Principal("tvi-app", "a", True)}
SERVICE = {"X-Test-Caller": "service"}


def client():
    from app.api import campaign

    app = FastAPI()

    @app.middleware("http")
    async def identify(request, call_next):
        caller = CALLERS.get(request.headers.get("x-test-caller"))
        if caller:
            request.scope.setdefault("state", {})["principal"] = caller
        return await call_next(request)

    app.include_router(campaign.router, prefix="/api/campaign")
    return TestClient(app)


def post(route, body, headers=SERVICE, token=TOKEN, project=PROJECT, campaign=CAMPAIGN):
    payload = {"credential": credential(token, project), "campaign": campaign, **body}
    return client().post(f"/api/campaign/{route}", json=payload, headers=headers)


@pytest.fixture
def sem_plataforma(monkeypatch):
    """Qualquer chamada cobrada pela conta de serviço do processo derruba o teste."""

    def refused(*args, **kwargs):
        raise AssertionError("chamada ao Earth Engine pela conta de serviço")

    async def refused_async(*args, **kwargs):
        raise AssertionError("cálculo no Earth Engine pela conta de serviço")

    for name in ("getMapId", "computeValue", "getThumbId"):
        monkeypatch.setattr(ee.data, name, refused, raising=False)
    for name in ("compute_value", "compute_parallel"):
        monkeypatch.setattr(ee_compute, name, refused_async)


@pytest.fixture
def orcamento(monkeypatch):
    """Admissão simulada que registra de qual orçamento cada chamada saiu."""
    controller = coordinator(monkeypatch)
    taken = []
    acquire = controller.acquire

    def recorded(**options):
        taken.append(options)
        return acquire(**options)

    monkeypatch.setattr(controller, "acquire", recorded)
    return type("Orcamento", (), {
        "taken": taken,
        "shared": property(lambda self: [options for options in taken if not options.get("own_quota")]),
    })()


@pytest.fixture
def google(monkeypatch, orcamento):
    """Respostas do Earth Engine aos pedidos feitos com a credencial recebida."""
    calls, answers, results = [], [], {}

    def answer(url, **options):
        calls.append((url, options))
        # Cálculos paralelos chegam em qualquer ordem: a resposta de cada um é escolhida pela expressão.
        expression = options["json"]["expression"]["expressao"]
        if expression in results:
            return Response(200, {"result": results[expression]})
        return answers.pop(0) if answers else Response(200, {"name": f"projects/{PROJECT}/maps/abc", "result": None})

    monkeypatch.setattr(owner.requests, "post", answer)
    monkeypatch.setattr(ee.serializer, "encode", lambda value, **options: {"expressao": str(value)})
    return type("Google", (), {"calls": calls, "answers": answers, "results": results, "orcamento": orcamento})


@pytest.fixture
def site(world, google, monkeypatch):
    """Rotas de campanha e rotas da conta de serviço sobre o mesmo cache."""
    from app.api import campaign, imagery, layers
    from app.campaign import maps

    world.fetches, world.fetch_failures = [], []
    fetch = layers.fetch_tile_with_rotation
    grouped = {}

    # A lista de cenas é guardada em grupo com teto de entradas, que o Redis simulado não traz.
    async def zadd(index, members):
        grouped.setdefault(index, {}).update(members)

    async def zcard(index):
        return len(grouped.get(index, {}))

    world.store.zadd, world.store.zcard = zadd, zcard

    async def recorded(**options):
        world.fetches.append(options)
        if world.fetch_failures:
            raise world.fetch_failures.pop(0)
        return await fetch(**options)

    monkeypatch.setattr(layers, "fetch_tile_with_rotation", recorded)
    monkeypatch.setattr(imagery, "fetch_tile_with_rotation", recorded)
    monkeypatch.setattr(maps, "mosaic_image", lambda *args: (Visualized(), {}))
    monkeypatch.setattr(imagery, "scene_image", lambda *args: (Visualized(), {}), raising=False)
    app = FastAPI()
    app.include_router(layers.router, prefix="/api/layers")
    app.include_router(imagery.router, prefix="/api/imagery")
    app.include_router(campaign.router, prefix="/api/campaign")

    @app.middleware("http")
    async def gateway(request, call_next):
        caller = request.headers.get("x-test-caller")
        if caller:
            request.scope.setdefault("state", {})["principal"] = Principal(
                "tvi-api", caller, caller == "admin", caller == "service")
        return await call_next(request)

    with TestClient(app) as client:
        client.world, client.google = world, google
        yield client


def owned(site, route, body, *, token=TOKEN, project=PROJECT, campaign=CAMPAIGN, headers=SERVICE):
    payload = {"credential": credential(token, project), "campaign": campaign, **body}
    response = site.post(f"/api/campaign/{route}", json=payload, headers=headers)
    site.portal.call(settle, site.world)
    return response


def stored_only(site, route, body, *, campaign=CAMPAIGN, headers=SERVICE):
    """Pedido da API quando não há responsável válido: só a imagem já guardada pode responder."""
    response = site.post(f"/api/campaign/{route}", json={"campaign": campaign, **body}, headers=headers)
    site.portal.call(settle, site.world)
    return response


def platform(site, path, query, headers=SERVICE):
    response = site.get(f"/api/{path}", params=query, headers=headers)
    site.portal.call(settle, site.world)
    return response


def digest(project):
    return hashlib.sha256(project.encode()).hexdigest()[:12]


def forget_images(site):
    """Apaga as imagens guardadas e mantém os endereços de mapa."""
    world = site.world
    world.storage.objects.clear()
    world.cache.local_cache.clear()
    for values in (world.store.values, world.store.hashes):
        for key in [key for key in values if not key.startswith("meta:")]:
            del values[key]


def metas(site):
    return {key for key in site.world.store.values if key.startswith("meta:")}
