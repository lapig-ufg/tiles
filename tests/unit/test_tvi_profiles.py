from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import tvi_profiles as profiles


def sentinel():
    return {'name': 'test-natural', 'display_name': 'Natural', 'category': 'sentinel',
            'vis_params': {'bands': ['B4', 'B3', 'B2'], 'min': [0], 'max': [3000]}}


@pytest.fixture()
def client(monkeypatch):
    app = FastAPI()
    app.include_router(profiles.router)
    monkeypatch.setattr(profiles, 'read_secret', lambda _: 'x' * 40)
    return TestClient(app, headers={'Authorization': 'Bearer ' + 'x' * 40})


def test_scoped_access(client, monkeypatch):
    assert client.get('/internal/profiles', headers={'Authorization': 'Bearer bad'}).status_code == 401
    monkeypatch.setattr(profiles, 'read_secret', lambda _: '')
    assert client.get('/internal/profiles').status_code == 503


@pytest.mark.parametrize('field,value', [
    ('bands', ['B14', 'B3', 'B2']), ('min', [1, 2]), ('max', [-1]), ('gamma', [0]),
])
def test_rejects_invalid_ranges_and_bands(client, field, value):
    doc = sentinel()
    doc['vis_params'][field] = value
    assert client.post('/internal/profiles/check', json=doc).status_code == 422


def test_validates_all_landsat_sensors(client):
    config = {'bands': ['SR_B4', 'SR_B3', 'SR_B2'], 'min': [0], 'max': [1]}
    doc = {'name': 'landsat-custom', 'display_name': 'Natural', 'category': 'landsat',
           'satellite_configs': [{'collection_id': 'LANDSAT/LC08/C02/T1_L2', 'vis_params': config}]}
    assert client.post('/internal/profiles/check', json=doc).status_code == 200
    config['bands'][0] = 'SR_B6'
    doc['satellite_configs'][0]['collection_id'] = 'LANDSAT/LT05/C02/T1_L2'
    assert client.post('/internal/profiles/check', json=doc).status_code == 422


def test_rejects_reserved_names(client):
    assert client.post('/internal/profiles/check', json={**sentinel(), 'name': 'landsat_collections'}).status_code == 422


def test_create_and_stale_edit(client, monkeypatch):
    store = AsyncMock()
    store.update_one.return_value = Mock(matched_count=0)
    monkeypatch.setattr(profiles, 'collection', lambda: store)
    monkeypatch.setattr(profiles, 'refresh', AsyncMock())
    response = client.post('/internal/profiles/save', json={'profile':sentinel()})
    assert response.status_code == 200
    row = store.insert_one.call_args.args[0]
    assert row['_id'] == 'test-natural'
    assert 'satellite_configs' not in row
    response = client.post('/internal/profiles/save', json={'profile':sentinel(), 'revision':row['revision']})
    assert response.status_code == 409


def test_landsat_defaults_match_renderer(client, monkeypatch):
    from app.visualization.visParam import get_landsat_collection
    store = AsyncMock()
    store.find_one.return_value = None
    monkeypatch.setattr(profiles, 'collection', lambda: store)
    body = client.get('/internal/profiles/collections').json()
    assert body['revision'] is None
    for item in body['mappings']:
        for year in (item['start_year'], item['end_year']):
            assert get_landsat_collection(year) == item['collection']


@pytest.mark.parametrize('second', [
    {'start_year': 2011}, {'start_year': 2013}, {'end_year': 2000}, {'collection': 'LANDSAT/LT04/C02/T1_L2'},
])
def test_rejects_inconsistent_landsat_years(client, second):
    rows = [{'start_year': 1985, 'end_year': 2011, 'collection': 'LANDSAT/LT05/C02/T1_L2'},
            {'start_year': 2012, 'end_year': 2020, 'collection': 'LANDSAT/LE07/C02/T1_L2', **second}]
    assert client.post('/internal/profiles/collections', json={'mappings': rows}).status_code == 422


def test_saved_landsat_years_drive_renderer_and_reject_stale_edit(client, monkeypatch):
    from app.models.vis_params import LandsatCollectionMapping
    from app.visualization.catalog_config import landsat_collection
    store = AsyncMock()
    store.update_one.return_value = Mock(matched_count=0)
    monkeypatch.setattr(profiles, 'collection', lambda: store)
    monkeypatch.setattr(profiles, 'refresh', AsyncMock())
    rows = [{'start_year': 2012, 'end_year': 2020, 'collection': 'LANDSAT/LC08/C02/T1_L2'},
            {'start_year': 1985, 'end_year': 2011, 'collection': 'LANDSAT/LE07/C02/T1_L2'}]
    response = client.post('/internal/profiles/collections', json={'mappings': rows})
    assert response.status_code == 200
    mapping = LandsatCollectionMapping(**store.insert_one.call_args.args[0])
    assert landsat_collection(2000, mapping) == 'LANDSAT/LE07/C02/T1_L2'
    assert landsat_collection(2013, mapping) == 'LANDSAT/LC08/C02/T1_L2'
    stale = {'mappings': rows, 'revision': response.json()['revision']}
    assert client.post('/internal/profiles/collections', json=stale).status_code == 409
