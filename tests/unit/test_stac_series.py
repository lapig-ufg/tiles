from datetime import date
from unittest.mock import AsyncMock, Mock

import fakeredis
import numpy as np
import pytest
import rasterio
from fastapi import FastAPI
from fastapi.testclient import TestClient
from rasterio.transform import from_origin

from app.api import layers
from app.core import mongodb
from app.modules.stac import access, point_worker, regional, series, service
from app.modules.stac.errors import Deferred
from app.tasks.cache_operations import prepare_stac_series


def test_indices():
    assert series.indices('landsat', '02', 20000, 10000, 12000) == {
        'ndvi': 0.647059, 'ndwi': -0.458333
    }
    assert series.indices('s2_harmonized', '04.00', 5000, 3000, 7000) == {
        'ndvi': 0.333333, 'ndwi': 0.2
    }
    assert series.indices('s2_harmonized', '03.00', 4000, 2000, 6000)['ndwi'] == 0.2
    assert series.indices('landsat', '02', 10000, 20000, 7000) == {'ndvi': None, 'ndwi': None}
    assert series.indices('s2_harmonized', '04.00', 1000, 1000, 1000) == {'ndvi': None, 'ndwi': None}
    assert series.clear('landsat', 64)
    for qa in range(256):
        assert series.clear('landsat', qa) == (qa & 25 == 0)
    for invalid in (1, 8, 16, None):
        assert not series.clear('landsat', invalid)
    assert series.clear('s2_harmonized', 6)
    assert not series.clear('s2_harmonized', 9)


def test_native_pixel(tmp_path):
    path = str(tmp_path / 'band.tif')
    with rasterio.open(path, 'w', driver='GTiff', width=2, height=2, count=1, dtype='uint16',
                       crs='EPSG:4326', transform=from_origin(110, -6, 0.01, 0.01), nodata=0) as out:
        out.write(np.array([[10, 20], [30, 0]], dtype='uint16'), 1)
    assert point_worker.pixel(path, 110.011, -6.005) == 20
    assert point_worker.pixel(path, 110.011, -6.015) is None
    assert point_worker.pixel(path, 108, -6) is None


def test_month_boundaries():
    windows = list(series.months('landsat', [110, -5], 2023, 2024, date(2024, 2, 29)))
    assert len(windows) == 14
    assert windows[0][1:] == (date(2024, 2, 1), date(2024, 3, 1))
    assert windows[2][1:] == (date(2023, 12, 1), date(2024, 1, 1))


def test_resume_and_shared_quota(monkeypatch):
    redis = fakeredis.FakeRedis()
    monkeypatch.setattr(regional, 'coordinator', lambda: redis)
    monkeypatch.setattr(service, 'check_coordinator', lambda r: None)
    job = Mock()
    monkeypatch.setattr(prepare_stac_series, 'apply_async', job)
    monkeypatch.setattr(series, 'scenes', lambda *a: [{'id': 'a'}, {'id': 'b'}])
    sample = Mock(side_effect=[Deferred(90), {'time': '2024-12-01', 'scene': 'a', 'ndvi': .3, 'ndwi': .1}, None])
    monkeypatch.setattr(series, 'observation', sample)
    def get():
        return series.snapshot('landsat', (110, -6), 2024, 2024)
    assert get()['months'] == 12
    get()
    job.assert_called_once()
    args = job.call_args.kwargs['args']
    series.prepare(*args)
    assert 85 <= get()['retryAfter'] <= 90
    job.assert_called_once()
    redis.delete(*list(redis.scan_iter('*:pause')), *list(redis.scan_iter('*:job')))
    get()
    series.prepare(*args)
    assert sample.call_count == 1
    series.prepare(*job.call_args.kwargs['args'])
    assert get()['rows'][0]['ndwi'] == .1
    series.prepare(*job.call_args.kwargs['args'])
    assert get()['completed'] == 1
    assert sample.call_count == 3


def test_api_requires_stac_point(monkeypatch):
    app = FastAPI()
    app.include_router(layers.router)
    client = TestClient(app)
    url = '/stac/series?campaign_id=cp&point_id=p&first=2020&last=2024'
    assert client.get(url).status_code == 401
    monkeypatch.setattr(access, 'read_secret', lambda _: 'x' * 64)
    monkeypatch.setattr(access, 'settings', {'STAC_ENABLED': True, 'STAC_CAMPAIGNS': ['cp'],
                                           'STAC_PROFILES': ['landsat-tvi-agri']})
    campaign = dict(_id='cp', imageType='landsat', initialYear=1988, finalYear=2025,
                    useDynamicMaps=True, visParams=['landsat-tvi-agri'])
    monkeypatch.setattr(access, 'fetch_campaign', AsyncMock(return_value=campaign))
    headers = {'Authorization': 'Bearer ' + 'x' * 64}
    assert client.get(url, headers=headers).status_code == 409
    campaign['imagerySource'] = 'stac'
    points = Mock(find_one=AsyncMock(return_value=None))
    monkeypatch.setattr(mongodb, 'get_points_collection', AsyncMock(return_value=points))
    assert client.get(url, headers=headers).status_code == 404
    assert points.find_one.call_args.args[0]['campaign'] == 'cp'
    points.find_one.return_value = {'lon': 110, 'lat': -6}
    monkeypatch.setattr(series, 'snapshot', Mock(return_value={'rows': []}))
    assert client.get(url, headers=headers).json() == {'rows': []}
    assert client.get(url.replace('2024', '2027'), headers=headers).status_code == 422


def test_series_with_authorized_context(monkeypatch):
    app = FastAPI()
    app.include_router(layers.router)
    client = TestClient(app)
    campaign = '66310d27-b1d1-4ceb-af6e-9bcb91db458d'
    context = dict(campaign_id=campaign, layer='landsat', first=2020, last=2024, lon=-49.5, lat=-16.7)
    path = '/stac/series/context'
    monkeypatch.setattr(access, 'read_secret', lambda _: 'x' * 64)
    monkeypatch.setattr(access, 'settings', {'STAC_ENABLED': True, 'STAC_CAMPAIGNS': [campaign]})
    monkeypatch.setattr(access, 'fetch_campaign', AsyncMock(side_effect=AssertionError))
    monkeypatch.setattr(series, 'snapshot', Mock(return_value={'rows': []}))
    headers = {'Authorization': 'Bearer ' + 'x' * 64}
    assert client.post(path, json=context).status_code == 401
    for change in [dict(lon=180), dict(first=2025), dict(lat=90), dict(url='other'), dict(layer='unknown')]:
        assert client.post(path, json=context | change, headers=headers).status_code == 422
    other = context | dict(campaign_id='aaeffdd1-e759-434d-a451-6c408b99fd37')
    assert client.post(path, json=other, headers=headers).status_code == 403
    series.snapshot.assert_not_called()
    result = client.post(path, json=context, headers=headers)
    assert result.json() == {'rows': []}
    assert 'no-store' in result.headers['cache-control']
    series.snapshot.assert_called_once_with('landsat', (-49.5, -16.7), 2020, 2024)
