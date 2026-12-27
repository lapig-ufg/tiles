"""Partida com o Earth Engine indisponível e conexão no primeiro pedido que precisar dele."""
import asyncio
import importlib
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import fakeredis
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.integration.test_circuit_breaker_integration import app_with_cb
from tests.unit.test_cache_reliability import cache_env

admission = importlib.import_module('app.core.gee_admission')


@pytest.fixture
def auth(monkeypatch):
    module = importlib.import_module('app.core.gee_auth')
    monkeypatch.setattr(module, '_manager', None)
    monkeypatch.setattr(module, '_deferred', None)
    monkeypatch.setattr(module, '_connection', None)
    monkeypatch.setattr(module, '_refused', (0, ''))
    monkeypatch.setattr(module, 'settings', {'TILES_ENV': 'production'})
    return module


@pytest.fixture
def initialize(auth, monkeypatch):
    pool_module = importlib.import_module('app.core.gee_pool')
    pool = Mock()
    pool.acquire.return_value = SimpleNamespace(credentials=object(), name='conta')
    monkeypatch.setattr(pool_module.ServiceAccountPool, 'get_instance', lambda: pool)
    mock = Mock()
    monkeypatch.setattr(pool_module, 'initialize_gee_transport', mock)
    yield mock
    auth.shutdown_earth_engine()


def refusal(reason='project_restricted', retry_after=900):
    return admission.GoogleAdmissionError(retry_after, reason)


@pytest.mark.parametrize('reason', ['project_restricted', 'cooldown', 'concurrency', 'startup_timeout',
                                    'coordinator_unavailable'])
def test_recusa_passageira_nao_encerra_a_partida(auth, initialize, reason):
    initialize.side_effect = [refusal(reason), None]
    auth.start_earth_engine('processo')
    assert auth.get_gee_manager() is None
    asyncio.run(auth.ensure_gee_initialized())
    assert auth.get_gee_manager()._worker_id == 'processo'
    asyncio.run(auth.ensure_gee_initialized())
    assert initialize.call_count == 2


@pytest.mark.parametrize('error', [refusal('policy_mismatch'), RuntimeError('credencial inválida')])
def test_erro_de_configuracao_encerra_a_partida(auth, initialize, error):
    initialize.side_effect = error
    with pytest.raises(type(error)):
        auth.start_earth_engine('processo')


def test_partida_adiada_nao_repete_a_tentativa_no_mesmo_processo(auth, initialize):
    initialize.side_effect = refusal()
    auth.start_earth_engine('processo')
    auth.start_earth_engine()
    assert initialize.call_count == 1


def test_sem_adiamento_nao_ha_tentativa(auth, initialize):
    asyncio.run(auth.ensure_gee_initialized())
    initialize.assert_not_called()


def test_conexao_adiada_usa_a_vaga_da_inspecao_e_respeita_a_espera_dela(auth, initialize, monkeypatch):
    limits = admission.AdmissionLimits(wait_seconds=0)
    controller = admission.RedisAdmission(fakeredis.FakeRedis(decode_responses=True), limits)
    monkeypatch.setattr(admission, 'get_admission_controller', lambda: controller)
    controller.redis.set(controller._keys('p')[-1], 'project_restricted', px=900_000)
    seen = []

    def connect(credentials):
        _, background = admission._sdk_operation.get()
        controller.acquire(project='p', background=background).release()
        seen.append(background)

    initialize.side_effect = connect
    auth.start_earth_engine('processo')
    assert not seen
    asyncio.run(auth.ensure_gee_initialized())
    assert seen == [False]


def test_pedidos_simultaneos_dividem_uma_unica_conexao(auth, initialize):
    initialize.side_effect = refusal()
    auth.start_earth_engine('processo')
    entered = threading.Event()

    def connect(credentials):
        entered.set()
        time.sleep(.2)

    initialize.side_effect = connect

    async def together():
        await asyncio.gather(*(auth.ensure_gee_initialized() for _ in range(20)))

    asyncio.run(together())
    assert entered.is_set() and initialize.call_count == 2


def test_pedido_cancelado_nao_interrompe_a_conexao_dos_demais(auth, initialize):
    initialize.side_effect = refusal()
    auth.start_earth_engine('processo')
    initialize.side_effect = lambda credentials: time.sleep(.2)

    async def together():
        first = asyncio.create_task(auth.ensure_gee_initialized())
        second = asyncio.create_task(auth.ensure_gee_initialized())
        await asyncio.sleep(.05)
        first.cancel()
        await second

    asyncio.run(together())
    assert auth.get_gee_manager() is not None


def test_nova_recusa_responde_aos_seguintes_sem_repetir_a_conexao(auth, initialize):
    initialize.side_effect = refusal(retry_after=30)
    auth.start_earth_engine('processo')
    for _ in range(3):
        with pytest.raises(admission.GoogleAdmissionError) as error:
            asyncio.run(auth.ensure_gee_initialized())
        assert error.value.reason == 'project_restricted'
    assert initialize.call_count == 2


def test_falha_da_conexao_adiada_vira_indisponibilidade_sem_detalhes(auth, initialize):
    initialize.side_effect = refusal()
    auth.start_earth_engine('processo')
    initialize.side_effect = RuntimeError('conta-interna')
    with pytest.raises(admission.GoogleAdmissionError) as error:
        asyncio.run(auth.ensure_gee_initialized())
    assert 'conta-interna' not in str(error.value)


@pytest.fixture
def offline(auth, monkeypatch):
    monkeypatch.setattr(auth, '_deferred', 'processo')
    monkeypatch.setattr(auth, 'initialize_earth_engine', Mock(side_effect=refusal(retry_after=3)))
    return auth


@pytest.mark.parametrize('module', ['timeseries', 'timeseries_ndwi'])
def test_serie_temporal_responde_indisponivel_sem_conexao(offline, module):
    from app.core.errors import capacity_exception_handler

    app = FastAPI()
    app.add_exception_handler(admission.GoogleAdmissionError, capacity_exception_handler)
    app.include_router(importlib.import_module(f'app.api.{module}').router)
    response = TestClient(app).get('/landsat/-16/-49')
    assert response.status_code == 503
    assert response.headers['X-Error-Reason'] == 'gee_busy'
    assert response.headers['Retry-After'] == '3'


def test_exploracao_responde_ocupado_sem_conexao(offline, monkeypatch):
    from app.api import explore

    app = FastAPI()
    app.include_router(explore.router)
    app.dependency_overrides[explore.require_service] = lambda: None
    response = TestClient(app).post('/series', json={
        'credential': {'accessToken': 'token-de-teste', 'projectId': 'projeto-de-teste'},
        'sensor': 'landsat', 'index': 'ndvi', 'lat': -16, 'lon': -49})
    assert response.status_code == 503
    assert response.headers['X-Error-Reason'] == 'service_busy'
    assert response.headers['Retry-After'] == '3'


def refuse_connection(layers, monkeypatch):
    # A aplicação de teste reimporta os módulos: a recusa precisa estar no que a rota usa.
    auth = importlib.import_module(layers.ensure_gee_initialized.__module__)
    monkeypatch.setattr(auth, '_deferred', 'processo')
    monkeypatch.setattr(auth, '_refused', (time.monotonic() + 3, 'project_restricted'))


TILE = '/landsat/12/34/10?period=WET&year=2020&month=7'


def test_imagem_guardada_e_servida_sem_conexao(app_with_cb, monkeypatch):
    from app.api import layers

    refuse_connection(layers, monkeypatch)
    monkeypatch.setattr(layers, 'get_png', AsyncMock(return_value=b'png'))
    with TestClient(app_with_cb) as client:
        response = client.get(TILE)
    assert (response.status_code, response.content) == (200, b'png')


def test_imagem_nova_responde_indisponivel_sem_conexao(app_with_cb, monkeypatch):
    from app.api import layers

    refuse_connection(layers, monkeypatch)
    breaker = AsyncMock()
    breaker.is_open.return_value = False
    monkeypatch.setattr(layers, 'get_ee_circuit_breaker', lambda: breaker)
    with TestClient(app_with_cb) as client:
        response = client.get(TILE)
    assert response.status_code == 503
    assert response.headers['X-Error-Reason'] == 'gee_busy'
    assert response.headers['Retry-After'] == '3'
    breaker.record_failure.assert_not_awaited()


def test_catalogo_de_cenas_responde_indisponivel_sem_conexao(offline, monkeypatch):
    from app.api import imagery

    monkeypatch.setattr(imagery, 'get_meta', AsyncMock(return_value=None))
    monkeypatch.setattr(imagery, 'get_visparams', AsyncMock(return_value={'tvi-red': {}}))
    app = FastAPI()
    app.include_router(imagery.router)
    response = TestClient(app).get('/s2_harmonized/catalog', params={
        'lat': -16, 'lon': -49, 'start': '2024-01-01', 'end': '2024-02-01', 'visparam': 'tvi-red'})
    assert response.status_code == 503, response.text
    assert response.headers['Retry-After'] == '3'


def test_cena_nova_responde_indisponivel_sem_conexao(offline, monkeypatch):
    from contextlib import asynccontextmanager
    from app.api import imagery

    @asynccontextmanager
    async def lock(key):
        yield True

    monkeypatch.setattr(imagery, 'get_meta', AsyncMock(return_value=None))
    monkeypatch.setattr(imagery, 'get_png', AsyncMock(return_value=None))
    monkeypatch.setattr(imagery, 'tile_lock', lock)
    monkeypatch.setattr(imagery, 'scene_request', lambda *args, **kwargs: ('tvi-red', 'chave'))
    app = FastAPI()
    app.include_router(imagery.router)
    response = TestClient(app).get('/s2_harmonized/12/34/10', params={'imageId': 'COPERNICUS/S2_HARMONIZED/X'})
    assert response.status_code == 503, response.text
    assert response.headers['X-Error-Reason'] == 'gee_busy'
