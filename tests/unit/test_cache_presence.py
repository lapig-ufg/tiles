import asyncio
import io
import threading
import time
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace

import fakeredis
import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from app.api import cache_presence, imagery, layers
from app.cache import cache as facade
from app.cache import cache_hybrid
from app.cache.cache_hybrid import HybridTileCache
from app.cache.request_key import cached_image
from app.modules.bdc import offline_tiles
from app.modules.bdc.read_pool import read_pool
from app.modules.bdc.router import create_router
from app.modules.bdc.service import BdcService
from app.modules.inspace import service as inspace
from app.models.vis_params import VisParamDocument
from app.v2.gateway import Principal
from app.visualization.vis_params_db import vis_params_manager
from tests.test_bdc_offline_tiles import Storage as SyncStorage
from tests.unit.test_cache_reliability import RedisStore, Storage

SERVICE = {'X-Test-Caller': 'service'}
USER = {'X-Test-Caller': 'user'}
ADMIN = {'X-Test-Caller': 'admin'}
LON, LAT = -49.27, -16.68
XYZ = '2974/4480/13'
LANDSAT = f'layers/landsat/{XYZ}'
SENTINEL = f'layers/s2_harmonized/{XYZ}'
LANDSAT_SCENE = f'imagery/landsat/{XYZ}'
SENTINEL_SCENE = f'imagery/s2_harmonized/{XYZ}'
BDC = 'bdc/tiles/landsat-2/scene/6/1/2.png'
SCENE = 'LANDSAT/LC08/C02/T1_L2/LC08_222071_20200704'
S2_IMAGE = 'COPERNICUS/S2_HARMONIZED/20200704T133231_20200704T133226_T22KGF'
POINT = {'provider': 'inspace', 'lon': LON, 'lat': LAT, 'half_window': 4000}
DRY = {'period': 'DRY', 'year': 2020, 'visparam': 'landsat-tvi-false'}


def catalog():
    """Uma visualização de cada família, nas formas que o catálogo guarda."""
    documents = [
        VisParamDocument(_id='tvi-red', name='tvi-red', display_name='TVI Red', category='sentinel',
                         band_config={'original_bands': ['B4'], 'mapped_bands': ['RED']},
                         vis_params={'bands': ['RED'], 'min': [0], 'max': [1]}),
        VisParamDocument(_id='landsat-tvi-false', name='landsat-tvi-false', display_name='Falsa cor',
                         category='landsat', satellite_configs=[{
                             'collection_id': 'LANDSAT/LC08/C02/T1_L2',
                             'vis_params': {'bands': ['SR_B5', 'SR_B6', 'SR_B4'], 'min': [0.05] * 3,
                                            'max': [0.6] * 3}}]),
    ]
    return {document.name: document for document in documents}


def png(size=256, color=(200, 100, 50, 255)):
    output = io.BytesIO()
    image = Image.new('RGBA', (size, size), color)
    image.putpixel((0, 0), (1, 2, 3, 255))
    image.save(output, format='PNG')
    return output.getvalue()


@pytest.fixture
def world(tmp_path, monkeypatch):
    """Cache híbrido, cache do BDC, Earth Engine e catálogo no lugar dos serviços externos."""
    cache = HybridTileCache(redis_url='redis://fake:6379')
    store, storage = RedisStore(), Storage()

    @asynccontextmanager
    async def connection():
        yield store

    monkeypatch.setattr(cache, '_get_redis', connection)
    cache._s3_client = storage
    monkeypatch.setattr(facade, 'tile_cache', cache)
    monkeypatch.setattr(cache_hybrid, 'tile_cache', cache)

    world = SimpleNamespace(cache=cache, store=store, storage=storage, builds=[], downloads=0,
                            color=(200, 100, 50, 255), build_failure=None, download_failure=None)

    def build_url(*args):
        if world.build_failure:
            raise world.build_failure
        world.builds.append(args)
        return f'https://earthengine.test/{len(world.builds)}/{{x}}/{{y}}/{{z}}'

    async def build_mosaic(builder, *args):
        return build_url(*args)

    async def fetch(**kwargs):
        if world.download_failure:
            raise world.download_failure
        world.downloads += 1
        return png(color=world.color)

    async def thumbnail(url, **options):
        if world.download_failure:
            raise world.download_failure
        world.downloads += 1
        return png(world.builds[-1][1].size, world.color)

    async def noop(*args):
        return None

    async def closed():
        return False

    breaker = SimpleNamespace(is_open=closed, record_success=noop, record_failure=noop)

    async def landsat_vis(visparam, collection):
        return {'bands': ['SR_B5', 'SR_B6', 'SR_B4'], 'min': [0.05] * 3, 'max': [0.6] * 3}

    async def sentinel_vis(visparam):
        if visparam not in ('tvi-red', 'landsat-tvi-false'):
            raise layers.HTTPException(404, 'visparam não encontrado')
        return {'select': (['B4'], ['RED']), 'visparam': {'min': '0', 'max': '1'}}

    async def collections():
        return {'collections': [
            {'name': name, 'year': [2020, layers.DEFAULT_YEAR], 'period': ['WET', 'DRY', 'MONTH'],
             'visparam': ['landsat-tvi-false', 'tvi-red']} for name in ('landsat', 's2_harmonized')]}

    provider = SimpleNamespace(get_capabilities=collections)
    monkeypatch.setattr(layers, 'get_capabilities_provider', lambda: provider)
    monkeypatch.setattr(layers, '_vis_param', sentinel_vis)
    monkeypatch.setattr(layers, '_run_ee_builder', build_mosaic)
    monkeypatch.setattr(layers, 'fetch_tile_with_rotation', fetch)
    monkeypatch.setattr(layers, 'get_ee_circuit_breaker', lambda: breaker)
    monkeypatch.setattr(layers, 'get_landsat_collection', lambda year: 'LANDSAT/LC08/C02/T1_L2')
    monkeypatch.setattr(layers, 'get_landsat_vis_params_async', landsat_vis)
    monkeypatch.setattr(imagery, 'fetch_tile_with_rotation', fetch)
    monkeypatch.setattr(vis_params_manager, '_cache', catalog())
    monkeypatch.setattr(vis_params_manager, '_initialized', True)
    monkeypatch.setattr(imagery, '_create_s2_image_layer_sync', build_url)
    monkeypatch.setattr(imagery, '_create_landsat_image_layer_sync', build_url)
    monkeypatch.setattr(inspace, '_thumbnail_url', build_url)
    monkeypatch.setattr(inspace, 'http_get_bytes', thumbnail)
    monkeypatch.setattr(inspace, 'get_ee_circuit_breaker', lambda: breaker)
    monkeypatch.setattr(inspace, 'get_landsat_vis_params_async', landsat_vis)
    monkeypatch.setattr(inspace, 'get_landsat_collection', lambda year: 'LANDSAT/LC08/C02/T1_L2')

    sync = offline_tiles.SyncTileCache()
    sync.redis, sync.s3 = fakeredis.FakeRedis(), SyncStorage(tmp_path)

    @contextmanager
    def sync_cache():
        yield sync

    monkeypatch.setattr(offline_tiles, 'SyncTileCache', sync_cache)
    bdc = BdcService(tmp_path / 'bdc')
    world.pixels = np.full((256, 256, 4), [90, 120, 80, 255], dtype=np.uint8)

    @contextmanager
    def remote():
        yield SimpleNamespace(events=[])

    monkeypatch.setattr(bdc, 'detail', lambda *args: {'item': {'id': 'scene'}, 'profiles': [{'id': 'rgb'}]})
    monkeypatch.setattr(bdc, 'remote', remote)
    monkeypatch.setattr(bdc, 'render_pixels', lambda *args: world.pixels)
    world.sync, world.bdc = sync, bdc
    return world


def application(world):
    app = FastAPI()
    app.include_router(layers.router, prefix='/api/layers')
    app.include_router(imagery.router, prefix='/api/imagery')
    app.include_router(create_router(world.bdc), prefix='/api/bdc')
    app.include_router(cache_presence.router, prefix='/api/cache')

    @app.middleware('http')
    async def gateway(request, call_next):
        # A entrada da V2 é quem identifica o chamador; a V1 chega sem identidade.
        caller = request.headers.get('x-test-caller')
        if caller:
            request.scope.setdefault('state', {})['principal'] = Principal(
                'tvi-api', caller, caller == 'admin', caller == 'service')
        return await call_next(request)

    return app


@pytest.fixture
def client(world):
    with TestClient(application(world)) as client:
        client.world = world
        yield client


async def settle(world):
    await asyncio.gather(*world.cache._bg_tasks)


def render(client, path, query, headers=SERVICE):
    response = client.get(f'/api/{path}', params=query, headers=headers)
    # A cena grava em segundo plano.
    client.portal.call(settle, client.world)
    return response


def check(client, items, headers=SERVICE):
    body = {'items': [{'id': str(i), 'path': path, 'query': query} for i, (path, query) in enumerate(items)]}
    return client.post('/api/cache/presence', json=body, headers=headers)


def states(client, *items):
    response = check(client, items)
    assert response.status_code == 200
    return [item['state'] for item in response.json()['items']]


def stored_keys(world):
    hybrid = {key.removeprefix('tile:') for key in world.store.hashes if key.startswith('tile:')}
    return hybrid | {key.decode().removeprefix('tile:') for key in world.sync.redis.keys('tile:*')}


@pytest.mark.parametrize('path, query', [
    (LANDSAT, {}),
    (LANDSAT, {'period': 'MONTH', 'year': 2020, 'month': 3, 'visparam': 'landsat-tvi-false'}),
    (LANDSAT, {**DRY, 'compositeMode': 'MOSAIC'}),
    (LANDSAT, {**DRY, 'compositeMode': 'BEST_IMAGE', 'campaign_id': 'c'}),
    (SENTINEL, {}),
    (SENTINEL, {'period': 'DRY', 'year': 2020, 'visparam': 'tvi-red', 'compositeMode': 'MOSAIC'}),
    (LANDSAT, POINT),
    (LANDSAT, {**POINT, **DRY, 'compositeMode': 'BEST_IMAGE'}),
    (SENTINEL, {**POINT, **DRY, 'visparam': 'tvi-red'}),
    (LANDSAT_SCENE, {'imageId': SCENE}),
    (LANDSAT_SCENE, {'imageId': SCENE, 'visparam': 'landsat-tvi-false'}),
    (SENTINEL_SCENE, {'imageId': S2_IMAGE}),
    (LANDSAT_SCENE, {**POINT, 'imageId': SCENE}),
    (SENTINEL_SCENE, {**POINT, 'imageId': S2_IMAGE, 'visparam': 'tvi-red'}),
    (BDC, {'profile': 'rgb'}),
    (BDC, {'profile': 'rgb', 'quality': 80, 'background': 'black'}),
], ids=['landsat-omitido', 'landsat-mensal', 'landsat-dry-mosaico', 'landsat-dry-melhor', 'sentinel-omitido',
        'sentinel-dry', 'ponto-omitido', 'ponto-dry', 'ponto-sentinel', 'cena', 'cena-explicita',
        'cena-sentinel', 'cena-ponto', 'cena-ponto-sentinel', 'bdc', 'bdc-explicito'])
def test_chave_da_conferencia_e_a_que_a_rota_grava(client, world, path, query):
    before, = check(client, [(path, query)]).json()['items']
    assert before == {'id': '0', 'state': 'absent', 'expiresAt': None}
    response = render(client, path, query)
    assert response.status_code == 200 and 'x-tile-status' not in response.headers
    image = client.portal.call(cached_image, path, query)
    assert stored_keys(world) == {image.keys[0]}
    after, = check(client, [(path, {name: str(value) for name, value in query.items()})]).json()['items']
    assert after['state'] == 'present' and after['expiresAt']


@pytest.mark.parametrize('path, query', [
    ('layers/stac/tile/context', {}),
    ('timeseries/landsat/-16.6/-49.2', {}),
    ('layers/landsat/catalog', {}),
    ('imagery/landsat/catalog', {}),
    ('/' + LANDSAT, {}),
    (LANDSAT + '?year=2020', {}),
    ('layers/landsat/../13', {}),
    ('layers/landsat/-1/4480/13', {}),
    ('layers/landsat/2974/4480/5', {}),
    ('layers/landsat/2974/4480/19', {}),
    ('layers/landsat/8192/4480/13', {}),
    ('layers/s2_harmonized/99999999/4480/13', {}),
    (LANDSAT, {'year': 1970}),
    (LANDSAT, {'year': 2019}),
    (LANDSAT, {'year': 'dois mil'}),
    (LANDSAT, {'visparam': 'inexistente'}),
    (LANDSAT, {'period': 'ANUAL'}),
    (LANDSAT, {'month': 13}),
    (LANDSAT, {'compositeMode': 'MEDIAN'}),
    (LANDSAT, {'compositeMode': 'MAXIMO'}),
    (LANDSAT, {'provider': 'stac'}),
    (LANDSAT, {'provider': 'stac', 'compositeMode': 'MEDIAN'}),
    (SENTINEL, {'provider': 'stac'}),
    (SENTINEL, {'period': 'ANUAL'}),
    (LANDSAT_SCENE, {}),
    (LANDSAT_SCENE, {'imageId': 'users/alguem/privado'}),
    (LANDSAT_SCENE, {'imageId': SCENE, 'provider': 'stac'}),
    (LANDSAT_SCENE, {'imageId': SCENE, 'visparam': 'inexistente'}),
    (SENTINEL_SCENE, {'imageId': S2_IMAGE, 'visparam': 'inexistente'}),
    (LANDSAT_SCENE, {'imageId': SCENE, 'visparam': 'tvi-red'}),
    (LANDSAT_SCENE, {**POINT, 'imageId': SCENE, 'visparam': 'tvi-red'}),
    (SENTINEL_SCENE, {'imageId': S2_IMAGE, 'visparam': 'landsat-tvi-false'}),
    (SENTINEL_SCENE, {**POINT, 'imageId': S2_IMAGE, 'visparam': 'landsat-tvi-false'}),
    ('imagery/landsat/1/1/2', {'imageId': SCENE}),
    (LANDSAT, {'provider': 'inspace'}),
    (LANDSAT, {**POINT, 'half_window': 249}),
    (LANDSAT, {**POINT, **DRY, 'year': 1970}),
    ('layers/landsat/2979/4480/13', POINT),
    ('bdc/tiles/landsat-2/scene/6/1/2.jpeg', {'profile': 'rgb'}),
    (BDC, {}),
    (BDC, {'profile': 'rgb', 'quality': 10}),
    (BDC, {'profile': 'com espaço'}),
    ('bdc/tiles/landsat-2/scene/5/1/2.png', {'profile': 'rgb'}),
    ('bdc/tiles/landsat-2/scene/6/64/2.png', {'profile': 'rgb'}),
    (LANDSAT, {'year': [2020]}),
    (LANDSAT, {'visparam': {'nome': 'landsat-tvi-false'}}),
    (BDC, {'profile': 'rgb', 'extra': ['a']}),
])
def test_pedidos_sem_cache_sao_unsupported(client, world, path, query):
    response = check(client, [(path, query)])
    assert response.status_code == 200
    assert response.json()['items'] == [{'id': '0', 'state': 'unsupported', 'expiresAt': None}]


def test_valor_nulo_equivale_a_parametro_omitido(client, world):
    render(client, LANDSAT, {})
    assert states(client, (LANDSAT, {'month': None, 'compositeMode': None})) == ['present']


def test_conferencia_informa_presentes_ausentes_e_validade(client, world):
    client.portal.call(world.cache.set_png, (client.portal.call(cached_image, LANDSAT, DRY)).keys[0], png(), 3600)
    expiry = float(next(iter(world.store.hashes.values()))[b'expires_at'])
    body = {'items': [{'id': 'b', 'path': SENTINEL, 'query': {}}, {'id': 'a', 'path': LANDSAT, 'query': DRY},
                      {'id': 'b', 'path': 'timeseries/x', 'query': {}}]}
    response = client.post('/api/cache/presence', json=body, headers=SERVICE)
    moment = datetime.fromtimestamp(expiry, timezone.utc)
    assert response.json() == {'refresh': True, 'items': [
        {'id': 'b', 'state': 'absent', 'expiresAt': None},
        {'id': 'a', 'state': 'present', 'expiresAt': moment.strftime('%Y-%m-%dT%H:%M:%S.')
         + f'{moment.microsecond // 1000:03d}Z'},
        {'id': 'b', 'state': 'unsupported', 'expiresAt': None}]}


def test_conferencia_nao_baixa_nao_escreve_e_nao_conta_acerto(client, world):
    from app.cache.metrics import cache_reads_total
    from app.core.metrics import cache_hits_total

    def totals():
        return [sample.value for metric in (cache_reads_total, cache_hits_total)
                for family in metric.collect() for sample in family.samples if sample.name.endswith('_total')]

    render(client, LANDSAT, DRY)
    hashes, values = dict(world.store.hashes), dict(world.store.values)
    deadlines, puts, gets, before = dict(world.store.deadlines), world.storage.put_count, world.storage.get_count, totals()
    world.cache.local_cache.clear()
    assert states(client, (LANDSAT, DRY), (SENTINEL, {})) == ['present', 'absent']
    assert (world.storage.put_count, world.storage.get_count) == (puts, gets)
    assert (world.store.hashes, world.store.values, world.store.deadlines) == (hashes, values, deadlines)
    assert not world.cache.local_cache and totals() == before


def test_marcadores_de_ausencia_e_falha_sao_ausentes(client, world):
    point = client.portal.call(cached_image, LANDSAT, {**POINT, **DRY}).keys[0]
    mosaic = client.portal.call(cached_image, LANDSAT, DRY).keys[0]
    client.portal.call(world.cache.set_meta, f'{point}:absent', {'date': 'x'}, 3600)
    client.portal.call(world.cache.set_meta, f'{point}:failed', {'status': 502, 'reason': 'x'}, 15)
    world.store.values[f'absence:{mosaic}'] = b'{"kind":"empty_collection"}'
    assert states(client, (LANDSAT, {**POINT, **DRY}), (LANDSAT, DRY)) == ['absent', 'absent']


def test_entrada_legada_conta_como_presente(client, world):
    query = {'period': 'DRY', 'year': 2020, 'month': 7}
    image = client.portal.call(cached_image, LANDSAT, query)
    assert len(image.keys) > 1
    client.portal.call(world.cache.set_png, image.keys[-1], png(), 3600)
    assert states(client, (LANDSAT, query)) == ['present']


def test_estacao_gravada_sob_outro_mes_conta_como_presente_sem_escrever(client, world):
    stored = client.portal.call(cached_image, LANDSAT, {**DRY, 'month': 5}).keys[-1]
    client.portal.call(world.cache.set_png, stored, png(), 3600)
    hashes = dict(world.store.hashes)
    assert states(client, (LANDSAT, {**DRY, 'month': 12})) == ['present']
    assert world.store.hashes == hashes


def test_rota_entrega_a_estacao_gravada_sob_outro_mes_sem_gerar(client, world):
    stored = client.portal.call(cached_image, LANDSAT, {**DRY, 'month': 5}).keys[-1]
    client.portal.call(world.cache.set_png, stored, png(), 3600)
    response = render(client, LANDSAT, {**DRY, 'month': 12})
    assert response.status_code == 200 and response.content == png()
    assert not world.builds and not world.downloads


def test_lista_vazia_responde_sem_tocar_no_armazenamento(client, world, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail('A sondagem não consulta o armazenamento')

    monkeypatch.setattr(world.cache, '_get_redis', forbidden)
    monkeypatch.setattr(world.cache, '_ensure_s3_client', forbidden)
    response = check(client, [])
    assert response.status_code == 200 and response.json() == {'refresh': True, 'items': []}


def test_limite_de_duzentos_itens(client, world):
    accepted = check(client, [(LANDSAT, DRY)] * 200)
    assert accepted.status_code == 200
    assert [item['id'] for item in accepted.json()['items']] == [str(i) for i in range(200)]
    assert check(client, [(LANDSAT, DRY)] * 201).status_code == 422


@pytest.mark.parametrize('failure', ['indice', 'objeto', 'bdc'])
def test_falha_de_leitura_responde_503_para_o_lote(client, world, monkeypatch, failure):
    render(client, LANDSAT, DRY)

    async def unavailable(*args, **kwargs):
        raise OSError('armazenamento indisponível')

    def unavailable_sync(*args, **kwargs):
        raise OSError('armazenamento indisponível')

    if failure == 'indice':
        monkeypatch.setattr(world.store, 'hgetall', unavailable)
    elif failure == 'objeto':
        monkeypatch.setattr(world.storage, 'head_object', unavailable)
    else:
        render(client, BDC, {'profile': 'rgb'})
        monkeypatch.setattr(world.sync.s3, 'head_object', unavailable_sync)
    response = check(client, [('timeseries/x', {}), (LANDSAT, DRY), (BDC, {'profile': 'rgb'})] * 20)
    assert response.status_code == 503 and response.headers['retry-after'] == '30'
    assert 'items' not in response.json()


@pytest.mark.parametrize('headers, status', [({}, 404), (USER, 403), (ADMIN, 403), (SERVICE, 200)])
def test_somente_a_conta_de_servico_confere(client, world, headers, status):
    assert check(client, [], headers=headers).status_code == status


def test_recusa_a_quem_nao_e_a_conta_de_servico_informa_o_motivo(client, world):
    response = check(client, [], headers=ADMIN)
    assert response.status_code == 403
    assert response.headers['x-error-reason'] == 'service_account_required'


def test_a_rota_fica_fora_da_exigencia_de_super_administrador(world, monkeypatch):
    import ee

    # As rotas de séries anotam tipos que o substituto do Earth Engine não tem.
    monkeypatch.setattr(ee, 'ComputedObject', object, raising=False)
    from app.router import created_routes

    app = created_routes(FastAPI())

    @app.middleware('http')
    async def gateway(request, call_next):
        request.scope.setdefault('state', {})['principal'] = Principal('tvi-api', 's', False, True)
        return await call_next(request)

    response = TestClient(app).post('/api/cache/presence', json={'items': []})
    assert response.status_code == 200


def test_leituras_do_lote_tem_concorrencia_limitada(client, world, monkeypatch):
    running, peak = {'hybrid': 0, 'bdc': 0}, {'hybrid': 0, 'bdc': 0}
    lock = threading.Lock()

    def enter(store, step):
        with lock:
            running[store] += step
            peak[store] = max(peak[store], running[store])

    async def hybrid(key):
        enter('hybrid', 1)
        await asyncio.sleep(0.01)
        enter('hybrid', -1)

    def bdc(key):
        enter('bdc', 1)
        time.sleep(0.01)
        enter('bdc', -1)

    monkeypatch.setattr(cache_presence, 'aexpires_at', hybrid)
    monkeypatch.setattr(cache_presence, 'read_expiry', bdc)
    assert check(client, [(SENTINEL, {})] * 60).status_code == 200
    assert check(client, [(BDC, {'profile': 'rgb'})] * 40).status_code == 200
    assert peak == {'hybrid': cache_presence.CONCURRENCY, 'bdc': read_pool.capacity // 2}
