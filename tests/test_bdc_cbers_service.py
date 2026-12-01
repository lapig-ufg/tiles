import copy
import json
from contextlib import contextmanager
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.modules.bdc.catalog import STAC
from app.modules.bdc.service import BdcService
from app.modules.bdc.router import create_router


COLLECTIONS = json.loads((Path(__file__).parent / 'fixtures/bdc_cbers_profiles.json').read_text())['collections']


@pytest.fixture
def catalog_service(tmp_path, monkeypatch):
    service = BdcService(tmp_path)
    calls = []
    data = {'collections': [], 'features': []}

    class Remote:
        def json(self, url):
            calls.append(url)
            if url == STAC + '/collections':
                return {'collections': copy.deepcopy(data['collections'])}
            assert url.startswith(STAC + '/search?')
            return {'features': copy.deepcopy(data['features'])}

    @contextmanager
    def remote(*, retry_token=None):
        yield Remote()

    monkeypatch.setattr(service, 'remote', remote)
    return service, data, calls


@pytest.mark.parametrize('collection', COLLECTIONS, ids=lambda c: c['id'])
def test_selection_uses_real_collection_profiles_and_interval_date(catalog_service, collection):
    service, data, calls = catalog_service
    data['collections'] = [collection]
    data['features'] = [{'id': 'scene', 'assets': collection['item_assets'],
                         'properties': {'datetime': None, 'start_datetime': '2024-01-02T00:00:00Z'}}]
    result = service.select_images(dict(collection=collection['id'], lon=0, lat=0, radius_m=1000,
                                        start='2024-01-01', end='2024-01-31', criterion='catalog_cloud'), lambda: None)
    row = result['rows'][0]
    expected = ('catalog-rgb' if collection['id'] == 'CB4A-WPM-PCA-FUSED-1' else
                'catalog-' + next(iter(collection['properties']['renders'])))
    assert row['profiles'] == [expected]
    assert row['datetime'] == '2024-01-02T00:00:00Z'
    assert 'item' not in row
    assert calls.count(STAC + '/collections') == 1


def test_best_images_loads_collection_once(catalog_service):
    service, data, calls = catalog_service
    data['collections'] = [COLLECTIONS[1]]
    result = service.best_images(COLLECTIONS[1]['id'], 0, 0, 1000, '2024-01-01', '2024-01-31', 'catalog_cloud')
    assert result['complete']
    assert calls.count(STAC + '/collections') == 1


@pytest.mark.parametrize('partitioned', [False, True])
@pytest.mark.parametrize('acquired,start,expected', [
    ('invalid', '2024-01-02T00:00:00Z', '2024-01-02T00:00:00Z'),
    ('2024-02-30T00:00:00Z', '2024-01-02T00:00:00Z', '2024-01-02T00:00:00Z'),
    (None, '2024-01-02T00:00:00Z', '2024-01-02T00:00:00Z'),
    (17, '2024-01-02T00:00:00Z', '2024-01-02T00:00:00Z'),
    ('2024-01-03T00:00:00-03:00', '2024-01-02T00:00:00Z', '2024-01-03T00:00:00-03:00'),
    ('2024-01-03T00:00:00', 'invalid', '2024-01-03T00:00:00'),
    ('invalid', 'invalid', None),
])
def test_selection_datetime_uses_first_valid_iso_value(catalog_service, partitioned, acquired, start, expected):
    service, data, calls = catalog_service
    collection = next(c for c in COLLECTIONS if c['id'] == 'CB2B-HRC-L2-DN-1')
    data['collections'] = [collection]
    data['features'] = [{'id': 'scene', 'assets': collection['item_assets'],
                         'properties': {'datetime': acquired, 'start_datetime': start}}]
    if partitioned:
        result = service.select_images(dict(collection=collection['id'], lon=0, lat=0, radius_m=1000,
                                            start='2024-01-01', end='2024-01-31', criterion='catalog_cloud'), lambda: None)
    else:
        result = service.best_images(collection['id'], 0, 0, 1000, '2024-01-01', '2024-01-31', 'catalog_cloud')
    assert result['rows'][0]['datetime'] == expected


def test_best_images_route_accepts_cbers_catalog_and_rejects_invalid_criterion(catalog_service):
    service, data, calls = catalog_service
    data['collections'] = [COLLECTIONS[1]]
    app = FastAPI()
    app.include_router(create_router(service))
    query = dict(collection=COLLECTIONS[1]['id'], lon=0, lat=0, radius_m=1000,
                 start='2024-01-01', end='2024-01-31', criterion='catalog_cloud')
    with TestClient(app) as client:
        response = client.get('/best-images', params=query)
        assert response.status_code == 200
        assert response.json()['complete']
        assert client.get('/best-images', params={**query, 'criterion': 'unusable'}).status_code == 422
        assert client.get('/best-images', params={**query, 'collection': '../CB4-bad'}).status_code == 422


def test_unknown_catalog_collection_is_rejected_before_search(catalog_service):
    service, data, calls = catalog_service
    with pytest.raises(ValueError, match='Coleção não encontrada'):
        service.best_images('CB4-WFI-L4-DN-999', 0, 0, 1000, '2024-01-01', '2024-01-31', 'catalog_cloud')
    assert calls == [STAC + '/collections']


def test_collection_without_renderable_profiles_is_rejected_before_search(catalog_service):
    service, data, calls = catalog_service
    data['collections'] = [{'id': 'CB4-FUTURE-1'}]
    with pytest.raises(ValueError, match='Composições'):
        service.best_images('CB4-FUTURE-1', 0, 0, 1000, '2024-01-01', '2024-01-31', 'catalog_cloud')
    assert calls == [STAC + '/collections']


def test_future_cbers_uses_declared_render(catalog_service):
    service, data, calls = catalog_service
    collection = copy.deepcopy(COLLECTIONS[1])
    collection['id'] = 'CB4-FUTURE-1'
    data['collections'] = [collection]
    data['features'] = [{'id': 'scene', 'assets': collection['item_assets'],
                         'properties': {'datetime': '2024-01-02T00:00:00Z'}}]
    result = service.select_images(dict(collection=collection['id'], lon=0, lat=0, radius_m=1000,
                                        start='2024-01-01', end='2024-01-31', criterion='catalog_cloud'), lambda: None)
    assert result['rows'][0]['profiles'] == ['catalog-rgb']


def test_cbers_metadata_uses_selection_retry_transport(tmp_path, monkeypatch):
    service = BdcService(tmp_path)
    tokens = []
    class Remote:
        def json(self, url):
            if url == STAC + '/collections':
                return {'collections': [COLLECTIONS[1]]}
            return {'features': []}
    @contextmanager
    def remote(*, retry_token=None):
        tokens.append(retry_token)
        yield Remote()
    monkeypatch.setattr(service, 'remote', remote)
    service.select_images(dict(collection=COLLECTIONS[1]['id'], lon=0, lat=0, radius_m=1000,
                               start='2024-01-01', end='2024-01-31', criterion='catalog_cloud'),
                          lambda: None, retry_token='authorized-retry')
    assert tokens == ['authorized-retry']
