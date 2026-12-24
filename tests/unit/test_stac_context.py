import time
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import capabilities, layers
from app.modules.stac import access, service
from app.modules.stac.errors import Deferred, Prepare
from app.v2.gateway import Principal

SERVICE = Principal('tvi-api-tiles', 'conta', False, True)
CONTEXT = {
    'layer': 'landsat', 'x': 2975, 'y': 4481, 'z': 13, 'year': 2020, 'period': 'DRY',
    'visparam': 'landsat-tvi-false', 'stac_mode': 'calibrated',
}
PATH = '/stac/tile/context'


@pytest.fixture
def settings(monkeypatch):
    values = {'STAC_ENABLED': True, 'STAC_CAMPAIGNS': [], 'STAC_PROFILES': ['landsat-tvi-false', 'tvi-red']}
    monkeypatch.setattr(access, 'settings', values)
    monkeypatch.setattr(access, 'fetch_campaign', AsyncMock(side_effect=AssertionError))
    return values


@pytest.fixture
def build(settings):
    app = FastAPI()
    app.include_router(layers.router)
    app.include_router(capabilities.router)

    def make(identity=SERVICE):
        async def wrapped(scope, receive, send):
            if identity is not None:
                scope = {**scope, 'state': {'principal': identity}}
            await app(scope, receive, send)
        return TestClient(wrapped)
    return make


def test_quadricula_sai_sem_campanha_cadastrada(build, monkeypatch):
    serve = Mock(return_value=service.Result(b'png', time.time() + 300))
    monkeypatch.setattr(service, 'serve', serve)
    response = build().post(PATH, json=CONTEXT)
    assert response.content == b'png'
    assert response.headers['x-stac-visualization'] == 'calibrated'
    assert 'no-store' in response.headers['cache-control']
    values = serve.call_args.args[0]
    assert values['stac_mode'] == 'calibrated' and values['composite_mode'] == 'BEST_IMAGE'
    assert serve.call_args.kwargs == {'prepare': True}


def test_sem_identidade_validada_a_rota_nao_existe(build, monkeypatch):
    serve = Mock()
    monkeypatch.setattr(service, 'serve', serve)
    assert build(None).post(PATH, json=CONTEXT).status_code == 404
    serve.assert_not_called()


@pytest.mark.parametrize('change', [
    {'z': 5}, {'z': 19}, {'x': 2**13}, {'year': 1984}, {'year': 2200}, {'month': 13, 'period': 'MONTH'},
    {'layer': 's2_harmonized', 'visparam': 'tvi-red', 'year': 2016}, {'layer': 'cbers'},
    {'period': 'YEAR'}, {'stac_mode': 'outro'}, {'url': 'https://exemplo.test'}, {'x': '2975'},
])
def test_recusa_parametros_fora_do_contrato(build, monkeypatch, change):
    serve = Mock()
    monkeypatch.setattr(service, 'serve', serve)
    assert build().post(PATH, json=CONTEXT | change).status_code == 422
    serve.assert_not_called()


@pytest.mark.parametrize('change, status', [
    ({'STAC_ENABLED': False}, 403), ({'STAC_PROFILES': []}, 403),
    ({'STAC_LANDSAT_SOURCE': 'aws'}, 409), ({'STAC_AWS_FALLBACK': True}, 409),
])
def test_respeita_a_configuracao_do_servico(build, settings, monkeypatch, change, status):
    monkeypatch.setattr(service, 'serve', Mock())
    settings.update(change)
    assert build().post(PATH, json=CONTEXT).status_code == status


def test_origem_ocupada_informa_a_espera(build, monkeypatch):
    monkeypatch.setattr(service, 'serve', Mock(side_effect=Deferred(42)))
    response = build().post(PATH, json=CONTEXT)
    assert response.status_code == 503 and response.headers['retry-after'] == '42'


def test_quadricula_a_preparar_vai_para_a_fila_sem_campanha(monkeypatch):
    from contextlib import nullcontext
    schedule = Mock()
    monkeypatch.setattr(service, 'SyncTileCache', lambda **_: nullcontext(Mock()))
    monkeypatch.setattr(service, 'check_coordinator', Mock())
    monkeypatch.setattr(service, 'recipe_for', Mock(return_value={}))
    monkeypatch.setattr(service, 'generate', Mock(side_effect=Prepare(5)))
    monkeypatch.setattr(service, '_schedule', schedule)
    params = {'layer': 'landsat'}
    with pytest.raises(Prepare):
        service.serve(params)
    schedule.assert_not_called()
    with pytest.raises(Prepare):
        service.serve(params, prepare=True)
    assert schedule.call_args.args[1:] == (None, params)


def test_preparo_em_segundo_plano_dispensa_o_banco_de_campanhas(settings, monkeypatch):
    serve = Mock(return_value=service.Result(b'png', time.time() + 300))
    monkeypatch.setattr(service, 'serve', serve)
    config = access.context_configuration('landsat', 'landsat-tvi-false', 'original')
    values = access.validate(config, {k: v for k, v in CONTEXT.items() if k != 'stac_mode'})
    db = Mock()
    assert access.warm(db, None, None, values)['status'] == 'cached'
    db.campaign.find_one.assert_not_called()
    assert serve.call_args.args[0] == values
    settings['STAC_ENABLED'] = False
    assert access.warm(db, None, None, values) == {'status': 'failed', 'reason': 'stac_disabled'}


def test_serie_do_ponto_vale_para_a_conta_de_servico(build, settings, monkeypatch):
    from app.modules.stac import series
    monkeypatch.setattr(series, 'snapshot', Mock(return_value={'rows': []}))
    body = {'campaign_id': '66310d27-b1d1-4ceb-af6e-9bcb91db458d', 'layer': 'landsat',
            'first': 2020, 'last': 2024, 'lon': -49.5, 'lat': -16.7}
    assert build().post('/stac/series/context', json=body).status_code == 200
    settings['STAC_ENABLED'] = False
    assert build().post('/stac/series/context', json=body).status_code == 403


def test_catalogo_lista_so_o_que_o_provedor_atende(build, settings, monkeypatch):
    collections = [
        {'name': 'landsat', 'visparam': ['landsat-tvi-false', 'landsat-tvi-agri'], 'year': [1985],
         'visparam_details': [{'name': 'landsat-tvi-false', 'display_name': 'Falsa cor'},
                              {'name': 'landsat-tvi-agri'}]},
        {'name': 's2_harmonized', 'visparam': ['tvi-red']},
        {'name': 'modis', 'visparam': ['tvi-red']},
    ]
    provider = Mock(get_capabilities=AsyncMock(return_value={'collections': collections}))
    monkeypatch.setattr(capabilities, 'get_capabilities_provider', lambda: provider)
    landsat, sentinel = build().get('/api/capabilities/?provider=stac').json()
    assert landsat['visparam'] == ['landsat-tvi-false']
    assert landsat['visparam_details'] == [{'name': 'landsat-tvi-false', 'display_name': 'Falsa cor'}]
    assert landsat['year'][0] == 1985 and sentinel['year'][0] == 2017
    assert landsat['visualization'] == ['original', 'calibrated']
    settings['STAC_ENABLED'] = False
    assert build().get('/api/capabilities/?provider=stac').json() == []
