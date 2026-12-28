import io

import pytest
from PIL import Image

from app.cache.request_key import cached_image
from app.explore import owner
from app.modules.inspace import service as inspace
from app.utils.http import EarthEngineRateLimitedError
from tests.campaign.conftest import SERVICE, owned, platform
from tests.explore.fakes import PROJECT, TOKEN, Response, google_error
from tests.unit.test_cache_presence import DRY, POINT, S2_IMAGE, SCENE, png

X, Y, Z = 2974, 4480, 13
THUMBNAILS = f"https://earthengine.googleapis.com/v1/projects/{PROJECT}/thumbnails"
NAME = f"projects/{PROJECT}/thumbnails/abc"
RESTRICTED = google_error(429, "The project is in restricted mode", "RESOURCE_EXHAUSTED")
LANDSAT = ("mosaic", {"layer": "landsat", **DRY, **POINT}, f"layers/landsat/{X}/{Y}/{Z}")
SENTINEL = ("mosaic", {"layer": "s2_harmonized", "period": "DRY", "year": 2020, "visparam": "tvi-red", **POINT},
            f"layers/s2_harmonized/{X}/{Y}/{Z}")
LANDSAT_SCENE = ("scene", {"layer": "landsat", "imageId": SCENE, **POINT}, f"imagery/landsat/{X}/{Y}/{Z}")
SENTINEL_SCENE = ("scene", {"layer": "s2_harmonized", "imageId": S2_IMAGE, "visparam": "tvi-red", **POINT},
                  f"imagery/s2_harmonized/{X}/{Y}/{Z}")
CASES = [LANDSAT, SENTINEL, LANDSAT_SCENE, SENTINEL_SCENE]
IDS = ["mosaico landsat", "mosaico sentinel", "cena landsat", "cena sentinel"]


@pytest.fixture
def point(site, monkeypatch):
    """Miniatura simulada para os dois caminhos, do tamanho da janela pedida."""
    world = site.world
    world.windows, world.thumbnails, world.blank = [], [], False

    def expression(layer, window, *args):
        world.windows.append(window)
        return "miniatura"

    async def download(url, **options):
        world.thumbnails.append((url, options))
        if world.fetch_failures:
            raise world.fetch_failures.pop(0)
        # A conta de serviço registra pelo construtor do apoio comum, que guarda a janela nos próprios registros.
        size = (world.windows[-1] if world.windows else world.builds[-1][1]).size
        if world.blank:
            output = io.BytesIO()
            Image.new("RGBA", (size, size), (0, 0, 0, 0)).save(output, format="PNG")
            return output.getvalue()
        return png(size, world.color)

    monkeypatch.setattr(inspace, "_thumbnail_expression", expression, raising=False)
    monkeypatch.setattr(inspace, "http_get_bytes", download)
    site.google.answers.append(Response(200, {"name": NAME}))
    return world


def ours(site, case, x=X, **options):
    route, body, _ = case
    return owned(site, route, {**body, "x": x, "y": Y, "z": Z}, **options)


def theirs(site, case, x=X):
    _, body, path = case
    query = {key: value for key, value in body.items() if key != "layer"}
    return platform(site, path.replace(f"/{X}/", f"/{x}/"), query)


def stored(site, case):
    _, body, path = case
    query = {key: value for key, value in body.items() if key != "layer"}
    key = site.portal.call(cached_image, path, query).keys[0]
    site.world.cache.local_cache.clear()
    return site.portal.call(site.world.cache.get_png, key)


@pytest.mark.parametrize("case", CASES, ids=IDS)
def test_miniatura_registra_na_conta_recebida(site, point, sem_plataforma, monkeypatch, case):
    def platform_builder(*args):
        raise AssertionError("miniatura registrada pela conta de serviço")

    monkeypatch.setattr(inspace, "_thumbnail_url", platform_builder)
    response = ours(site, case)
    assert response.status_code == 200, response.text
    assert response.headers["x-tile-provider"] == "inspace" and "x-tile-status" not in response.headers
    (url, options), = site.google.calls
    assert url == THUMBNAILS
    assert options["json"] == {"expression": {"expressao": "miniatura"}, "fileFormat": "PNG"}
    assert options["headers"] == {"Authorization": f"Bearer {TOKEN}", "X-Goog-User-Project": PROJECT}
    (download, download_options), = point.thumbnails
    assert download == f"https://earthengine.googleapis.com/v1/{NAME}:getPixels"
    assert download_options["own_quota"] is True
    assert stored(site, case) == png(point.windows[-1].size)
    assert site.google.orcamento.taken and not site.google.orcamento.shared


@pytest.mark.parametrize("case", [LANDSAT, LANDSAT_SCENE], ids=["mosaico", "cena"])
def test_miniatura_guardada_e_servida_sem_credencial(site, point, monkeypatch, case):
    first = theirs(site, case)
    assert first.status_code == 200

    def refused(*args, **kwargs):
        raise AssertionError("pedido ao Earth Engine para miniatura já guardada")

    monkeypatch.setattr(owner.requests, "post", refused)
    response = ours(site, case, token="acesso-vencido-de-outra-hora")
    assert response.status_code == 200 and response.content == first.content
    assert len(point.thumbnails) == 1


@pytest.mark.parametrize("case", [LANDSAT, SENTINEL_SCENE], ids=["mosaico", "cena"])
def test_miniatura_gerada_serve_a_rota_institucional(site, point, case):
    first = ours(site, case)
    response = theirs(site, case)
    assert response.status_code == first.status_code == 200 and response.content == first.content
    for header in ("content-type", "cache-control", "x-tile-provider"):
        assert response.headers.get(header) == first.headers.get(header)
    assert len(point.thumbnails) == 1 and not site.world.builds


@pytest.mark.parametrize("case", [LANDSAT, LANDSAT_SCENE], ids=["mosaico", "cena"])
def test_peca_fora_da_janela_devolve_o_mesmo_da_rota_atual(site, point, case):
    mine, platform_answer = ours(site, case, x=2979), theirs(site, case, x=2979)
    assert mine.status_code == platform_answer.status_code == 200
    assert mine.headers["x-tile-status"] == platform_answer.headers["x-tile-status"] == "outside_window"
    assert mine.content == platform_answer.content
    assert not site.google.calls and not point.thumbnails


def test_periodo_sem_imagem_devolve_a_marca_de_ausencia(site, point):
    point.blank = True
    response = ours(site, LANDSAT)
    assert response.status_code == 200 and response.headers["x-tile-status"] == "no_data"
    again = theirs(site, LANDSAT)
    assert again.headers["x-tile-status"] == "no_data" and again.content == response.content
    assert len(point.thumbnails) == 1


def test_recusa_devolve_motivo(site, point):
    site.google.answers[:] = [Response(429, RESTRICTED, {"Retry-After": "30"})]
    response = ours(site, LANDSAT)
    assert response.status_code == 429 and response.headers["x-error-reason"] == "project_restricted"
    assert response.headers["retry-after"]
    assert stored(site, LANDSAT) is None
    assert theirs(site, LANDSAT).status_code == 200, "a recusa de um projeto não vale para a conta de serviço"


def test_cota_no_download_da_miniatura_devolve_motivo_e_espera(site, point):
    site.world.fetch_failures.append(EarthEngineRateLimitedError("limite", retry_after=7))
    response = ours(site, SENTINEL)
    assert response.status_code == 429 and response.headers["x-error-reason"] == "quota_exceeded"
    assert response.headers["retry-after"] == "7"
    assert stored(site, SENTINEL) is None


def test_refazer_a_miniatura_gera_de_novo_e_avisa(site, point):
    assert ours(site, LANDSAT).status_code == 200
    site.world.color = (20, 90, 160, 255)
    site.google.answers.append(Response(200, {"name": NAME}))
    response = ours(site, LANDSAT, headers={**SERVICE, "X-Tile-Refresh": "1"})
    assert response.status_code == 200 and response.headers["x-tile-refreshed"] == "1"
    assert stored(site, LANDSAT) == png(point.windows[-1].size, site.world.color)


def test_pedido_por_ponto_sem_o_ponto_e_recusado_como_na_rota_atual(site, point):
    route, body, path = LANDSAT
    incomplete = (route, {key: value for key, value in body.items() if key != "half_window"}, path)
    assert ours(site, incomplete).status_code == theirs(site, incomplete).status_code == 400
    assert not site.google.calls
