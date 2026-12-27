import asyncio
import io
import threading
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from PIL import Image

from app.api import capabilities, imagery, layers
from app.core.gee_admission import GoogleAdmissionError
from app.modules.inspace import service
from app.modules.inspace.window import Window

LON, LAT, ZOOM = -49.27, -16.68, 13
X, Y = 2974, 4480
POINT = {'provider': 'inspace', 'lon': LON, 'lat': LAT, 'half_window': 4000}
PERIOD = {'period': 'DRY', 'year': 2020, 'visparam': 'landsat-tvi-false'}
LANDSAT = f'/api/layers/landsat/{X}/{Y}/{ZOOM}'
SENTINEL = f'/api/layers/s2_harmonized/{X}/{Y}/{ZOOM}'
SCENE = 'LANDSAT/LC08/C02/T1_L2/LC08_222071_20200704'
USER = {'X-Test-User': 'ana'}


def png(size, color=(200, 100, 50, 255)):
    output = io.BytesIO()
    image = Image.new('RGBA', (size, size), color)
    image.putpixel((0, 0), (1, 2, 3, 255))
    image.save(output, format='PNG')
    return output.getvalue()


class World:
    """Cache, Earth Engine e catálogo de visualizações no lugar dos serviços externos."""

    def __init__(self):
        self.pngs, self.metas, self.ttls = {}, {}, {}
        self.builds, self.downloads = [], 0
        self.thumbnail = None
        self.failure = None
        self.locks = {}
        self.vis = {'bands': ['SR_B5', 'SR_B6', 'SR_B4'], 'min': [0.05] * 3, 'max': [0.6] * 3}
        self.breaker_open = False
        self.outcomes = []
        self.persistence = 'persisted'

    async def get_png(self, key):
        return self.pngs.get(key)

    async def set_png(self, key, data, ttl=None, background=False):
        if self.persistence == 'persisted':
            self.pngs[key], self.ttls[key] = data, ttl
        return self.persistence

    async def expires_at(self, key):
        return 1.0 if key in self.pngs else None

    async def delete_meta(self, key):
        self.metas.pop(key, None)

    async def get_meta(self, key):
        return self.metas.get(key)

    async def set_meta(self, key, value, ttl=None):
        self.metas[key], self.ttls[key] = value, ttl

    @asynccontextmanager
    async def tile_lock(self, key):
        async with self.locks.setdefault(key, asyncio.Lock()):
            yield True

    def thumbnail_url(self, layer, window, lon, lat, half_window, vis, dates, composite, image_id):
        self.builds.append(SimpleNamespace(layer=layer, window=window, point=(lon, lat), vis=vis, dates=dates,
                                           composite=composite, image_id=image_id))
        if self.failure:
            raise self.failure
        return f'https://earthengine.test/{len(self.builds)}'

    async def download(self, url, **options):
        self.downloads += 1
        await asyncio.sleep(0.02)
        return self.thumbnail or png(self.builds[-1].window.size)


@pytest.fixture
def world(monkeypatch):
    world = World()
    for name in ('get_png', 'set_png', 'expires_at', 'get_meta', 'set_meta', 'delete_meta', 'tile_lock'):
        monkeypatch.setattr(service, name, getattr(world, name))
    monkeypatch.setattr(service, '_thumbnail_url', world.thumbnail_url)
    monkeypatch.setattr(service, 'http_get_bytes', world.download)

    async def is_open():
        return world.breaker_open

    async def record(outcome):
        world.outcomes.append(outcome)

    async def retry():
        return 7

    monkeypatch.setattr(service, 'get_ee_circuit_breaker', lambda: SimpleNamespace(
        is_open=is_open, seconds_until_retry=retry,
        record_success=lambda: record('ok'), record_failure=lambda: record('falha')))

    async def landsat_vis(visparam, collection):
        return dict(world.vis)

    async def sentinel_vis(visparam):
        return {'select': (['B4'], ['RED']), 'visparam': dict(world.vis)}

    async def collections():
        return {'collections': [
            {'name': name, 'year': [2020, datetime.now(timezone.utc).year], 'period': ['WET', 'DRY', 'MONTH'],
             'visparam': ['landsat-tvi-false', 'tvi-red']} for name in ('landsat', 's2_harmonized')]}

    monkeypatch.setattr(service, 'get_landsat_vis_params_async', landsat_vis)
    monkeypatch.setattr(service, 'get_landsat_collection', lambda year: 'LANDSAT/LC08/C02/T1_L2')
    monkeypatch.setattr(imagery, 'get_landsat_vis_params_async', landsat_vis)
    monkeypatch.setattr(layers, '_vis_param', sentinel_vis)
    monkeypatch.setattr(imagery, '_vis_param_for_s2', sentinel_vis)
    provider = SimpleNamespace(get_capabilities=collections)
    monkeypatch.setattr(layers, 'get_capabilities_provider', lambda: provider)
    monkeypatch.setattr(capabilities, 'get_capabilities_provider', lambda: provider)
    return world


@pytest.fixture
def client(world):
    app = FastAPI()
    app.include_router(layers.router, prefix='/api/layers')
    app.include_router(imagery.router, prefix='/api/imagery')
    app.include_router(capabilities.router)

    @app.middleware('http')
    async def gateway(request, call_next):
        # A entrada da V2 é quem identifica o usuário; a V1 chega sem identidade.
        if 'x-test-user' in request.headers:
            request.scope.setdefault('state', {})['principal'] = SimpleNamespace(
                subject='ana', service='x-test-service' in request.headers)
        return await call_next(request)

    return TestClient(app)


def get(client, path=LANDSAT, headers=USER, **changes):
    params = {**POINT, **(PERIOD if 'imageId' not in changes else {}), **changes}
    return client.get(path, params={k: v for k, v in params.items() if v is not None}, headers=headers)


def test_fora_da_v2_o_provider_nao_existe(client, world):
    for path, extra in ((LANDSAT, {}), (SENTINEL, {'visparam': 'tvi-red'}),
                        (f'/api/imagery/landsat/{X}/{Y}/{ZOOM}', {'imageId': SCENE})):
        assert get(client, path, headers={}, **extra).status_code == 404
    assert client.get('/api/capabilities/', params={'provider': 'inspace'}).status_code == 404
    assert not world.builds


def test_peca_e_o_recorte_da_miniatura_em_torno_do_ponto(client, world):
    response = get(client)
    assert response.status_code == 200 and response.headers['x-tile-provider'] == 'inspace'
    assert response.headers['content-type'] == 'image/png'
    build, = world.builds
    assert build.window == Window.around(LON, LAT, 4000, 30) and build.composite == 'MEDIAN'
    assert build.dates == {'dtStart': '2020-06-01', 'dtEnd': '2020-10-30'} and build.image_id is None
    expected = build.window.crop(Image.open(io.BytesIO(next(iter(world.pngs.values())))).convert('RGBA'), X, Y, ZOOM)
    assert list(Image.open(io.BytesIO(response.content)).getdata()) == list(expected.getdata())
    assert world.outcomes == ['ok']


def test_pecas_vizinhas_reaproveitam_a_mesma_miniatura(client, world):
    for dx, dy in ((0, 0), (1, 0), (0, 1), (-1, -1)):
        assert get(client, f'/api/layers/landsat/{X + dx}/{Y + dy}/{ZOOM}').status_code == 200
    assert get(client, f'/api/layers/landsat/{X * 2}/{Y * 2}/{ZOOM + 1}').status_code == 200
    assert len(world.builds) == 1 and world.downloads == 1


@pytest.mark.asyncio
async def test_pedidos_simultaneos_geram_uma_unica_miniatura(world, monkeypatch):
    monkeypatch.setattr(service, 'principal', lambda request: object())
    responses = await asyncio.gather(*[
        service.tile_response(None, layer='landsat', x=X + i % 2, y=Y + i % 3 - 1, z=ZOOM, lon=LON, lat=LAT,
                              half_window=4000, visparam='landsat-tvi-false', **{k: PERIOD[k] for k in ('period', 'year')},
                              month=1)
        for i in range(16)])
    assert {response.status_code for response in responses} == {200}
    assert len(world.builds) == 1 and world.downloads == 1


def test_peca_fora_da_janela_nao_consulta_o_earth_engine(client, world):
    response = get(client, f'/api/layers/landsat/{X + 5}/{Y}/{ZOOM}')
    assert response.status_code == 200 and response.headers['x-tile-status'] == 'outside_window'
    assert response.headers['cache-control'] == 'no-store'
    assert Image.open(io.BytesIO(response.content)).getchannel('A').getextrema() == (0, 0)
    assert not world.builds


def test_periodo_sem_imagem_fica_registrado_como_ausencia(client, world):
    empty = io.BytesIO()
    Image.new('RGBA', (512, 512), (0, 0, 0, 0)).save(empty, format='PNG')
    world.thumbnail = empty.getvalue()
    for _ in range(2):
        response = get(client)
        assert response.status_code == 200 and response.headers['x-tile-status'] == 'no_data'
    assert len(world.builds) == 1 and not world.pngs
    assert list(world.ttls.values()) == [service.ABSENCE_TTL]


def test_ocupacao_do_earth_engine_informa_quando_repetir(client, world):
    world.failure = GoogleAdmissionError(retry_after=2.2, reason='caller_share')
    response = get(client)
    assert response.status_code == 503 and response.headers['retry-after'] == '3'
    assert response.headers['x-error-reason'] == 'gee_busy' and not world.pngs
    world.failure = None
    assert get(client).status_code == 200


def test_miniatura_conclui_a_conexao_adiada(client, world, monkeypatch):
    import time
    from app.core import gee_auth

    monkeypatch.setattr(gee_auth, '_deferred', 'processo')
    monkeypatch.setattr(gee_auth, '_refused', (time.monotonic() + 3, 'project_restricted'))
    response = get(client)
    assert response.status_code == 503
    assert response.headers['X-Error-Reason'] == 'gee_busy'
    assert response.headers['Retry-After'] == '3'


def test_disjuntor_aberto_recusa_sem_consultar(client, world):
    world.breaker_open = True
    response = get(client)
    assert response.status_code == 503 and response.headers['retry-after'] == '7'
    assert not world.builds


def test_erro_do_earth_engine_vira_502_e_nao_fica_no_cache(client, world):
    world.failure = service.ee.EEException('Image.select: Pattern did not match any bands')
    response = get(client)
    assert response.status_code == 502 and response.headers['cache-control'].startswith('no-store')
    assert world.outcomes == ['falha'] and not world.pngs
    assert not any(key.endswith(':absent') for key in world.metas)


@pytest.mark.parametrize('failure, status', [(None, 504), ('ee', 502)])
def test_pecas_da_mesma_celula_nao_repetem_a_geracao_que_falhou(client, world, monkeypatch, failure, status):
    if failure:
        world.failure = service.ee.EEException('Computation timed out.')
    else:
        monkeypatch.setattr(service, 'DEADLINE_SECONDS', 0.005)
    first = get(client)
    monkeypatch.setattr(service, 'DEADLINE_SECONDS', 50)
    world.failure = None
    neighbor = get(client, f'/api/layers/landsat/{X + 1}/{Y}/{ZOOM}')
    assert first.status_code == neighbor.status_code == status
    assert neighbor.headers['x-error-reason'] == first.headers['x-error-reason']
    assert len(world.builds) == 1 and world.outcomes == ['falha']
    marker, = [key for key in world.metas if key.endswith(':failed')]
    assert world.ttls[marker] == service.FAILURE_TTL
    del world.metas[marker]
    assert get(client).status_code == 200


def test_miniatura_com_paleta_transparente_e_ausencia(client, world):
    output = io.BytesIO()
    empty = Image.new('P', (512, 512), 0)
    empty.save(output, format='PNG', transparency=0)
    world.thumbnail = output.getvalue()
    assert get(client).headers['x-tile-status'] == 'no_data'


def test_miniatura_fora_do_prazo_vira_504(client, world, monkeypatch):
    monkeypatch.setattr(service, 'DEADLINE_SECONDS', 0.005)
    response = get(client)
    assert response.status_code == 504 and response.headers['x-error-reason'] == 'ee_timeout'
    assert not world.pngs


def test_miniatura_de_tamanho_inesperado_e_recusada(client, world):
    world.thumbnail = png(256)
    assert get(client).status_code == 502 and not world.pngs


def test_editar_a_visualizacao_muda_a_imagem_sem_limpar_o_cache(client, world):
    get(client)
    world.vis = dict(world.vis, max=[0.5] * 3)
    get(client)
    assert len(world.builds) == 2 and len(world.pngs) == 2


@pytest.mark.parametrize('changes', [{'lon': LON + 0.01}, {'half_window': 3000}, {'year': datetime.now(timezone.utc).year},
                                     {'period': 'WET'}, {'compositeMode': 'BEST_IMAGE'}])
def test_cada_ponto_janela_periodo_e_composicao_tem_a_sua_miniatura(client, world, changes):
    get(client)
    assert get(client, **changes).status_code == 200
    assert len(world.pngs) == 2


def test_validade_segue_a_dos_demais_providers(client, world):
    get(client)
    get(client, year=datetime.now(timezone.utc).year)
    assert sorted(world.ttls.values()) == [service.PNG_TTL, service.PNG_TTL_HISTORICAL]


@pytest.mark.parametrize('changes, status, reason', [
    ({'year': 1970}, 422, 'invalid_year'), ({'visparam': 'inexistente'}, 422, 'invalid_visparam'),
    ({'period': 'ANUAL'}, 404, 'invalid_params'), ({'lon': None}, 400, 'invalid_params'),
    ({'half_window': None}, 400, 'invalid_params'),
])
def test_recusas_iguais_as_do_provider_atual(client, world, changes, status, reason):
    response = get(client, **changes)
    assert (response.status_code, response.headers['x-error-reason']) == (status, reason)
    without = {key: None for key in POINT}
    current = get(client, **{**changes, **without})
    if 'lon' not in changes and 'half_window' not in changes:
        assert (current.status_code, current.headers['x-error-reason']) == (status, reason)
    assert not world.builds


@pytest.mark.parametrize('changes', [{'half_window': 249}, {'half_window': 40_001}, {'lat': 90}, {'lon': 181},
                                     {'compositeMode': 'MAXIMO'}])
def test_parametros_fora_da_faixa_sao_recusados(client, world, changes):
    assert get(client, **changes).status_code == 422 and not world.builds


def test_zoom_fora_da_faixa(client, world):
    assert get(client, '/api/layers/landsat/1/1/5').status_code == 400 and not world.builds


def test_mediana_so_existe_no_provider_inspace(client, world):
    without = {key: None for key in POINT}
    response = get(client, compositeMode='MEDIAN', **without)
    assert response.status_code == 422 and response.headers['x-error-reason'] == 'invalid_composite_mode'
    stac = get(client, compositeMode='MEDIAN', **{**without, 'provider': 'stac'})
    assert stac.status_code == 422


def test_landsat_carrega_o_catalogo_antes_de_escolher_a_colecao(client, world, monkeypatch):
    loaded, chosen = [], []

    async def get_visparams():
        loaded.append(True)
        return {}

    async def landsat_vis(visparam, collection):
        chosen.append(collection)
        return dict(world.vis)

    monkeypatch.setattr(layers, 'get_visparams', get_visparams)
    monkeypatch.setattr(service, 'get_landsat_collection',
                        lambda year: 'da administração' if loaded else 'da tabela fixa')
    monkeypatch.setattr(service, 'get_landsat_vis_params_async', landsat_vis)

    assert get(client, LANDSAT).status_code == 200
    assert chosen == ['da administração']


@pytest.mark.parametrize('composite', ['BEST_IMAGE', 'MOSAIC', 'MEDIAN'])
def test_landsat_aceita_as_tres_composicoes(client, world, composite):
    assert get(client, compositeMode=composite).status_code == 200
    assert world.builds[0].composite == composite


def test_sentinel_e_sempre_mediana(client, world):
    response = get(client, SENTINEL, visparam='tvi-red', compositeMode='BEST_IMAGE', period='WET')
    assert response.status_code == 200
    build, = world.builds
    assert (build.layer, build.composite, build.window.size) == ('s2_harmonized', 'MEDIAN', 1024)
    assert build.vis['select'] == (['B4'], ['RED'])


def test_cena_escolhida_pelo_identificador(client, world):
    path = f'/api/imagery/landsat/{X}/{Y}/{ZOOM}'
    response = get(client, path, imageId=SCENE)
    assert response.status_code == 200 and response.headers['x-tile-provider'] == 'inspace'
    build, = world.builds
    assert build.image_id == SCENE and build.dates is None and build.point == (POINT['lon'], POINT['lat'])


@pytest.mark.parametrize('path, image_id', [
    (f'/api/imagery/landsat/{X}/{Y}/{ZOOM}', 'users/alguem/privado'),
    (f'/api/imagery/modis/{X}/{Y}/{ZOOM}', SCENE),
    ('/api/imagery/landsat/1/1/2', SCENE),
    ('/api/imagery/modis/1/1/2', 'users/alguem/privado'),
])
def test_cena_invalida_recebe_a_mesma_resposta_do_provider_atual(client, world, path, image_id):
    response = get(client, path, imageId=image_id)
    current = get(client, path, imageId=image_id, **{key: None for key in POINT})
    assert response.status_code == current.status_code == 400
    assert response.json() == current.json()
    assert not world.builds


def test_cena_aceita_a_faixa_de_zoom_da_rota_de_cenas(client, world):
    response = get(client, '/api/imagery/landsat/1/1/5', imageId=SCENE)
    assert response.status_code == 200 and response.headers['x-tile-status'] == 'outside_window'


def test_capacidades_do_provider(client, world):
    response = client.get('/api/capabilities/', params={'provider': 'inspace'}, headers=USER)
    by_name = {item['name']: item for item in response.json()}
    assert by_name['landsat']['compositeMode'] == ['MEDIAN', 'BEST_IMAGE', 'MOSAIC']
    assert by_name['s2_harmonized']['compositeMode'] == ['MEDIAN']
    assert by_name['landsat']['halfWindow'] == {'min': 250, 'max': 40_000}
    assert {item['provider'] for item in by_name.values()} == {'inspace'}
    assert 'collections' in client.get('/api/capabilities/').json()


@pytest.mark.parametrize('cause, status, reason', [
    (TimeoutError(), 504, 'ee_timeout'),
    (ConnectionError(), 502, 'ee_unavailable'),
])
def test_falha_no_download_nao_e_repetida_pelas_pecas_da_mesma_celula(client, world, monkeypatch, cause, status, reason):
    async def download(url, **options):
        world.downloads += 1
        raise HTTPException(503, 'Serviço do Earth Engine indisponível') from cause

    monkeypatch.setattr(service, 'http_get_bytes', download)
    first = get(client)
    monkeypatch.setattr(service, 'http_get_bytes', world.download)
    neighbor = get(client, f'/api/layers/landsat/{X + 1}/{Y}/{ZOOM}')
    assert first.status_code == neighbor.status_code == status
    assert neighbor.headers['x-error-reason'] == first.headers['x-error-reason'] == reason
    assert len(world.builds) == 1 and world.downloads == 1 and world.outcomes == ['falha']


@pytest.mark.asyncio
async def test_prazo_vale_mesmo_com_o_construtor_ainda_em_execucao(world, monkeypatch):
    release, finished = threading.Event(), threading.Event()

    def stuck(*args):
        release.wait(5)
        finished.set()
        return 'https://earthengine.test/1'

    monkeypatch.setattr(service, 'principal', lambda request: object())
    monkeypatch.setattr(service, '_thumbnail_url', stuck)
    monkeypatch.setattr(service, 'DEADLINE_SECONDS', 0.05)
    try:
        response = await service.tile_response(
            None, layer='landsat', x=X, y=Y, z=ZOOM, lon=LON, lat=LAT, half_window=4000,
            visparam='landsat-tvi-false', period='DRY', year=2020)
        assert response.status_code == 504 and not finished.is_set()
        assert not world.downloads
    finally:
        release.set()
    assert await asyncio.to_thread(finished.wait, 5)


def test_miniatura_e_decodificada_fora_do_laco_de_eventos(client, world, monkeypatch):
    threads = []
    original = service._is_empty

    def is_empty(data, window):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            threads.append('auxiliar')
        else:
            threads.append('laco')
        return original(data, window)

    monkeypatch.setattr(service, '_is_empty', is_empty)
    assert get(client).status_code == 200 and threads == ['auxiliar']


REFRESH = {**USER, 'X-Test-Service': '1', 'X-Tile-Refresh': '1'}


def empty_thumbnail():
    output = io.BytesIO()
    Image.new('RGBA', (512, 512), (0, 0, 0, 0)).save(output, format='PNG')
    return output.getvalue()


def test_refazer_ignora_miniatura_e_marcadores(client, world):
    get(client)
    key, = world.pngs
    world.metas[f'{key}:failed'] = {'status': 502, 'reason': 'ee_unavailable'}
    world.metas[f'{key}:absent'] = {'date': 'antes'}
    world.thumbnail = png(world.builds[0].window.size, (20, 90, 160, 255))
    response = get(client, headers=REFRESH)
    assert response.status_code == 200 and response.headers['x-tile-refreshed'] == '1'
    assert len(world.builds) == 2 and world.pngs[key] == world.thumbnail
    assert not world.metas


def test_refazer_ignora_o_marcador_de_ausencia(client, world):
    world.thumbnail = empty_thumbnail()
    get(client)
    world.thumbnail = None
    response = get(client, headers=REFRESH)
    assert response.headers['x-tile-refreshed'] == '1' and 'x-tile-status' not in response.headers
    assert world.pngs and not world.metas


def test_cabecalho_de_refazer_e_ignorado_de_quem_nao_e_a_conta_de_servico(client, world):
    get(client)
    response = get(client, headers={**USER, 'X-Tile-Refresh': '1'})
    assert response.status_code == 200 and 'x-tile-refreshed' not in response.headers
    assert len(world.builds) == 1


def test_refazer_sem_imagem_nova_preserva_a_anterior(client, world):
    get(client)
    previous = dict(world.pngs)
    world.thumbnail = empty_thumbnail()
    response = get(client, headers=REFRESH)
    assert response.headers['x-tile-status'] == 'no_data' and 'x-tile-refreshed' not in response.headers
    assert world.pngs == previous and not world.metas
    assert 'x-tile-status' not in get(client).headers


def test_refazer_de_periodo_sem_imagem_registra_a_ausencia(client, world):
    world.thumbnail = empty_thumbnail()
    get(client)
    marker, = world.metas
    world.metas[marker.removesuffix(':absent') + ':failed'] = {'status': 502, 'reason': 'ee_unavailable'}
    response = get(client, headers=REFRESH)
    assert response.headers['x-tile-status'] == 'no_data' and response.headers['x-tile-refreshed'] == '1'
    assert len(world.builds) == 2 and list(world.metas) == [marker] and world.ttls[marker] == service.ABSENCE_TTL


def test_falha_ao_refazer_nao_afeta_quem_ja_tem_a_imagem(client, world):
    original = get(client)
    world.failure = service.ee.EEException('Computation timed out.')
    response = get(client, headers=REFRESH)
    assert response.status_code == 502 and 'x-tile-refreshed' not in response.headers
    assert any(key.endswith(':failed') for key in world.metas)
    later = get(client)
    assert later.status_code == 200 and later.content == original.content


def test_refazer_sem_gravacao_confirmada_nao_se_declara_feito(client, world):
    world.thumbnail = empty_thumbnail()
    get(client)
    world.thumbnail = None
    world.persistence = 'failed'
    response = get(client, headers=REFRESH)
    assert response.status_code == 200 and 'x-tile-refreshed' not in response.headers
    assert any(key.endswith(':absent') for key in world.metas)


def test_refazer_de_cena(client, world):
    path = f'/api/imagery/landsat/{X}/{Y}/{ZOOM}'
    get(client, path, imageId=SCENE)
    response = get(client, path, headers=REFRESH, imageId=SCENE)
    assert response.headers['x-tile-refreshed'] == '1' and len(world.builds) == 2


def test_a_peca_sai_no_formato_pedido_e_a_miniatura_continua_em_png(client, world):
    wide = {'half_window': 9000}
    first = get(client, **wide)
    assert first.headers['content-type'] == 'image/png'
    key, = world.pngs
    with Image.open(io.BytesIO(world.pngs[key])) as thumbnail:
        channels = [Image.effect_noise(thumbnail.size, 12) for _ in range(3)]
        output = io.BytesIO()
        Image.merge('RGBA', (*channels, Image.new('L', thumbnail.size, 255))).save(output, 'PNG')
    world.pngs[key] = output.getvalue()
    whole, compact = get(client, **wide), get(client, encoding='jpeg', **wide)
    assert whole.headers['content-type'] == 'image/png'
    assert compact.headers['content-type'] == 'image/jpeg'
    assert len(compact.content) < len(whole.content)
    assert list(world.pngs) == [key] and world.pngs[key] == output.getvalue()
    assert world.downloads == 1
    # A peça que passa da borda da janela tem pixels sem dado.
    edge = client.get(f'/api/layers/landsat/{X + 2}/{Y}/{ZOOM}', params={**POINT, **PERIOD, **wide, 'encoding': 'jpeg'},
                      headers=USER)
    assert edge.headers['content-type'] == 'image/png'
    assert get(client, encoding='webp').status_code == 422
