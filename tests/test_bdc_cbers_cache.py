import copy
import importlib
import json
from contextlib import contextmanager
from pathlib import Path

import mongomock
import numpy as np
import pytest
import rasterio
from rasterio.transform import from_bounds

from tests.test_bdc_offline_tiles import state
from tests.unit.test_cbers_campaign_manifest import cbers_campaign


@pytest.mark.parametrize('profile', ['catalog-rgb', 'catalog-unavailable'])
def test_cbers_manifest_selection_render_and_durable_cache(state, tmp_path, monkeypatch, profile):
    from app.cache.campaign_manifest import campaign_config, manifest_for_point
    from app.modules.bdc.campaign_selection import identity
    from app.modules.bdc.catalog import STAC
    from app.modules.bdc.service import BdcService
    campaign_cache = importlib.import_module('app.modules.bdc.campaign_cache')
    quality = importlib.import_module('app.modules.bdc.local_quality')
    service_module = importlib.import_module('app.modules.bdc.service')

    collections = json.loads((Path(__file__).parent / 'fixtures/bdc_cbers_profiles.json').read_text())['collections']
    collection = next(c for c in collections if c['id'] == 'CB2B-HRC-L2-DN-1')
    path = tmp_path / 'pan.tif'
    with rasterio.open(path, 'w', driver='GTiff', width=256, height=256, count=1,
                       dtype='uint8', crs='EPSG:3857', nodata=0,
                       transform=from_bounds(0, -2445.98490512564, 2445.98490512564, 0, 256, 256)) as dst:
        dst.write(np.full((1, 256, 256), 128, dtype='uint8'))
    item = {'id': 'scene', 'collection': collection['id'],
            'geometry': {'type': 'Polygon', 'coordinates': [[[-1, -1], [1, -1], [1, 1], [-1, 1], [-1, -1]]]},
            'properties': {'start_datetime': '2021-02-01T00:00:00Z', 'eo:cloud_cover': 10},
            'assets': {'BAND1': {'type': 'image/tiff', 'href': 'https://data.inpe.br/pan.tif'}}}
    calls = []

    class Remote:
        events = []
        def json(self, url):
            calls.append(url)
            if url == STAC + '/collections':
                return {'collections': [copy.deepcopy(collection)]}
            if '/items/scene' in url:
                return copy.deepcopy(item)
            assert url.startswith(STAC + '/search?')
            return {'features': [copy.deepcopy(item)]}

    @contextmanager
    def remote(self, *, retry_token=None):
        yield Remote()

    class Bridge:
        def __init__(self, remote): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def url(self, url):
            assert url == 'https://data.inpe.br/pan.tif'
            return str(path)

    monkeypatch.setattr(BdcService, 'remote', remote)
    monkeypatch.setattr(quality, 'RangeBridge', Bridge)
    monkeypatch.setattr(service_module, 'RangeBridge', Bridge)
    monkeypatch.setenv('BDC_CACHE_DIR', str(tmp_path / 'cbers'))
    campaign = dict(cbers_campaign(profiles=[profile], defaultProfile=profile), _id='cbers', zoomLevel=14)
    point = {'_id': 'p1', 'campaign': 'cbers', 'lat': -.01, 'lon': .01}
    config = campaign_config(campaign)
    tile = next(t for t in manifest_for_point(point, config)
                if t['params']['x'] == 8192 and t['params']['y'] == 8192 and t['params']['period'] == 'WET')
    seed = identity(campaign, point, tile['params']['year'], 'WET')
    service = BdcService(tmp_path / 'selection')
    result = service.select_images(seed['params'], lambda: None)
    assert result['best_local_id'] == 'scene'
    assert result['rows'][0]['profiles'] == ['catalog-rgb']
    assert result['rows'][0]['datetime'] == '2021-02-01T00:00:00Z'
    db = mongomock.MongoClient().tvi
    db.points.insert_one(point)
    db.campaignImageSelections.insert_one(dict(seed, state='ready', result=result))
    if profile == 'catalog-unavailable':
        with pytest.raises(ValueError, match='Composição indisponível'):
            campaign_cache.generate_tile(db, campaign, point, tile['params'])
        assert state.storage.uploads == 0
        return
    stored = campaign_cache.generate_tile(db, campaign, point, tile['params'])
    assert stored['status'] == 'cached'
    assert state.storage.uploads == 1
    previous = list(calls)
    repeated = campaign_cache.generate_tile(db, campaign, point, tile['params'])
    assert repeated['status'] == 'already_cached'
    assert repeated['key'] == stored['key']
    data, stats = service.render(collection['id'], 'scene', 14, 8192, 8192, profile, 'png')
    assert data.startswith(b'\x89PNG') and stats['cache'] == 'HIT'
    assert calls == previous
