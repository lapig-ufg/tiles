import json
import time

import pytest

from app.api import layers
from app.cache.request_key import cached_image
from app.core.metrics import cache_hits_total
from tests.unit.test_cache_presence import (
    ADMIN, DRY, LANDSAT, LANDSAT_SCENE, SCENE, SENTINEL, SERVICE, USER, client, png, render, world,
)

__all__ = ['client', 'world']

REFRESH = {**SERVICE, 'X-Tile-Refresh': '1'}
OLD, NEW = (200, 100, 50, 255), (20, 90, 160, 255)
MOSAICS = [(LANDSAT, DRY), (SENTINEL, {'period': 'DRY', 'year': 2020})]
SCENE_QUERY = (LANDSAT_SCENE, {'imageId': SCENE})


def stored(client, world, path, query):
    """Imagem que o armazenamento entrega, sem a cópia local do processo."""
    key = client.portal.call(cached_image, path, query).keys[0]
    world.cache.local_cache.clear()
    return client.portal.call(world.cache.get_png, key)


def prepared(client, world, path, query):
    world.color = OLD
    assert render(client, path, query).status_code == 200
    world.color = NEW


def mark_absent(world, key):
    now = time.time()
    evidence = {'kind': 'empty_collection', 'count': 0, 'checked_at': now - 60,
                'collection': 'LANDSAT/LC08/C02/T1_L2', 'period': 'DRY', 'year': 2020}
    world.store.values[f'absence:{key}'] = json.dumps({
        'kind': 'empty_collection', 'count': 0, 'checked_at': now - 60, 'expires_at': now + 3600,
        'evidence': evidence}).encode()


@pytest.mark.parametrize('path, query', MOSAICS, ids=['landsat', 'sentinel'])
def test_refazer_do_mosaico_ignora_png_e_url_guardados(client, world, path, query):
    prepared(client, world, path, query)
    assert render(client, path, query).content == png(color=OLD) and len(world.builds) == 1
    refreshes = cache_hits_total.labels(layer=path.split('/')[1], type='png_refresh')
    before = refreshes._value.get()
    response = render(client, path, query, REFRESH)
    assert response.status_code == 200 and response.headers['x-tile-refreshed'] == '1'
    assert response.content == png(color=NEW) and len(world.builds) == 2
    assert stored(client, world, path, query) == png(color=NEW)
    assert refreshes._value.get() == before + 1
    url = client.portal.call(cached_image, path, query).keys[0].split('/')[0]
    assert any(key.startswith(f'meta:{url}') and b'/2/' in value for key, value in world.store.values.items())


def test_refazer_do_mosaico_ignora_o_marcador_de_ausencia(client, world):
    key = client.portal.call(cached_image, LANDSAT, DRY).keys[0]
    mark_absent(world, key)
    assert render(client, LANDSAT, DRY).headers['x-tile-status'] == 'no_data' and not world.builds
    response = render(client, LANDSAT, DRY, REFRESH)
    assert response.headers['x-tile-refreshed'] == '1' and 'x-tile-status' not in response.headers
    assert render(client, LANDSAT, DRY).content == response.content


def test_refazer_grava_a_chave_canonica_sobre_a_legada(client, world):
    query = {'period': 'DRY', 'year': 2020, 'month': 7}
    keys = client.portal.call(cached_image, LANDSAT, query).keys
    client.portal.call(world.cache.set_png, keys[-1], png(color=OLD), 3600)
    world.color = NEW
    assert render(client, LANDSAT, query, REFRESH).headers['x-tile-refreshed'] == '1'
    assert render(client, LANDSAT, query).content == png(color=NEW)


@pytest.mark.parametrize('headers', [
    {'X-Tile-Refresh': '1'}, {**USER, 'X-Tile-Refresh': '1'}, {**ADMIN, 'X-Tile-Refresh': '1'},
    {**SERVICE, 'X-Tile-Refresh': 'true'}, SERVICE,
], ids=['v1', 'usuario', 'administrador', 'valor-diferente', 'sem-cabecalho'])
@pytest.mark.parametrize('path, query', [MOSAICS[0], MOSAICS[1], SCENE_QUERY], ids=['landsat', 'sentinel', 'cena'])
def test_cabecalho_e_ignorado_de_quem_nao_e_a_conta_de_servico(client, world, path, query, headers):
    prepared(client, world, path, query)
    response = render(client, path, query, headers)
    assert response.status_code == 200 and response.content == png(color=OLD)
    assert 'x-tile-refreshed' not in response.headers and len(world.builds) == 1


@pytest.mark.parametrize('stage', ['mapa', 'download'])
@pytest.mark.parametrize('path, query', [MOSAICS[0], SCENE_QUERY], ids=['mosaico', 'cena'])
def test_refazer_com_falha_mantem_a_imagem_anterior(client, world, path, query, stage):
    prepared(client, world, path, query)
    failure = layers.HTTPException(503, 'indisponível')
    if stage == 'mapa':
        world.build_failure = failure
    else:
        world.download_failure = failure
    response = render(client, path, query, REFRESH)
    assert response.status_code == 503 and 'x-tile-refreshed' not in response.headers
    assert stored(client, world, path, query) == png(color=OLD)
    assert render(client, path, query).content == png(color=OLD)


@pytest.mark.parametrize('outcome', ['failed', 'rejected'])
@pytest.mark.parametrize('path, query', [MOSAICS[0], SCENE_QUERY], ids=['mosaico', 'cena'])
def test_refazer_sem_gravacao_confirmada_nao_se_declara_feito(client, world, path, query, outcome):
    prepared(client, world, path, query)
    if outcome == 'failed':
        world.storage.failure = True
    else:
        world.cache.MAX_BG_UPLOADS = 0
    response = render(client, path, query, REFRESH)
    assert response.status_code == 200 and response.content == png(color=NEW)
    assert 'x-tile-refreshed' not in response.headers
    assert stored(client, world, path, query) == png(color=OLD)


def test_refazer_de_cena_sobrescreve_a_entrada(client, world):
    prepared(client, world, *SCENE_QUERY)
    response = render(client, *SCENE_QUERY, REFRESH)
    assert response.headers['x-tile-refreshed'] == '1' and response.headers['x-cache'] == 'MISS'
    assert response.headers['x-image-id'] == SCENE and len(world.builds) == 2
    assert stored(client, world, *SCENE_QUERY) == png(color=NEW)


def test_refazer_sem_imagem_anterior_gera_e_confirma(client, world):
    world.color = NEW
    response = render(client, *SCENE_QUERY, REFRESH)
    assert response.headers['x-tile-refreshed'] == '1'
    assert stored(client, world, *SCENE_QUERY) == png(color=NEW)
