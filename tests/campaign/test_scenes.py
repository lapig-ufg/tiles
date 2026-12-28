import pytest
from fastapi import HTTPException

from app.api import imagery
from app.cache.request_key import cached_image
from app.explore import owner
from app.utils.http import EarthEngineRateLimitedError
from tests.campaign.conftest import CAMPAIGN, SERVICE, digest, forget_images, metas, owned, platform
from tests.explore.fakes import PROJECT, TOKEN, Response, google_error
from tests.unit.test_cache_presence import S2_IMAGE, SCENE, png

X, Y, Z = 2974, 4480, 13
LANDSAT = {"layer": "landsat", "x": X, "y": Y, "z": Z, "imageId": SCENE}
SENTINEL = {"layer": "s2_harmonized", "x": X, "y": Y, "z": Z, "imageId": S2_IMAGE}
SCENES = [LANDSAT, SENTINEL]
MAPS = f"https://earthengine.googleapis.com/v1/projects/{PROJECT}/maps"
COMPUTE = f"https://earthengine.googleapis.com/v1/projects/{PROJECT}/value:compute"
RESTRICTED = google_error(429, "The project is in restricted mode", "RESOURCE_EXHAUSTED")
POINT = {"layer": "s2_harmonized", "lat": -16.68, "lon": -49.27, "start": "2020-06-01", "end": "2020-07-31"}
RAW = {"total": 3, "items": [
    {"id": S2_IMAGE, "time_start": 1593869551000, "cloud": 12.345, "SPACECRAFT_NAME": "Sentinel-2A",
     "MGRS_TILE": "22KGF"}]}


def path(body):
    return f"imagery/{body['layer']}/{body['x']}/{body['y']}/{body['z']}"


def scene(site, body, **options):
    return owned(site, "scene", body, **options)


def institutional(site, body, headers=SERVICE):
    return platform(site, path(body), {"imageId": body["imageId"]}, headers)


def stored(site, body):
    key = site.portal.call(cached_image, path(body), {"imageId": body["imageId"]}).keys[0]
    site.world.cache.local_cache.clear()
    return site.portal.call(site.world.cache.get_png, key)


def scenes(site, body=POINT, **options):
    return owned(site, "scenes", body, **options)


def catalog(site, body=POINT, headers=SERVICE):
    query = {key: value for key, value in body.items() if key != "layer"}
    return platform(site, f"imagery/{body['layer']}/catalog", query, headers)


@pytest.fixture
def expression(site, monkeypatch):
    """Expressão da lista no lugar da que o SDK montaria; a conta de serviço não pode calculá-la."""
    async def refused(*args, **kwargs):
        raise AssertionError("lista calculada pela conta de serviço")

    monkeypatch.setattr(imagery, "compute_value", refused)
    monkeypatch.setattr(imagery, "_point_to_region", lambda lat, lon, buffer: ("regiao", lat, lon, buffer))
    seen = []
    monkeypatch.setattr(imagery, "s2_catalog_expression", lambda *args: seen.append(args) or "cenas")
    site.google.results["cenas"] = RAW
    return seen


@pytest.mark.parametrize("body", SCENES, ids=["landsat", "sentinel"])
def test_cena_registra_o_mapa_na_conta_recebida(site, sem_plataforma, monkeypatch, body):
    def platform_builder(*args):
        raise AssertionError("mapa registrado pela conta de serviço")

    monkeypatch.setattr(imagery, "_create_s2_image_layer_sync", platform_builder)
    monkeypatch.setattr(imagery, "_create_landsat_image_layer_sync", platform_builder)
    response = scene(site, body)
    assert response.status_code == 200, response.text
    assert response.content == png()
    assert response.headers["x-cache"] == "MISS" and response.headers["x-image-id"] == body["imageId"]
    (url, options), = site.google.calls
    assert url == MAPS
    assert options["headers"] == {"Authorization": f"Bearer {TOKEN}", "X-Goog-User-Project": PROJECT}
    assert stored(site, body) == png()
    (download,) = site.world.fetches
    assert download["cached_url"].startswith(f"{MAPS}/") and download["own_quota"] is True
    assert site.google.orcamento.taken and not site.google.orcamento.shared


def test_cena_guardada_e_servida_sem_credencial(site, monkeypatch):
    assert institutional(site, LANDSAT).status_code == 200

    def refused(*args, **kwargs):
        raise AssertionError("pedido ao Earth Engine para imagem já guardada")

    monkeypatch.setattr(owner.requests, "post", refused)
    response = scene(site, LANDSAT, token="acesso-vencido-de-outra-hora")
    assert response.status_code == 200 and response.content == png()
    assert response.headers["x-cache"] == "HIT"
    assert len(site.world.fetches) == 1


def test_endereco_da_cena_nao_e_compartilhado(site):
    assert scene(site, LANDSAT).status_code == 200
    address = imagery._tile_meta_key("landsat", SCENE, "landsat-tvi-false")
    assert metas(site) == {f"meta:owner:{CAMPAIGN}:{digest(PROJECT)}:{address}"}
    assert not any(TOKEN in str(value) for value in site.world.store.values.values())

    forget_images(site)
    assert institutional(site, LANDSAT).status_code == 200
    assert len(site.world.builds) == 1, "a conta de serviço registra o próprio mapa"
    assert site.world.fetches[-1]["cached_url"].startswith("https://earthengine.test/")

    forget_images(site)
    assert scene(site, LANDSAT, project="projeto-de-outra-pessoa", token="ya29.outro").status_code == 200
    assert len(site.google.calls) == 2 and len(site.world.builds) == 1


@pytest.mark.parametrize("body", SCENES, ids=["landsat", "sentinel"])
def test_resposta_da_cena_igual_a_da_rota_institucional(site, body):
    ours = scene(site, body)
    forget_images(site)
    theirs = institutional(site, body)
    assert ours.status_code == theirs.status_code == 200 and ours.content == theirs.content
    for header in ("content-type", "cache-control", "x-cache", "x-image-id"):
        assert ours.headers[header] == theirs.headers[header]
    site.world.color = (20, 90, 160, 255)
    refreshed = scene(site, body, headers={**SERVICE, "X-Tile-Refresh": "1"})
    assert refreshed.headers["x-tile-refreshed"] == "1" and refreshed.content == png(color=site.world.color)


def test_recusa_devolve_motivo(site):
    site.google.answers.append(Response(429, RESTRICTED, {"Retry-After": "30"}))
    response = scene(site, LANDSAT)
    assert response.status_code == 429 and response.headers["x-error-reason"] == "project_restricted"
    assert response.headers["retry-after"]
    assert institutional(site, LANDSAT).status_code == 200


def test_cota_no_download_da_cena_devolve_motivo_e_espera(site):
    site.world.fetch_failures.append(EarthEngineRateLimitedError("limite", retry_after=7))
    response = scene(site, SENTINEL)
    assert response.status_code == 429 and response.headers["x-error-reason"] == "quota_exceeded"
    assert response.headers["retry-after"] == "7"
    assert stored(site, SENTINEL) is None
    assert institutional(site, LANDSAT).status_code == 200


def test_endereco_recusado_da_cena_e_registrado_de_novo_uma_vez(site):
    assert scene(site, LANDSAT).status_code == 200
    forget_images(site)
    site.world.fetch_failures.append(HTTPException(404, "Erro ao buscar recurso no Earth Engine"))
    assert scene(site, LANDSAT).status_code == 200
    assert len(site.google.calls) == 2 and len(site.world.fetches) == 3

    forget_images(site)
    site.world.fetch_failures.extend([HTTPException(404, "x"), HTTPException(404, "x")])
    response = scene(site, LANDSAT)
    assert response.status_code == 404 and response.headers["x-image-id"] == SCENE
    assert len(site.google.calls) == 3


def test_cena_invalida_tem_a_resposta_da_rota_institucional(site):
    body = {**LANDSAT, "imageId": "COPERNICUS/S2_HARMONIZED/de-outra-camada"}
    ours, theirs = scene(site, body), institutional(site, body)
    assert ours.status_code == theirs.status_code == 400
    assert not site.google.calls


def test_lista_de_cenas_calcula_na_conta_recebida(site, expression, sem_plataforma):
    response = scenes(site)
    assert response.status_code == 200, response.text
    query = {"lat": -16.68, "lon": -49.27, "start": "2020-06-01", "end": "2020-07-31",
             "bufferMeters": 1000, "sort": "date_asc", "maxCloud": 100}
    assert response.json() == imagery._format_catalog_response("s2_harmonized", RAW, query, 50, 0)
    assert response.headers["x-cache"] == "MISS"
    assert expression == [(("regiao", -16.68, -49.27, 1000), "2020-06-01", "2020-07-31", "date_asc", 100, 50, 0)]
    (url, options), = site.google.calls
    assert url == COMPUTE
    assert options["headers"] == {"Authorization": f"Bearer {TOKEN}", "X-Goog-User-Project": PROJECT}
    assert site.google.orcamento.taken and not site.google.orcamento.shared


def test_lista_guardada_serve_os_dois_caminhos(site, expression, monkeypatch):
    first = scenes(site)
    theirs = catalog(site)
    assert theirs.status_code == 200 and theirs.headers["x-cache"] == "HIT"
    assert theirs.json() == first.json()

    async def computed(*args, **kwargs):
        return RAW

    monkeypatch.setattr(imagery, "compute_value", computed)
    other = {**POINT, "limit": 10}
    assert catalog(site, other).headers["x-cache"] == "MISS"

    def refused(*args, **kwargs):
        raise AssertionError("pedido ao Earth Engine para lista já guardada")

    monkeypatch.setattr(owner.requests, "post", refused)
    ours = scenes(site, other, token="acesso-vencido-de-outra-hora")
    assert ours.status_code == 200 and ours.headers["x-cache"] == "HIT"
    assert ours.json() == catalog(site, other).json()


def test_lista_recusada_devolve_motivo(site, expression):
    site.google.results.clear()
    site.google.answers.append(Response(403, google_error(403, "denied", "PERMISSION_DENIED", "USER_PROJECT_DENIED")))
    response = scenes(site)
    assert response.status_code == 422
    assert response.headers["x-error-reason"] == "project_permission_denied"
    assert not metas(site)


def test_lista_landsat_sem_colecao_no_periodo_vem_vazia(site, expression, monkeypatch):
    monkeypatch.setattr(imagery, "landsat_catalog_expression", lambda *args: None)
    response = scenes(site, {**POINT, "layer": "landsat"})
    assert response.status_code == 200 and response.json()["total"] == 0 and response.json()["items"] == []
    assert not site.google.calls


def test_pedido_invalido_da_lista_tem_a_resposta_da_rota_institucional(site, expression):
    body = {**POINT, "start": "2020-07-31", "end": "2020-06-01"}
    ours, theirs = scenes(site, body), catalog(site, body)
    assert ours.status_code == theirs.status_code == 400
    body = {**POINT, "visparam": "nao-existe"}
    assert scenes(site, body).status_code == catalog(site, body).status_code == 400
    assert not site.google.calls
