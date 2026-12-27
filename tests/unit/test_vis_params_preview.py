import sys
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import imagery, vis_params
from app.visualization import indices

NDVI = {'bands': ['NIR', 'RED'], 'min': [-0.2], 'max': [0.9], 'palette': ['ffffff', '006400'],
        'index': {'type': 'normalized_difference', 'bands': ['NIR', 'RED'], 'name': 'NDVI'}}
LC08 = 'LANDSAT/LC08/C02/T1_L2'
DOCUMENTS = {
    'tvi-ndvi': {'category': 'sentinel2', 'vis_params': NDVI,
                 'band_config': {'original_bands': ['B8', 'B4'], 'mapped_bands': ['NIR', 'RED']}},
    'tvi-red': {'category': 'sentinel2', 'band_config': {'original_bands': ['B4', 'B8A', 'B11'],
                                                         'mapped_bands': ['RED', 'NIR', 'SWIR1']},
                'vis_params': {'bands': ['NIR', 'SWIR1', 'RED'], 'min': '600, 700, 400',
                               'max': '4300, 5400, 2800', 'gamma': '1.1'}},
    'landsat-tvi-false': {'category': 'landsat', 'satellite_configs': [{'collection_id': LC08, 'vis_params': {
        'bands': ['SR_B5', 'SR_B6', 'SR_B4'], 'min': [0.05, 0.05, 0.03], 'max': [0.6, 0.55, 0.3], 'gamma': [1.2]}}]},
}


class Recorded:
    """Imagem que guarda as operações pedidas ao Earth Engine."""

    def __init__(self, steps=()):
        self.steps = steps

    def __getattr__(self, name):
        if name.startswith('__'):
            raise AttributeError(name)
        return lambda *args, **options: Recorded((*self.steps, (name, *args)))

    def did(self, name):
        return [step[1:] for step in self.steps if step[0] == name]


@pytest.fixture
def maps(monkeypatch):
    requested = []

    def get_map_id(params):
        requested.append(params)
        return {'tile_fetcher': SimpleNamespace(url_format='https://earthengine.test/{z}/{x}/{y}')}

    fake = SimpleNamespace(
        ImageCollection=lambda name: Recorded((('collection', name),)), Image=lambda image: image,
        Geometry=SimpleNamespace(Point=lambda place: place), Filter=SimpleNamespace(inList=lambda *args: args),
        data=SimpleNamespace(getMapId=get_map_id))
    monkeypatch.setitem(sys.modules, 'ee', fake)
    monkeypatch.setattr(imagery, 'ee', fake)
    monkeypatch.setattr(indices, 'ee', fake)

    async def find_one(query):
        document = DOCUMENTS.get(query['_id'])
        return document and {'_id': query['_id'], 'name': query['_id'], 'display_name': 'Exemplo', **document}

    monkeypatch.setattr(vis_params, 'get_database',
                        lambda: SimpleNamespace(vis_params=SimpleNamespace(find_one=find_one)))
    return requested


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(vis_params.router)
    for dependency in vis_params.router.dependencies:
        app.dependency_overrides[dependency.dependency] = lambda: True
    return TestClient(app)


def test_teste_de_visualizacao_conclui_a_conexao_adiada(maps, client, monkeypatch):
    from app.core import gee_auth

    monkeypatch.setattr(gee_auth, '_deferred', 'processo')
    monkeypatch.setattr(gee_auth, '_refused', (float('inf'), 'project_restricted'))
    response = preview(client, vis_param_name='tvi-ndvi', layer_type='sentinel2')
    assert response.json()['status'] == 'error'
    assert not maps


def preview(client, **body):
    return client.post('/api/vis-params/test', json={'x': 2974, 'y': 4480, 'z': 13, **body})


@pytest.mark.parametrize('body', [
    {'vis_param_name': 'tvi-ndvi', 'layer_type': 'sentinel2'},
    {'vis_params': {**NDVI, 'bands': ['B8', 'B4'], 'index': {**NDVI['index'], 'bands': ['B8', 'B4']}},
     'layer_type': 'sentinel2'},
])
def test_indice_vira_uma_banda_com_paleta(client, maps, body):
    response = preview(client, **body)
    assert response.json()['status'] == 'success', response.text
    assert response.json()['test_url'] == 'https://earthengine.test/13/2974/4480'
    asked, = maps
    assert {key: asked[key] for key in asked if key != 'image'} == {
        'bands': ['NDVI'], 'min': '-0.2', 'max': '0.9', 'palette': ['ffffff', '006400']}
    assert asked['image'].did('normalizedDifference') and asked['image'].did('rename') == [('NDVI',)]


@pytest.mark.parametrize('body', [
    {'vis_param_name': 'landsat-tvi-false'},
    {'vis_params': DOCUMENTS['landsat-tvi-false']['satellite_configs'][0]['vis_params']},
])
def test_landsat_e_convertido_para_reflectancia(client, maps, body):
    response = preview(client, **body, layer_type='landsat')
    assert response.json()['status'] == 'success', response.text
    asked, = maps
    assert asked['image'].did('collection') == [(LC08,)]
    scaled, *_ = asked['image'].did('addBands')[0]
    assert scaled.did('multiply') == [(0.0000275,)] and scaled.did('add') == [(-0.2,)]
    assert (asked['min'], asked['max'], asked['gamma']) == ('0.05,0.05,0.03', '0.6,0.55,0.3', '1.2')


def test_sentinel_usa_as_bandas_renomeadas_do_catalogo(client, maps):
    response = preview(client, vis_param_name='tvi-red')
    assert response.json()['status'] == 'success', response.text
    asked, = maps
    assert asked['image'].did('select') == [(['B4', 'B8A', 'B11'], ['RED', 'NIR', 'SWIR1'])]
    assert asked['bands'] == ['NIR', 'SWIR1', 'RED'] and asked['min'] == '600.0,700.0,400.0'


@pytest.mark.parametrize(('layer_type', 'cloud'), [('sentinel2', 'CLOUDY_PIXEL_PERCENTAGE'), ('landsat', 'CLOUD_COVER_LAND')])
def test_cena_cobre_o_centro_do_quadro_e_e_a_menos_nublada(client, maps, layer_type, cloud):
    assert preview(client, vis_params=NDVI, layer_type=layer_type).json()['status'] == 'success'
    asked, = maps
    (place,), = asked['image'].did('filterBounds')
    assert place == pytest.approx([-49.2847, -16.6572], abs=1e-4)
    assert asked['image'].did('sort') == [(cloud,)]


def test_quadro_fora_do_mapa_e_recusado(client, maps):
    response = preview(client, vis_params=NDVI, x=2 ** 13)
    assert response.json()['status'] == 'error' and not maps


def test_nome_inexistente_responde_404(client, maps):
    assert preview(client, vis_param_name='nao-existe').status_code == 404
    assert not maps


@pytest.mark.parametrize(('name', 'layer_type'), [('tvi-red', 'landsat'), ('landsat-tvi-false', 'sentinel2')])
def test_satelite_diferente_do_configurado_e_recusado(client, maps, name, layer_type):
    response = preview(client, vis_param_name=name, layer_type=layer_type)
    assert response.json()['status'] == 'error' and 'configured for' in response.json()['error']
    assert not maps
