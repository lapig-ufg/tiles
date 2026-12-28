import hashlib
from datetime import datetime
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.api import campaign, layers
from app.campaign import maps
from app.cache import cache as facade
from app.cache.request_key import cached_image
from app.core.gee_admission import GoogleAdmissionError
from app.core.metrics import campaign_requests_total
from app.explore import owner
from app.utils.http import EarthEngineRateLimitedError
from app.v2.gateway import Principal
from tests.campaign.conftest import CAMPAIGN, SERVICE
from tests.explore.fakes import PROJECT, TOKEN, Response, Visualized, captured_log, credential, google_error
from tests.unit.test_cache_presence import DRY, png, settle, world

__all__ = ["world"]

X, Y, Z = 2974, 4480, 13
LANDSAT = {"layer": "landsat", "x": X, "y": Y, "z": Z, **DRY}
SENTINEL = {"layer": "s2_harmonized", "x": X, "y": Y, "z": Z, "period": "DRY", "year": 2020, "visparam": "tvi-red"}
MOSAICS = [LANDSAT, SENTINEL]
OUTRO_PROJETO = "projeto-de-outra-pessoa"
MAPS = f"https://earthengine.googleapis.com/v1/projects/{PROJECT}/maps"
RESTRICTED = google_error(429, "The project is in restricted mode", "RESOURCE_EXHAUSTED")


def digest(project):
    return hashlib.sha256(project.encode()).hexdigest()[:12]


def query(body):
    return {key: value for key, value in body.items() if key not in ("layer", "x", "y", "z")}


def path(body):
    return f"layers/{body['layer']}/{body['x']}/{body['y']}/{body['z']}"


@pytest.fixture
def site(world, google, monkeypatch):
    """Rotas de campanha e rotas da conta de serviço sobre o mesmo cache."""
    world.fetches, world.fetch_failures = [], []
    fetch = layers.fetch_tile_with_rotation

    async def recorded(**options):
        world.fetches.append(options)
        if world.fetch_failures:
            raise world.fetch_failures.pop(0)
        return await fetch(**options)

    monkeypatch.setattr(layers, "fetch_tile_with_rotation", recorded)
    monkeypatch.setattr(maps, "mosaic_image", lambda *args: (Visualized(), {}))
    app = FastAPI()
    app.include_router(layers.router, prefix="/api/layers")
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


def mosaic(site, body, *, token=TOKEN, project=PROJECT, campaign_id=CAMPAIGN, headers=SERVICE):
    payload = {"credential": credential(token, project), "campaign": campaign_id, **body}
    response = site.post("/api/campaign/mosaic", json=payload, headers=headers)
    site.portal.call(settle, site.world)
    return response


def institutional(site, body, headers=SERVICE):
    response = site.get(f"/api/{path(body)}", params=query(body), headers=headers)
    site.portal.call(settle, site.world)
    return response


def keys(site, body):
    return site.portal.call(cached_image, path(body), query(body)).keys


def stored(site, body):
    site.world.cache.local_cache.clear()
    return site.portal.call(site.world.cache.get_png, keys(site, body)[0])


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


@pytest.mark.parametrize("body", MOSAICS, ids=["landsat", "sentinel"])
def test_peca_nova_registra_o_mapa_na_conta_recebida(site, sem_plataforma, monkeypatch, body):
    async def platform(*args):
        raise AssertionError("mapa registrado pela conta de serviço")

    monkeypatch.setattr(layers, "_run_ee_builder", platform)
    response = mosaic(site, body)
    assert response.status_code == 200, response.text
    assert response.content == png()
    (url, options), = site.google.calls
    assert url == MAPS
    assert options["headers"] == {"Authorization": f"Bearer {TOKEN}", "X-Goog-User-Project": PROJECT}
    assert stored(site, body) == png()
    (download,) = site.world.fetches
    assert download["cached_url"].startswith(f"https://earthengine.googleapis.com/v1/projects/{PROJECT}/maps/")
    assert download["own_quota"] is True
    assert site.google.orcamento.taken and not site.google.orcamento.shared


def test_peca_guardada_e_servida_sem_tocar_na_credencial(site, monkeypatch):
    assert institutional(site, LANDSAT).status_code == 200
    builds = len(site.world.builds)

    def refused(*args, **kwargs):
        raise AssertionError("pedido ao Earth Engine para imagem já guardada")

    monkeypatch.setattr(owner.requests, "post", refused)
    response = mosaic(site, LANDSAT, token="acesso-vencido-de-outra-hora")
    assert response.status_code == 200
    assert response.content == png()
    assert len(site.world.builds) == builds and len(site.world.fetches) == 1


def test_endereco_do_mapa_nao_e_compartilhado(site):
    assert mosaic(site, LANDSAT).status_code == 200
    address = keys(site, LANDSAT)[0].split("/")[0]
    (key,) = metas(site)
    assert key.startswith(f"meta:owner:{CAMPAIGN}:{digest(PROJECT)}:{address}")
    assert not any(TOKEN in str(value) for value in site.world.store.values.values())

    forget_images(site)
    assert institutional(site, LANDSAT).status_code == 200
    assert len(site.world.builds) == 1, "a conta de serviço registra o próprio mapa"
    assert site.world.fetches[-1]["cached_url"].startswith("https://earthengine.test/")
    assert site.world.fetches[-1]["own_quota"] is False


def test_mapa_da_conta_de_servico_nao_serve_a_campanha(site):
    assert institutional(site, LANDSAT).status_code == 200
    forget_images(site)
    assert mosaic(site, LANDSAT).status_code == 200
    assert len(site.google.calls) == 1
    assert site.world.fetches[-1]["cached_url"].startswith(f"https://earthengine.googleapis.com/v1/projects/{PROJECT}/")


def test_troca_de_responsavel_nao_reaproveita_o_mapa(site):
    site.google.answers.extend([
        Response(200, {"name": f"projects/{PROJECT}/maps/primeiro"}),
        Response(200, {"name": f"projects/{OUTRO_PROJETO}/maps/segundo"}),
    ])
    assert mosaic(site, LANDSAT).status_code == 200
    forget_images(site)
    assert mosaic(site, LANDSAT, token="ya29.acesso-do-novo-responsavel", project=OUTRO_PROJETO).status_code == 200
    (_, first), (url, second) = site.google.calls
    assert url == f"https://earthengine.googleapis.com/v1/projects/{OUTRO_PROJETO}/maps"
    assert second["headers"]["Authorization"] == "Bearer ya29.acesso-do-novo-responsavel"
    assert site.world.fetches[-1]["cached_url"].endswith("maps/segundo/tiles/{z}/{x}/{y}")


def test_mesmo_responsavel_reaproveita_o_mapa_enquanto_vale(site):
    assert mosaic(site, LANDSAT).status_code == 200
    forget_images(site)
    assert mosaic(site, LANDSAT).status_code == 200
    assert len(site.google.calls) == 1 and len(site.world.fetches) == 2


def test_outra_campanha_do_mesmo_projeto_registra_o_proprio_mapa(site):
    assert mosaic(site, LANDSAT).status_code == 200
    forget_images(site)
    assert mosaic(site, LANDSAT, campaign_id="7c1d2b9a-0b4e-4f5a-8a6d-3e2f1a0b9c8d").status_code == 200
    assert len(site.google.calls) == 2


def test_recusa_do_responsavel_nao_abre_o_disjuntor(site, monkeypatch):
    seen = []

    async def record(*args):
        seen.append("falha")

    async def consulted():
        seen.append("consulta")
        return False

    breaker = SimpleNamespace(is_open=consulted, record_success=record, record_failure=record)
    monkeypatch.setattr(layers, "get_ee_circuit_breaker", lambda: breaker)
    for _ in range(5):
        site.google.answers.append(Response(429, RESTRICTED, {"Retry-After": "30"}))
        response = mosaic(site, LANDSAT)
        assert response.status_code == 429
        assert response.headers["x-error-reason"] == "project_restricted"
    assert response.headers["retry-after"]
    assert seen == []
    assert institutional(site, LANDSAT).status_code == 200


@pytest.mark.parametrize("body", MOSAICS, ids=["landsat", "sentinel"])
def test_resposta_igual_a_da_rota_institucional(site, body):
    ours = mosaic(site, body)
    forget_images(site)
    theirs = institutional(site, body)
    assert ours.status_code == theirs.status_code == 200
    assert ours.content == theirs.content
    for header in ("content-type", "cache-control"):
        assert ours.headers[header] == theirs.headers[header]
    assert "x-tile-status" not in ours.headers and "x-tile-refreshed" not in ours.headers


def test_refazer_gera_de_novo_e_avisa(site):
    assert mosaic(site, LANDSAT).status_code == 200
    site.world.color = (20, 90, 160, 255)
    response = mosaic(site, LANDSAT, headers={**SERVICE, "X-Tile-Refresh": "1"})
    assert response.status_code == 200 and response.headers["x-tile-refreshed"] == "1"
    assert response.content == png(color=site.world.color)
    assert len(site.google.calls) == 2


def test_periodo_sem_imagem_devolve_a_marca_de_ausencia(site):
    from tests.unit.test_tile_refresh import mark_absent

    mark_absent(site.world, keys(site, LANDSAT)[0])
    ours, theirs = mosaic(site, LANDSAT), institutional(site, LANDSAT)
    assert ours.status_code == theirs.status_code == 200
    assert ours.headers["x-tile-status"] == theirs.headers["x-tile-status"] == "no_data"
    assert ours.content == theirs.content
    assert not site.google.calls


def test_endereco_recusado_e_registrado_de_novo_uma_vez(site):
    assert mosaic(site, LANDSAT).status_code == 200
    forget_images(site)
    site.world.fetch_failures.append(HTTPException(404, "Erro ao buscar recurso no Earth Engine"))
    assert mosaic(site, LANDSAT).status_code == 200
    assert len(site.google.calls) == 2 and len(site.world.fetches) == 3

    forget_images(site)
    site.world.fetch_failures.extend([HTTPException(404, "x"), HTTPException(404, "x")])
    assert mosaic(site, LANDSAT).status_code == 404
    assert len(site.google.calls) == 3


def test_pedido_invalido_tem_a_resposta_da_rota_institucional(site):
    body = {**LANDSAT, "visparam": "nao-existe"}
    ours, theirs = mosaic(site, body), institutional(site, body)
    assert ours.status_code == theirs.status_code
    assert ours.headers.get("x-error-reason") == theirs.headers.get("x-error-reason")
    assert not site.google.calls


def test_composicao_invalida_do_landsat_e_recusada_como_na_rota_institucional(site):
    body = {**LANDSAT, "compositeMode": "MEDIAN"}
    ours, theirs = mosaic(site, body), institutional(site, body)
    assert ours.status_code == theirs.status_code
    assert ours.headers.get("x-error-reason") == theirs.headers.get("x-error-reason")
    assert not site.google.calls


def test_endereco_guardado_traz_a_data(site):
    assert mosaic(site, LANDSAT).status_code == 200
    (key,) = [key for key in metas(site) if key.startswith("meta:owner:")]
    meta = site.portal.call(facade.get_meta, key.removeprefix("meta:"))
    assert meta["url"].startswith(MAPS) and datetime.fromisoformat(meta["date"])


@pytest.mark.parametrize("failure, reason, wait", [
    (EarthEngineRateLimitedError("limite", retry_after=7), "quota_exceeded", "7"),
    (GoogleAdmissionError(12, "project_restricted"), "project_restricted", "12"),
    (GoogleAdmissionError(30, "cooldown"), "quota_exceeded", "30"),
], ids=["429 repetido", "projeto restrito", "pausa da cota"])
def test_recusa_no_download_devolve_motivo_e_espera(site, failure, reason, wait):
    site.world.fetch_failures.append(failure)
    response = mosaic(site, LANDSAT)
    assert response.status_code == 429
    assert response.headers["x-error-reason"] == reason and response.headers["retry-after"] == wait
    assert "no-store" in response.headers["cache-control"]
    assert stored(site, LANDSAT) is None


def test_contagem_separa_peca_guardada_de_peca_gerada(site):
    def count(result, reason=""):
        return campaign_requests_total.labels("mosaic", result, reason)._value.get()

    before = count("generated"), count("cached"), count("refused", "quota_exceeded")
    assert mosaic(site, LANDSAT).status_code == 200
    assert mosaic(site, LANDSAT).status_code == 200
    site.world.fetch_failures.append(EarthEngineRateLimitedError("limite", retry_after=7))
    assert mosaic(site, SENTINEL).status_code == 429
    after = count("generated"), count("cached"), count("refused", "quota_exceeded")
    assert [b - a for a, b in zip(before, after)] == [1, 1, 1]


def test_periodo_invalido_do_sentinel_e_recusado_antes_do_google(site):
    response = mosaic(site, {**SENTINEL, "period": "ANUAL"})
    assert response.status_code == 400 and TOKEN not in response.text
    assert not site.google.calls


@pytest.mark.parametrize("failure", [
    HTTPException(500, "Erro ao buscar recurso no Earth Engine"), RuntimeError("falha sem tratamento"),
], ids=["falha do download", "falha inesperada"])
def test_credencial_nao_aparece_no_registro_de_uma_falha(site, failure):
    site.world.fetch_failures.append(failure)
    with captured_log() as lines:
        response = mosaic(site, LANDSAT)
    assert response.status_code == 500
    assert lines and TOKEN not in "".join(str(line) for line in lines) and TOKEN not in response.text
