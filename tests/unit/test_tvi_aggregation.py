import io
from contextlib import asynccontextmanager

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from app.api import tile_aggregation as agg


def png(color):
    buf = io.BytesIO()
    Image.new('RGBA', (256, 256), color).save(buf, 'PNG')
    return buf.getvalue()


class Cache:
    MAX_TILE_BYTES = 8388608

    def __init__(self):
        self.data = {}
        self.missing = False
        self.color = 30

    @asynccontextmanager
    async def tile_lock(self, key):
        yield True

    async def adopt_season(self, key, season):
        return False

    async def get_meta(self, key):
        return self.data.get(key)

    async def set_meta(self, key, data, ttl):
        self.data[key] = data

    async def get_png(self, key):
        if key.startswith('aggregates/'):
            return self.data.get(key)
        if self.missing:
            return None
        x, y = map(int, key.split('/')[-1][:-4].split('_'))
        return png((x % 256, y % 256, self.color + int('2021' in key), 189))

    async def set_png(self, key, data, ttl):
        self.data[key] = data


@pytest.fixture
def api(monkeypatch):
    cache = Cache()
    monkeypatch.setattr(agg, 'tile_cache', cache)
    app = FastAPI()
    app.include_router(agg.router, prefix='/api')
    with TestClient(app) as client:
        yield client, cache


def test_megatile_pixels_and_replacement(api):
    client, cache = api
    url = '/api/aggregation/megatile/landsat/21/30/6?years=2020,2021&size=2'
    result = client.get(url)
    assert result.headers['X-Cache'] == 'MISS'
    image = Image.open(io.BytesIO(result.content))
    assert image.size == (512, 1024)
    for year in range(2):
        for dy in range(2):
            for dx in range(2):
                x, y = dx * 256, (2 * year + dy) * 256
                assert image.crop((x, y, x + 256, y + 256)).tobytes() == bytes([21 + dx, 30 + dy, 30 + year, 189]) * 65536
    assert client.get(url).headers['X-Cache'] == 'HIT'
    cache.color = 90
    assert client.get(url).headers['X-Cache'] == 'MISS'
    cache.missing = True
    assert client.get(url).status_code == 409


def test_sprite_pages_and_missing_tile(api):
    client, cache = api
    url = '/api/aggregation/sprites'
    body = dict(layer='landsat', region=dict(west=-49, east=-48.99, north=-16, south=-16.01),
                years=list(range(2000, 2017)), zoom=6)
    def generate():
        response = client.post(url + '/generate', json=body)
        assert response.status_code == 202
        return url + '/' + response.json()['sprite_id'] + '/status'
    cache.missing = True
    status = generate()
    assert client.get(status).json()['status'] == 'failed'
    cache.missing = False
    assert generate() == status
    state = client.get(status).json()
    assert state['status'] == 'completed'
    assert [len(p['cells']) for p in state['pages']] == [16, 1]
    for page in state['pages']:
        image = Image.open(io.BytesIO(client.get(page['url']).content))
        assert image.width == page['columns'] * 256
    cache.color = 102
    assert client.get(state['url']).status_code == 409
    assert client.get(status).json()['status'] == 'failed'
    assert generate() == status
    assert client.get(state['url']).status_code == 200
    cache.missing = True
    assert client.get(state['url']).status_code == 409
    assert client.get(status).json()['status'] == 'failed'


@pytest.mark.parametrize('path', ['landsat/63/0/6?years=2021', 'landsat/0/0/6?years=2021,2021',
                                 'landsat/0/0/6?years=2020,2021&size=8', 'private/0/0/6?years=2021'])
def test_bounds(api, path):
    assert api[0].get('/api/aggregation/megatile/' + path).status_code in (400, 422)


def test_historical_keys_keep_compositions_separate(api, monkeypatch):
    client, cache = api
    seen = []

    async def lookup(key):
        seen.append(key)
        if key.startswith('landsat_DRY_2020_7_landsat-tvi-true/'):
            return png((11, 23, 45, 255))
        return None

    monkeypatch.setattr(cache, 'get_png', lookup)
    url = '/api/aggregation/megatile/landsat/21/30/6?years=2020&size=1&period=DRY&month=7&visparam=landsat-tvi-true'
    assert client.get(url).status_code == 200
    assert seen[0].startswith('landsat_DRY_2020_0_landsat-tvi-true_BEST_IMAGE/')
    seen.clear()
    assert client.get(url + '&compositeMode=MOSAIC').status_code == 409
    assert all('_MOSAIC/' in key for key in seen)
    assert client.get(url + '&provider=stac').status_code == 422
    assert client.get(url.replace('landsat-tvi-true', 'tvi-green')).status_code == 400
    seen.clear()
    assert client.get(url.replace('landsat/', 's2_harmonized/').replace('landsat-tvi-true', 'tvi-green')).status_code == 409
    assert seen[-1].startswith('s2_harmonized_DRY_2020_7_tvi-green/')
