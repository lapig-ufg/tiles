"""Sem responsável válido, a campanha continua recebendo o que já está guardado, e nada é gerado."""
import pytest

from app.api import layers
from tests.campaign import test_mosaic, test_scenes, test_thumbnail
from tests.campaign.conftest import metas, owned, stored_only
from tests.campaign.test_thumbnail import point  # noqa: F401
from tests.unit.test_cache_presence import png

X, Y, Z = test_mosaic.X, test_mosaic.Y, test_mosaic.Z
MOSAIC = ("mosaic", test_mosaic.LANDSAT)
SCENE = ("scene", test_scenes.LANDSAT)
IMAGES = [MOSAIC, SCENE]
IDS = ["mosaico", "cena"]


def refused(response):
    return response.status_code == 409 and response.headers["x-error-reason"] == "credential_required"


@pytest.mark.parametrize("route, body", IMAGES, ids=IDS)
def test_imagem_guardada_e_entregue_sem_credencial(site, route, body):
    assert owned(site, route, body).status_code == 200
    calls, fetches = len(site.google.calls), len(site.world.fetches)
    response = stored_only(site, route, body)
    assert response.status_code == 200 and response.content == png()
    assert len(site.google.calls) == calls and len(site.world.fetches) == fetches


@pytest.mark.parametrize("route, body", IMAGES, ids=IDS)
def test_imagem_nova_sem_credencial_e_recusada_sem_gerar(site, sem_plataforma, monkeypatch, route, body):
    async def platform(*args):
        raise AssertionError("mapa registrado pela conta de serviço")

    monkeypatch.setattr(layers, "_run_ee_builder", platform)
    response = stored_only(site, route, body)
    assert refused(response), response.text
    assert response.headers["cache-control"] == "no-store"
    assert not site.google.calls and not site.world.fetches and not metas(site)


@pytest.mark.parametrize("route, body", IMAGES, ids=IDS)
def test_mapa_ja_registrado_nao_gera_imagem_sem_credencial(site, route, body):
    assert owned(site, route, body).status_code == 200
    calls, fetches = len(site.google.calls), len(site.world.fetches)
    assert refused(stored_only(site, route, {**body, "x": X + 1}))
    assert len(site.google.calls) == calls and len(site.world.fetches) == fetches


@pytest.mark.parametrize("case", [test_thumbnail.LANDSAT, test_thumbnail.LANDSAT_SCENE], ids=IDS)
def test_miniatura_guardada_e_entregue_e_a_nova_recusada(site, point, case):  # noqa: F811
    route, body, _ = case
    here = {**body, "x": X, "y": Y, "z": Z}
    assert owned(site, route, here).status_code == 200
    calls, downloads = len(site.google.calls), len(point.thumbnails)
    kept = stored_only(site, route, here)
    assert kept.status_code == 200 and kept.content
    # A peça vizinha sai da mesma miniatura guardada; outra janela pede uma miniatura nova.
    assert stored_only(site, route, {**here, "x": X + 1}).status_code == 200
    assert refused(stored_only(site, route, {**here, "half_window": here["half_window"] + 1000}))
    assert len(site.google.calls) == calls and len(point.thumbnails) == downloads


@pytest.mark.parametrize("route, body", [
    ("series", {"sensor": "landsat", "index": "ndvi", "lat": -16.68, "lon": -49.27}),
    ("scenes", test_scenes.POINT),
], ids=["séries", "lista de cenas"])
def test_calculo_sem_imagem_guardada_exige_a_credencial(site, sem_plataforma, route, body):
    response = stored_only(site, route, body)
    assert response.status_code == 400
    assert not site.google.calls
