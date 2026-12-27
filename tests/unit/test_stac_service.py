import time
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path

import fakeredis
import pytest
from PIL import Image

from app.cache.errors import TileLockUnavailable
from app.modules.stac import service
from app.modules.stac.errors import Deferred, Unavailable


@pytest.fixture
def cache():
    from app.cache.sync_cache import SyncTileCache

    c = SyncTileCache()
    c.redis = fakeredis.FakeRedis()
    objects = {}

    def put_object(**kw):
        objects[kw['Key']] = kw['Body']

    class Objects:
        def get_object(self, **kw):
            from botocore.exceptions import ClientError

            if kw['Key'] not in objects:
                raise ClientError({'Error': {'Code': 'NoSuchKey'}}, 'GetObject')
            return {'Body': BytesIO(objects[kw['Key']])}

    c.s3 = Objects()
    c.s3.put_object = put_object
    return c


@pytest.fixture
def png():
    stream = BytesIO()
    Image.new('RGB', (256, 256), (55, 140, 89)).save(stream, 'PNG')
    return stream.getvalue()


@pytest.fixture
def recipe():
    return {
        'layer': 'landsat',
        'region': '6vh',
        'year': 2020,
        'period': 'WET',
        'month': 1,
        'x': 2975,
        'y': 4481,
        'z': 13,
        'collection': 'LANDSAT/LC08/C02/T1_L2',
        'visparam': 'landsat-tvi-false',
        'source': 'microsoft',
        'composite_mode': 'BEST_IMAGE',
        'bands': ['nir08', 'swir16', 'red'],
    }


def test_shared_generation(cache, recipe, png, monkeypatch):
    calls = []

    def draw(*args):
        calls.append('render')
        time.sleep(0.08)
        return png

    monkeypatch.setattr(service, 'render', draw)
    monkeypatch.setattr(service, 'search', lambda *_: calls.append('search') or [{'id': 'a'}])
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda b: service.generate(cache, recipe, b), [False, True]))
    assert calls == ['search', 'render']
    assert all(r.data == png for r in results)
    assert service.generate(cache, recipe, False).hit
    assert calls == ['search', 'render']
    service.generate(cache, dict(recipe, source='aws'), False)
    assert calls == ['search', 'render'] * 2


def test_incomplete_is_not_an_absence(cache, recipe, monkeypatch):
    def paused(*_):
        raise Deferred(42)

    monkeypatch.setattr(service, 'search', paused)
    with pytest.raises(Deferred):
        service.generate(cache, recipe, False)
    monkeypatch.setattr(service, 'search', lambda *_: [])
    result = service.generate(cache, recipe, False)
    assert result.data is None and 0 < result.expires_at - time.time() <= 3600
    monkeypatch.setattr(service, 'search', paused)
    assert service.generate(cache, recipe, True).data is None


def test_lost_lease_never_publishes(cache):
    with pytest.raises(TileLockUnavailable), cache.tile_lock('lost') as lease:
        cache.redis.delete('lock:lost')
        service.publish(cache.redis, lease, 'lost', b'old', 60)
    assert not cache.redis.exists('lost')


def test_coordinator_requires_durable_limits():
    from unittest.mock import Mock

    redis = Mock()
    redis.info.return_value = {
        'aof_enabled': 1,
        'aof_last_write_status': 'ok',
        'maxmemory_policy': 'allkeys-lru',
        'role': 'master',
    }
    with pytest.raises(Unavailable):
        service.check_coordinator(redis)
    redis.info.return_value.update(maxmemory_policy='noeviction')
    service.check_coordinator(redis)
    redis.info.return_value.update(aof_enabled=0)
    with pytest.raises(Unavailable):
        service.check_coordinator(redis)


def test_pin_empty_selection(cache, recipe, monkeypatch):
    from mongomock import MongoClient

    pins = MongoClient().tvi.stac_run_manifests
    monkeypatch.setattr(service, 'search', lambda *_: [])
    assert service.generate(cache, recipe, True, 'job', pins).empty
    cache.redis.flushall()
    monkeypatch.setattr(service, 'search', lambda *_: pytest.fail('Mudou a seleção da execução'))
    assert service.generate(cache, recipe, True, 'job', pins).empty


def test_partial_block_lru_and_bounds(cache, monkeypatch):
    from unittest.mock import Mock

    from app.modules.stac import storage

    transport = Mock(background=False)
    transport.read.return_value = b'abc'
    monkeypatch.setattr(storage, 'settings', {'STAC_BLOCK_CACHE_MIB': 1})
    bands = storage.Bands(cache.redis, transport, None)
    for identity in ('abc', 'abc', 'other'):
        assert bands.block(identity, lambda: 'url', 'tag', 0, 2) == b'abc'
    assert transport.read.call_count == 2
    assert cache.redis.zcard('stac:blocks') == 1


def test_metadata_no_credentials_persisted(cache):
    from unittest.mock import Mock

    from app.modules.stac.storage import CatalogCache

    client = Mock()
    client.json.return_value = {
        'LANDSAT_METADATA_FILE': {'PRODUCT_CONTENTS': {'LANDSAT_PRODUCT_ID': 'scene'}}
    }
    proxy = CatalogCache(client, cache.redis)
    for suffix in ['one', 'two']:
        proxy.json('https://landsateuwest.blob.core.windows.net/landsat-c2/a_MTL.json?sig=' + suffix)
    assert client.json.call_count == 1
    assert all(b'sig=' not in cache.redis.get(key) for key in cache.redis.scan_iter())


@pytest.mark.parametrize('profile,folder', [('landsat-tvi-true', 'cog'), ('tvi-red', 'jp2')])
def test_full_band_cache(cache, tmp_path, monkeypatch, profile, folder):
    from unittest.mock import Mock

    from tests.unit.test_stac_render import read_band, scene
    from tests.unit.test_stac_render import recipe as profile_recipe

    config = profile_recipe(profile, mode='BEST_IMAGE')
    config.update(version='v1', year=2020)
    item = scene(tmp_path / folder, **dict.fromkeys(config['bands'], 12000 if folder == 'cog' else 1700))
    expected = service.render(config, [item], read_band)
    item.update(revision='one', assets={key: str(value) for key, value in item['assets'].items()})
    files = {path: Path(path).read_bytes() for path in item['assets'].values()}
    transport = Mock(background=False)
    transport.head.side_effect = lambda path: (len(files[path]), 'v1')
    transport.read.side_effect = lambda path, start, end, etag: files[path][start : end + 1]
    monkeypatch.setattr(service, 'Transport', lambda *_: transport)
    monkeypatch.setattr(service, 'resolve', lambda _, s, band: s['assets'][band])
    monkeypatch.setattr(service, 'search', lambda *_: [item])
    assert service.generate(cache, config, False).data == expected
    assert transport.read.call_count == 3
    cache.redis.delete(*cache.redis.keys('stac:png:*'))
    assert service.generate(cache, config, True).data == expected
    assert transport.read.call_count == 3


def test_interactive_transfer_limit(cache):
    from unittest.mock import Mock

    from app.modules.stac.errors import Prepare
    from app.modules.stac.storage import Bands

    transport = Mock(background=False)
    bands = Bands(cache.redis, transport, None)
    bands.fetched = 8 * 1024 * 1024
    with pytest.raises(Prepare):
        bands.block('band', lambda: 'url', 'v1', 0, 20)
    transport.read.assert_not_called()


def test_expired_empty_pin_rechecks_frozen_recipe(cache, recipe, monkeypatch):
    from unittest.mock import Mock

    from mongomock import MongoClient

    pins = MongoClient().tvi.stac_run_manifests
    clock = Mock()
    clock.time.return_value = 1000
    monkeypatch.setattr(service, 'time', clock)
    search = Mock(side_effect=[[], Deferred(12), [], [{'id': 'new'}]])
    monkeypatch.setattr(service, 'search', search)

    def resume():
        return service.generate(cache, recipe, True, 'job', pins)

    assert resume().expires_at == 4600
    recipe['source'] = 'aws'
    clock.time.return_value = 4500
    assert resume().expires_at == 4600
    clock.time.return_value = 4600
    with pytest.raises(Deferred):
        resume()
    assert resume().expires_at == 8200
    assert resume().expires_at == 8200
    clock.time.return_value = 8200
    with pytest.raises(service.SelectionChanged):
        resume()
    cache.redis.flushall()
    with pytest.raises(service.SelectionChanged):
        resume()
    assert search.call_count == 4
    assert all(call.args[1]['source'] == 'microsoft' for call in search.call_args_list)


def test_resume_catalog_pages_until_complete(cache, recipe, monkeypatch):
    from unittest.mock import Mock

    from app.modules.stac.catalog import EARTH

    client = Mock()
    client.json.side_effect = [{'page': 1}, Deferred(30), {'page': 2}, {'page': 1}, {'page': 2}]
    monkeypatch.setattr(service, 'Transport', lambda *_: client)

    def search(transport, region):
        for index in (1, 2):
            assert transport.json(EARTH, params={'page': index}) == {'page': index}
        return []

    monkeypatch.setattr(service, 'search', search)
    with pytest.raises(Deferred):
        service.generate(cache, recipe, True)
    (page,) = cache.redis.keys('stac:page:*')
    assert cache.redis.ttl(page) > 900
    assert service.generate(cache, recipe, True).empty
    assert client.json.call_count == 3
    assert not cache.redis.keys('stac:page:*')
    cache.redis.delete(*cache.redis.keys('stac:manifest:*'))
    assert service.generate(cache, recipe, True).empty
    assert client.json.call_count == 5


def test_missing_png_is_repaired(cache, recipe, png, monkeypatch):
    from unittest.mock import Mock

    from botocore.exceptions import ClientError

    monkeypatch.setattr(service, 'search', lambda *_: [{'id': 'a'}])
    render = Mock(return_value=png)
    monkeypatch.setattr(service, 'render', render)
    service.generate(cache, recipe, False)
    with monkeypatch.context() as context:
        missing = ClientError({'Error': {'Code': 'NoSuchKey'}}, 'GetObject')
        context.setattr(cache.s3, 'get_object', Mock(side_effect=missing))
        assert service.generate(cache, recipe, False).data == png
    assert render.call_count == 2
    assert service.generate(cache, recipe, False).hit


def test_schedule_ownership_and_retry(cache, recipe, monkeypatch):
    from contextlib import nullcontext
    from unittest.mock import Mock

    from celery.exceptions import Retry
    from redis import Redis

    from app.modules.stac import access
    from app.tasks import offline_campaign
    from app.tasks.cache_operations import cache_warm_stac

    submit = Mock()
    monkeypatch.setattr(cache_warm_stac, 'apply_async', submit)
    service._schedule(cache, 'campaign', recipe)
    service._schedule(cache, 'campaign', recipe)
    submit.assert_called_once()
    task_id = submit.call_args.kwargs['task_id']
    key = service._schedule_key('campaign', recipe)
    monkeypatch.setattr(Redis, 'from_url', lambda *a, **kw: nullcontext(cache.redis))
    monkeypatch.setattr(offline_campaign, 'campaign_store', lambda: nullcontext(Mock()))
    monkeypatch.setattr(cache_warm_stac, 'retry', Mock(side_effect=Retry()))
    monkeypatch.setattr(
        access,
        'warm',
        Mock(side_effect=[{'status': 'deferred', 'retry_after': 90}, {'status': 'cached'}, RuntimeError()]),
    )
    cache_warm_stac.push_request(id=task_id)
    try:
        with pytest.raises(Retry):
            cache_warm_stac.run('campaign', None, recipe)
        assert cache.redis.ttl(key) > 900
        cache_warm_stac.run('campaign', None, recipe)
        assert not cache.redis.exists(key)
        cache.redis.set(key, task_id)
        with pytest.raises(RuntimeError):
            cache_warm_stac.run('campaign', None, recipe)
        assert not cache.redis.exists(key)
        cache.redis.set(key, 'other')
        assert cache_warm_stac.run('campaign', None, recipe) == {'status': 'superseded'}
        service.update_schedule(cache.redis, 'campaign', recipe, task_id, 120)
        service.update_schedule(cache.redis, 'campaign', recipe, task_id)
        assert cache.redis.get(key) == b'other'
        assert cache.redis.ttl(key) == -1
    finally:
        cache_warm_stac.pop_request()


def test_regional_candidates_are_shared_without_crossing_tile_boundaries(cache, recipe, png, monkeypatch):
    from unittest.mock import Mock

    from shapely.geometry import box, mapping

    items = [
        {'id': 'east', 'footprint': mapping(box(-49.6, -17, -49, -16)), 'priority': [0, 0, -20240819]},
        {'id': 'west', 'footprint': mapping(box(-51, -17, -50, -16)), 'priority': [0, 0, -20240826]},
    ]
    search = Mock(return_value=items)
    render = Mock(return_value=png)
    monkeypatch.setattr(service, 'search', search)
    monkeypatch.setattr(service, 'render', render)
    east = dict(recipe, x=2971, y=4481)
    west = dict(recipe, x=2945, y=4484)
    service.generate(cache, east, False)
    service.generate(cache, west, True)
    assert service.generate(cache, west, False).hit
    assert service.generate(cache, east, True).hit
    assert search.call_count == 1
    assert [call.args[1] for call in render.call_args_list] == [[{'id': 'east'}], [{'id': 'west'}]]


def test_pinned_sentinel_selection_cannot_cross_processing_levels(cache, recipe, monkeypatch):
    from mongomock import MongoClient

    pins = MongoClient().tvi.stac_run_manifests
    monkeypatch.setattr(service, 'search', lambda *_: [])
    recipe.update(layer='s2_harmonized', collection='COPERNICUS/S2_HARMONIZED', source='copernicus')
    assert service.generate(cache, recipe, True, 'job', pins).empty
    recipe.update(collection='sentinel-2-l2a', source='microsoft')
    with pytest.raises(service.SelectionChanged):
        service.generate(cache, recipe, True, 'job', pins)


def test_modes_share_selection_but_not_rendered_tiles(cache, recipe, png, monkeypatch):
    from unittest.mock import Mock

    search = Mock(return_value=[{'id': 'a'}])
    draw = Mock(return_value=png)
    monkeypatch.setattr(service, 'search', search)
    monkeypatch.setattr(service, 'render', draw)
    original = dict(recipe, stac_mode='original', vis={'min': 0})
    adjusted = dict(original, stac_mode='calibrated', vis={'min': 7}, original_vis=original['vis'])
    for params in [adjusted, original]:
        assert not service.generate(cache, params, False).hit
        assert service.generate(cache, params, True).hit
    search.assert_called_once()
    assert [call.args[0]['vis']['min'] for call in draw.call_args_list] == [7, 0]


def test_sentinel_monthly_footprint_and_seasonal_grouping(monkeypatch):
    from app.modules.stac.catalog import tile_geometry

    monkeypatch.setattr(service, 'settings', {})
    monkeypatch.setattr(service, 'resolve_s2_config_sync', lambda _: {'visparam': {}})
    monkeypatch.setattr(service, 'band_names', lambda *_: ['red'])
    params = {
        'layer': 's2_harmonized',
        'x': 2971,
        'y': 4481,
        'z': 13,
        'year': 2024,
        'month': 8,
        'period': 'MONTH',
        'stac_mode': 'original',
        'visparam': 'tvi-red',
        'composite_mode': 'BEST_IMAGE',
    }
    assert service.recipe_for(params)['bbox'] == list(tile_geometry(params).bounds)
    params['period'] = 'DRY'
    bounds = service.recipe_for(params)['bbox']
    assert bounds == service.recipe_for(dict(params, x=2970))['bbox']
    assert bounds != service.recipe_for(dict(params, x=2980))['bbox']


def test_history_restores_png_after_redis_expiry_and_isolates_revisions(cache, recipe, png, monkeypatch):
    from unittest.mock import Mock

    params = dict(recipe, stac_mode='original')
    search = Mock(return_value=[{'id': 'v1'}])
    draw = Mock(return_value=png)
    monkeypatch.setattr(service, 'search', search)
    monkeypatch.setattr(service, 'render', draw)
    original = service.generate(cache, params, True)
    assert original.expires_at == service.ARCHIVED
    cache.redis.flushall()
    restored = service.generate(cache, params, False)
    assert restored.hit and restored.data == png and restored.expires_at == service.ARCHIVED
    draw.assert_called_once()
    cache.redis.flushall()
    search.return_value = [{'id': 'v2'}]
    assert not service.generate(cache, params, False).hit
    assert draw.call_count == 2


def test_legacy_png_promoted_without_rewriting_image(cache, recipe, png, monkeypatch):
    from unittest.mock import Mock

    params = dict(recipe, stac_mode='original')
    monkeypatch.setattr(service, 'search', lambda *_: [{'id': 'v1'}])
    draw = Mock(return_value=png)
    monkeypatch.setattr(service, 'render', draw)
    write = Mock(wraps=cache.s3.put_object)
    monkeypatch.setattr(cache.s3, 'put_object', write)
    select = service.select_region
    monkeypatch.setattr(service, 'select_region', lambda *a: (False, *select(*a)[1:]))
    assert service.generate(cache, params, True).expires_at < service.ARCHIVED
    monkeypatch.setattr(service, 'select_region', select)
    assert service.generate(cache, params, False).expires_at == service.ARCHIVED
    assert [c.kwargs['ContentType'] for c in write.call_args_list] == ['image/png', 'text/plain']
    draw.assert_called_once()


def test_regional_profiles_share_only_matching_bands(cache, recipe, png, monkeypatch):
    from unittest.mock import Mock

    search = Mock(return_value=[{'id': 'v1'}])
    monkeypatch.setattr(service, 'search', search)
    monkeypatch.setattr(service, 'render', lambda *_: png)
    params = dict(recipe, stac_mode='original')
    service.generate(cache, params, True)
    other = dict(params, visparam='another', bands=params['bands'][::-1], x=params['x']+1)
    assert not service.generate(cache, other, True).hit
    search.assert_called_once()
    service.generate(cache, dict(other, bands=['green']), True)
    assert search.call_count == 2


@pytest.mark.usefixtures('visual_catalog')
def test_adaptive_keeps_monthly_and_previous_png_during_quota_pause(cache, png, monkeypatch):
    from contextlib import nullcontext
    from unittest.mock import Mock

    params = dict(layer='landsat', period='DRY', month=1, year=2025, stac_mode='original',
                  composite_mode='BEST_IMAGE', visparam='landsat-tvi-agri', x=2975, y=4481, z=13)
    monkeypatch.setattr(service, 'settings', {})
    current = service.recipe_for(params)
    assert current['version'] == service.ADAPTIVE
    assert service.recipe_for(dict(params, period='MONTH'))['version'] == 'stac-best-v2'
    region, bbox = service.tile_region(params['x'], params['y'], params['z'])
    old = dict(current, region=region, bbox=bbox, version='stac-best-v2')
    monkeypatch.setattr(service, 'search', lambda *_: [{'id': 'previous'}])
    monkeypatch.setattr(service, 'render', lambda *_: png)
    assert service.generate(cache, old, True).data == png
    monkeypatch.setattr(service, 'check_coordinator', lambda _: None)
    monkeypatch.setattr(service, 'SyncTileCache', lambda **kw: nullcontext(cache))
    monkeypatch.setattr(service, 'generate', Mock(side_effect=Deferred(60)))
    assert service.serve(params).data == png
    cache.redis.delete(*cache.redis.keys('stac:manifest:*'))
    with pytest.raises(Deferred):
        service.serve(params)
    assert service.serve(params, previous_lookup=lambda _: {'scenes': [{'id': 'previous'}]}).data == png
    with pytest.raises(Deferred):
        service.serve(params, background=True)
    with pytest.raises(Deferred):
        service.serve(dict(params, year=2024))


def test_adaptive_pin_does_not_reuse_prior_empty_selection(cache, recipe, monkeypatch):
    from mongomock import MongoClient
    from unittest.mock import Mock

    pins = MongoClient().tvi.stac_run_manifests
    search = Mock(side_effect=[[], [{'id': 'v3'}]])
    monkeypatch.setattr(service, 'search', search)
    old = dict(recipe, version='stac-best-v2', stac_mode='original')
    new = dict(old, version=service.ADAPTIVE)
    assert service.select_region(cache.redis, old, True, 'job', pins)[2]['scenes'] == []
    for _ in range(2):
        assert service.select_region(cache.redis, new, True, 'job', pins)[2]['scenes'] == [{'id': 'v3'}]
    assert search.call_count == 2
