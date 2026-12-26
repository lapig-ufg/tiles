import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from types import SimpleNamespace

import fakeredis
import numpy as np
import pytest
from botocore.exceptions import ClientError
from fastapi import FastAPI
from fastapi.testclient import TestClient


class Storage:
    def __init__(self, root):
        self.root = root
        self.metadata = {}
        self.uploads = 0

    def head_object(self, Bucket, Key):
        if Key not in self.metadata:
            raise ClientError({'Error': {'Code': '404'}}, 'HeadObject')
        return dict(ContentType='image/png', ContentLength=self.path(Key).stat().st_size,
                    Metadata=self.metadata[Key])

    def path(self, key):
        return self.root / key.replace('/', '_')

    def put_object(self, **kwargs):
        key = kwargs['Key']
        self.path(key).write_bytes(kwargs['Body'])
        self.metadata[key] = kwargs['Metadata']
        self.uploads += 1

    def get_object(self, Bucket, Key):
        if Key not in self.metadata:
            raise ClientError({'Error': {'Code': '404'}}, 'GetObject')
        return dict(Body=self.path(Key).open('rb'), Metadata=self.metadata[Key])


@pytest.fixture
def state(tmp_path, monkeypatch):
    from app.cache.sync_cache import SyncTileCache
    import importlib
    offline_tiles = importlib.import_module('app.modules.bdc.offline_tiles')
    from app.modules.bdc.service import BdcService
    storage = Storage(tmp_path)
    client = fakeredis.FakeRedis()
    cache = SyncTileCache()
    cache.redis, cache.s3 = client, storage
    @contextmanager
    def factory():
        yield cache
    monkeypatch.setattr(offline_tiles, 'SyncTileCache', factory)
    service = BdcService(tmp_path / 'bdc')
    calls = []
    monkeypatch.setattr(service, 'detail', lambda *args: calls.append('detail') or {
        'item': {'id': 'scene'}, 'profiles': [{'id': 'rgb', 'ndvi': False}]})
    @contextmanager
    def remote():
        calls.append('remote')
        yield SimpleNamespace(events=[])
    monkeypatch.setattr(service, 'remote', remote)
    pixels = np.full((256, 256, 4), [90, 120, 80, 255], dtype=np.uint8)
    monkeypatch.setattr(service, 'render_pixels', lambda *args: pixels)
    return SimpleNamespace(storage=storage, cache=cache, service=service, calls=calls, pixels=pixels, offline_tiles=offline_tiles)


def warm(state, **kwargs):
    return state.offline_tiles.warm_tile(state.service, 'landsat-2', 'scene', 'rgb', 6, 0, 0, **kwargs)


def test_durable_render_survives_local_cache_and_origin_loss(state, monkeypatch):
    from app.modules.bdc.router import create_router
    from app.modules.bdc.service import BdcService, encode_image
    result = warm(state)
    assert result['status'] == 'cached'
    def no_origin(*args):
        pytest.fail('O cache durável não deve consultar a origem')
    service = BdcService(state.service.root / 'another-replica')
    monkeypatch.setattr(service, 'detail', no_origin)
    data, stats = service.render('landsat-2', 'scene', 6, 0, 0, 'rgb', 'png')
    assert data == encode_image(state.pixels, 'png')
    assert stats['cache'] == 'HIT' and stats['expires_at'] == result['expires_at']
    app = FastAPI()
    app.include_router(create_router(service), prefix='/api/bdc')
    with TestClient(app) as client:
        response = client.get('/api/bdc/tiles/landsat-2/scene/6/0/0.png?profile=rgb')
    assert response.status_code == 200
    assert response.content == data
    assert response.headers['X-Range-Requests'] == '0'
    assert warm(state)['status'] == 'already_cached'
    assert state.storage.uploads == 1


@pytest.mark.parametrize('damage', ['corrupt', 'expired', 'transparent'])
def test_invalid_storage_is_never_a_hit(state, damage):
    from app.modules.bdc.service import encode_image
    warm(state)
    key = next(iter(state.storage.metadata))
    if damage == 'corrupt':
        state.storage.path(key).write_bytes(b'not a PNG')
    elif damage == 'expired':
        state.storage.metadata[key]['expires_at'] = str(time.time() - 1)
    else:
        state.storage.path(key).write_bytes(encode_image(np.zeros((256, 256, 4), dtype=np.uint8), 'png'))
    assert state.offline_tiles.read_tile('landsat-2', 'scene', 'rgb', 6, 0, 0) is None


def test_same_tile_workers_generate_once(state):
    barrier = threading.Barrier(2)
    def operation():
        barrier.wait()
        return warm(state)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: operation(), range(2)))
    assert sorted(row['status'] for row in results) == ['already_cached', 'cached']
    assert state.calls.count('detail') == 1
    assert state.storage.uploads == 1


def test_invalid_pixels_do_not_confirm_offline_success(state):
    state.pixels[:] = 0
    result = warm(state)
    assert result['status'] == 'failed'
    assert result['reason'] == 'invalid_tile'
    assert state.storage.uploads == 0


def test_force_uses_same_scene_and_regenerates(state):
    first = warm(state)
    result = warm(state, force=True)
    assert result['status'] == 'cached'
    assert result['key'] == first['key']
    assert state.calls.count('detail') == 2
    assert state.storage.uploads == 2


def test_upload_failure_is_not_success(state, monkeypatch):
    def failure(**kwargs):
        raise IOError('Storage indisponível')
    monkeypatch.setattr(state.storage, 'put_object', failure)
    with pytest.raises(IOError):
        warm(state)
    assert state.offline_tiles.read_tile('landsat-2', 'scene', 'rgb', 6, 0, 0) is None


def test_upload_requires_readback_confirmation(state, monkeypatch):
    monkeypatch.setattr(state.storage, 'put_object', lambda **kwargs: None)
    with pytest.raises(IOError, match='não confirmada'):
        warm(state)



def test_visualization_change_invalidates_durable_key(state, monkeypatch):
    first = warm(state)
    revision = state.offline_tiles.renderer_revision()
    visualizations = state.offline_tiles.VIS
    bands, minimum, maximum, gamma = visualizations['landsat-tvi-true']
    monkeypatch.setitem(visualizations, 'landsat-tvi-true', (bands, minimum, maximum, gamma + .1))
    assert state.offline_tiles.renderer_revision() != revision
    key = state.offline_tiles.tile_key('landsat-2', 'scene', 'rgb', 6, 0, 0)
    assert key != first['key']
    assert state.offline_tiles.read_tile('landsat-2', 'scene', 'rgb', 6, 0, 0) is None


def test_proposed_configuration_changes_renderer_revision(state, tmp_path, monkeypatch):
    module = state.offline_tiles
    monkeypatch.setattr(module, '__file__', str(tmp_path / 'offline_tiles.py'))
    absent = module.renderer_revision()
    proposed = tmp_path / 'proposed-visparams.json'
    proposed.write_text('{"rgb": {"min": [0], "max": [1]}}')
    configured = module.renderer_revision()
    assert configured != absent
    proposed.write_text('{"rgb": {"min": [0], "max": [2]}}')
    assert module.renderer_revision() != configured


@pytest.mark.parametrize('change', ['version', 'palette'])
def test_renderer_change_replaces_local_pixels_before_durable_upload(state, monkeypatch, change):
    from app.modules.bdc.service import encode_image
    first = warm(state)
    original = state.offline_tiles.read_tile('landsat-2', 'scene', 'rgb', 6, 0, 0)[0]
    if change == 'version':
        monkeypatch.setattr(state.offline_tiles, 'RENDER_VERSION', state.offline_tiles.RENDER_VERSION + 1)
    else:
        monkeypatch.setattr(state.offline_tiles, 'PALETTE', ['000000', 'ffffff'])
    state.pixels[:] = [150, 60, 80, 255]
    second = warm(state)
    actual = state.offline_tiles.read_tile('landsat-2', 'scene', 'rgb', 6, 0, 0)[0]
    assert second['key'] != first['key']
    assert actual != original
    assert actual == encode_image(state.pixels, 'png')
    assert state.calls.count('remote') == 2
    assert state.storage.uploads == 2


def test_offline_admission_accepts_four_distinct_tiles_without_local_deferral(state, monkeypatch):
    from app.modules.bdc.service import encode_image
    gate = threading.Barrier(4)
    def render(*args, **kwargs):
        gate.wait(timeout=3)
        return encode_image(state.pixels, 'png'), {}
    monkeypatch.setattr(state.service, 'render', render)
    with ThreadPoolExecutor(max_workers=4) as executor:
        futures = [executor.submit(state.offline_tiles.warm_tile, state.service, 'landsat-2', 'scene',
                                   'rgb', 6, x, 0, admission_count=4) for x in range(4)]
        results = [future.result(timeout=5) for future in futures]
    assert all(result['status'] == 'cached' for result in results)
    assert len({result['key'] for result in results}) == 4


def test_interactive_png_is_shared_with_another_replica_without_origin(state, monkeypatch):
    from app.modules.bdc.service import BdcService
    data, stats = state.service.render('landsat-2', 'scene', 6, 0, 0, 'rgb', 'png')
    assert stats['shared_cache'] == 'STORED'
    assert state.storage.uploads == 1
    second = BdcService(state.service.root / 'other-replica')
    monkeypatch.setattr(second, 'detail', lambda *args: pytest.fail('Cache compartilhado não deve consultar catálogo'))
    reused, hit = second.render('landsat-2', 'scene', 6, 0, 0, 'rgb', 'png')
    assert reused == data
    assert hit['cache'] == 'HIT'
    assert hit['shared_cache'] == 'HIT'


def test_interactive_replica_roots_share_generation_lock(state, monkeypatch):
    from app.modules.bdc.service import BdcService
    second = BdcService(state.service.root / 'second')
    monkeypatch.setattr(second, 'detail', state.service.detail)
    monkeypatch.setattr(second, 'remote', state.service.remote)
    generated = []
    def pixels(*args):
        generated.append(1)
        return state.pixels
    monkeypatch.setattr(state.service, 'render_pixels', pixels)
    monkeypatch.setattr(second, 'render_pixels', pixels)
    barrier = threading.Barrier(2)
    def render(service):
        barrier.wait(timeout=3)
        return service.render('landsat-2', 'scene', 6, 0, 0, 'rgb', 'png')
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(render, [state.service, second]))
    assert len(generated) == 1
    assert state.storage.uploads == 1
    assert results[0][0] == results[1][0]
    assert sorted(result[1]['cache'] for result in results) == ['HIT', 'MISS']


def test_interactive_transparency_is_preserved_without_durable_publication(state):
    state.pixels[:] = 0
    data, stats = state.service.render('landsat-2', 'scene', 6, 0, 0, 'rgb', 'png')
    assert data.startswith(b'\x89PNG')
    assert stats['shared_cache'] == 'SKIPPED'
    assert stats['shared_cache_reason'] == 'transparent_image'
    assert state.storage.uploads == 0


def test_interactive_storage_failure_preserves_valid_rendered_image(state, monkeypatch):
    def fail(**kwargs):
        raise IOError('Storage indisponível')
    monkeypatch.setattr(state.storage, 'put_object', fail)
    data, stats = state.service.render('landsat-2', 'scene', 6, 0, 0, 'rgb', 'png')
    assert data.startswith(b'\x89PNG')
    assert stats['shared_cache'] == 'UNAVAILABLE'
    assert stats['shared_cache_reason'] == 'OSError'
    assert state.offline_tiles.read_tile('landsat-2', 'scene', 'rgb', 6, 0, 0) is None


def test_interactive_generation_failure_is_not_converted_to_cache_bypass(state, monkeypatch):
    def fail(*args):
        raise RuntimeError('Falha na geração')
    monkeypatch.setattr(state.service, 'render_pixels', fail)
    with pytest.raises(RuntimeError, match='Falha na geração'):
        state.service.render('landsat-2', 'scene', 6, 0, 0, 'rgb', 'png')
    assert state.storage.uploads == 0


def test_interactive_corrupt_image_is_not_served_as_nonpersistent_tile(state, monkeypatch):
    import app.modules.bdc.service as service_module
    from app.cache.sync_cache import InvalidTileError
    monkeypatch.setattr(service_module, 'encode_image', lambda *args: b'corrupt PNG')
    with pytest.raises(InvalidTileError):
        state.service.render('landsat-2', 'scene', 6, 0, 0, 'rgb', 'png')
    assert state.storage.uploads == 0


def test_interactive_lock_contention_never_starts_duplicate_generation(state, monkeypatch):
    from app.cache.errors import TileLockUnavailable
    from app.modules.bdc.selection_jobs import OriginBusy
    @contextmanager
    def busy(key):
        raise TileLockUnavailable('Lock ocupado')
        yield
    monkeypatch.setattr(state.cache, 'tile_lock', busy)
    monkeypatch.setattr(state.service, 'detail', lambda *args: pytest.fail('Geração sem lock'))
    with pytest.raises(OriginBusy):
        state.service.render('landsat-2', 'scene', 6, 0, 0, 'rgb', 'png')


def test_interactive_cache_setup_failure_does_not_generate_without_global_lock(state, monkeypatch):
    from app.modules.bdc.selection_jobs import OriginBusy
    @contextmanager
    def unavailable():
        raise IOError('Cache indisponível')
        yield
    monkeypatch.setattr(state.offline_tiles, 'SyncTileCache', unavailable)
    monkeypatch.setattr(state.service, 'detail', lambda *args: pytest.fail('Geração sem coordenação'))
    with pytest.raises(OriginBusy):
        state.service.render('landsat-2', 'scene', 6, 0, 0, 'rgb', 'png')


TILE_URL = '/api/bdc/tiles/landsat-2/scene/6/0/0.png?profile=rgb'
SERVICE_REFRESH = {'X-Test-Caller': 'service', 'X-Tile-Refresh': '1'}


@pytest.fixture
def api(state):
    from app.modules.bdc.router import create_router
    from app.v2.gateway import Principal
    app = FastAPI()
    app.include_router(create_router(state.service), prefix='/api/bdc')

    @app.middleware('http')
    async def gateway(request, call_next):
        caller = request.headers.get('x-test-caller')
        if caller:
            request.scope.setdefault('state', {})['principal'] = Principal(
                'tvi-api', caller, caller == 'admin', caller == 'service')
        return await call_next(request)

    with TestClient(app) as client:
        yield client


def shared(state):
    return state.offline_tiles.read_tile('landsat-2', 'scene', 'rgb', 6, 0, 0)


def test_refazer_sobrescreve_a_entrada_compartilhada(state, api):
    previous = api.get(TILE_URL)
    state.pixels[:] = [150, 60, 80, 255]
    assert api.get(TILE_URL, headers={'X-Test-Caller': 'service'}).content == previous.content
    response = api.get(TILE_URL, headers=SERVICE_REFRESH)
    assert response.status_code == 200 and response.content != previous.content
    assert response.headers['X-Tile-Refreshed'] == '1'
    assert response.headers['X-Cache'] == 'MISS' and response.headers['X-Shared-Cache'] == 'STORED'
    assert shared(state)[0] == response.content == api.get(TILE_URL).content
    assert state.storage.uploads == 2


@pytest.mark.parametrize('headers', [
    {'X-Tile-Refresh': '1'}, {'X-Test-Caller': 'user', 'X-Tile-Refresh': '1'},
    {'X-Test-Caller': 'admin', 'X-Tile-Refresh': '1'},
])
def test_cabecalho_de_refazer_e_ignorado_de_quem_nao_e_a_conta_de_servico(state, api, headers):
    previous = api.get(TILE_URL)
    state.pixels[:] = [150, 60, 80, 255]
    response = api.get(TILE_URL, headers=headers)
    assert response.content == previous.content and 'X-Tile-Refreshed' not in response.headers
    assert state.storage.uploads == 1


def test_refazer_com_resultado_em_branco_preserva_a_anterior(state, api):
    previous = api.get(TILE_URL)
    state.pixels[:] = 0
    response = api.get(TILE_URL, headers=SERVICE_REFRESH)
    assert response.status_code == 200 and response.headers['X-Shared-Cache'] == 'SKIPPED'
    assert 'X-Tile-Refreshed' not in response.headers
    assert shared(state)[0] == previous.content and state.storage.uploads == 1


def test_refazer_em_branco_sem_entrada_anterior_esta_cumprido(state, api):
    state.pixels[:] = 0
    response = api.get(TILE_URL, headers=SERVICE_REFRESH)
    assert response.headers['X-Shared-Cache'] == 'SKIPPED' and response.headers['X-Tile-Refreshed'] == '1'
    assert shared(state) is None


def test_refazer_com_falha_preserva_a_anterior(state, api, monkeypatch):
    previous = api.get(TILE_URL)

    def fail(*args):
        raise RuntimeError('Falha na origem')

    monkeypatch.setattr(state.service, 'render_pixels', fail)
    response = api.get(TILE_URL, headers=SERVICE_REFRESH)
    assert response.status_code == 502 and 'X-Tile-Refreshed' not in response.headers
    assert shared(state)[0] == previous.content


def test_refazer_sem_gravacao_confirmada_nao_se_declara_feito(state, api, monkeypatch):
    previous = api.get(TILE_URL)

    def fail(**kwargs):
        raise IOError('Storage indisponível')

    monkeypatch.setattr(state.storage, 'put_object', fail)
    state.pixels[:] = [150, 60, 80, 255]
    response = api.get(TILE_URL, headers=SERVICE_REFRESH)
    assert response.status_code == 200 and response.headers['X-Shared-Cache'] == 'UNAVAILABLE'
    assert 'X-Tile-Refreshed' not in response.headers
    assert shared(state)[0] == previous.content


def test_perda_da_trava_depois_de_gravar_nao_se_declara_feito(state, api, monkeypatch):
    from app.cache.errors import TileLockUnavailable
    original = state.cache.tile_lock

    @contextmanager
    def lost(key):
        with original(key) as lease:
            yield lease
        raise TileLockUnavailable('Concessão de geração perdida')

    monkeypatch.setattr(state.cache, 'tile_lock', lost)
    response = api.get(TILE_URL, headers=SERVICE_REFRESH)
    assert response.headers['X-Shared-Cache'] == 'UNAVAILABLE' and 'X-Tile-Refreshed' not in response.headers


def test_refazer_nao_se_aplica_ao_jpeg(state, api):
    url = TILE_URL.replace('.png', '.jpeg')
    api.get(url)
    response = api.get(url, headers=SERVICE_REFRESH)
    assert response.headers['X-Cache'] == 'HIT' and 'X-Tile-Refreshed' not in response.headers


def test_cada_refazer_volta_a_origem_com_uma_marca_nova(state, api, monkeypatch):
    tokens = []
    original = state.service.refreshing

    def refreshing(token):
        tokens.append(token)
        return original(token)

    monkeypatch.setattr(state.service, 'refreshing', refreshing)
    api.get(TILE_URL)
    for _ in range(2):
        assert api.get(TILE_URL, headers=SERVICE_REFRESH).headers['X-Tile-Refreshed'] == '1'
    assert len(set(tokens)) == 2 and state.service.retry_token is None


def textured(state):
    rows, columns = np.indices((256, 256))
    state.pixels[..., 0] = 100 + 40 * np.sin(rows / 20)
    state.pixels[..., 1] = 110 + 40 * np.cos(columns / 20)
    state.pixels[..., :3] += np.random.default_rng(3).integers(0, 12, (256, 256, 3), dtype=np.uint8)


def served(service, encoding='png', headers=None):
    from app.modules.bdc.router import create_router
    app = FastAPI()

    @app.middleware('http')
    async def identity(request, call_next):
        request.scope.setdefault('state', {})['principal'] = SimpleNamespace(subject='api', service=True)
        return await call_next(request)

    app.include_router(create_router(service), prefix='/api/bdc')
    query = '' if encoding == 'png' else '&encoding=' + encoding
    with TestClient(app) as client:
        return client.get('/api/bdc/tiles/landsat-2/scene/6/0/0.png?profile=rgb' + query, headers=headers)


def test_jpeg_fica_na_mesma_chave_e_e_servido_com_o_tipo_real(state):
    textured(state)
    first = served(state.service, 'jpeg')
    assert first.status_code == 200 and first.headers['content-type'] == 'image/jpeg'
    assert first.headers['x-shared-cache'] == 'STORED'
    key, = state.storage.metadata
    assert key.endswith(state.offline_tiles.tile_key('landsat-2', 'scene', 'rgb', 6, 0, 0))
    generated = state.calls.count('remote')
    for encoding in ('jpeg', 'png'):
        again = served(state.service, encoding)
        assert again.headers['x-cache'] == 'HIT' and again.content == first.content
        assert again.headers['content-type'] == 'image/jpeg'
    assert state.calls.count('remote') == generated
    assert warm(state)['status'] == 'already_cached'


def test_png_guardado_continua_valendo_quando_o_formato_passa_a_jpeg(state):
    textured(state)
    first = served(state.service)
    generated = state.calls.count('remote')
    again = served(state.service, 'jpeg')
    assert first.headers['content-type'] == again.headers['content-type'] == 'image/png'
    assert again.content == first.content
    assert state.calls.count('remote') == generated and state.storage.uploads == 1


@pytest.mark.parametrize('before,after', [('png', 'jpeg'), ('jpeg', 'png')])
def test_refazer_troca_o_formato_sem_criar_outra_entrada(state, before, after):
    textured(state)
    served(state.service, before)
    redone = served(state.service, after, headers={'X-Tile-Refresh': '1'})
    assert redone.headers['x-tile-refreshed'] == '1'
    assert redone.headers['content-type'] == 'image/' + after
    assert len(state.storage.metadata) == 1
    assert served(state.service, before).content == redone.content


def test_formato_desconhecido_e_recusado_na_rota(state):
    assert served(state.service, 'webp').status_code == 422
    assert not state.calls
