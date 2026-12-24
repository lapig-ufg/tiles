import time
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import layers, offline_cache
from app.core import auth
from app.modules.stac import access, service
from tests.unit import test_offline_campaign_store

store = test_offline_campaign_store.store


@pytest.fixture
def client(monkeypatch, store):
    app = FastAPI()
    app.include_router(layers.router)
    app.include_router(offline_cache.router)
    app.dependency_overrides[auth.verify_admin] = lambda: True

    async def campaign(_):
        return store.db.campaign.find_one({'_id': 'test'})

    monkeypatch.setattr(access, 'fetch_campaign', campaign)
    monkeypatch.setattr(
        access,
        'settings',
        {'STAC_ENABLED': True, 'STAC_CAMPAIGNS': ['test'], 'STAC_PROFILES': ['landsat-tvi-false']},
    )
    return TestClient(app)


URL = '/landsat/12/10/10?year=2020&provider=stac&campaign_id=test'


def test_auth_before_cache(client, monkeypatch):
    generate = Mock()
    monkeypatch.setattr(service, 'serve', generate)
    assert client.get(URL).status_code == 401
    generate.assert_not_called()


def test_authorized_tile(client, monkeypatch):
    async def allow(_):
        return True

    monkeypatch.setattr(auth, 'verify_super_admin', allow)
    generate = Mock(return_value=service.Result(b'png', time.time() + 300))
    monkeypatch.setattr(service, 'serve', generate)
    assert client.get(URL, auth=('test', 'test')).content == b'png'
    assert client.get(URL.replace('test', 'other'), auth=('test', 'test')).status_code == 403
    assert client.get(URL.replace('stac', 'unknown')).status_code == 422
    assert client.get(URL.replace('/12/', '/1024/'), auth=('test', 'test')).status_code == 422
    assert generate.call_count == 1


def test_offline_origin_conflict(client, store):
    from app.cache.offline_campaign import OriginConflict

    job = store.start('test', provider='stac')
    assert job['config']['source'] == 'stac'
    with pytest.raises(OriginConflict):
        store.start('test')
    token = store.claim('test')
    store.prepare(job, token)
    item = store.next_item(job, token)
    assert item['params']['source'] == 'stac'
    assert item['key'].startswith('stac:')
    assert store.complete_item(
        job, token, item, {'status': 'deferred', 'reason': 'stac_busy', 'retry_after': 80}
    )
    updated = store.items.find_one({'_id': item['_id']})
    assert updated['attempts'] == 0 and updated['state'] == 'retry_wait'


def test_list_reserves_provider_at_request_level(client, monkeypatch):
    from app.api import cache

    app = client.app
    app.include_router(cache.router)
    submit = Mock(return_value=Mock(id='queued'))
    monkeypatch.setattr(cache.cache_warm_from_tiles_json, 'apply_async', submit)
    tile = {
        'x': 20,
        'y': 30,
        'z': 8,
        'endpoint': 'landsat',
        'params': {'year': 2020, 'period': 'WET', 'visparam': 'landsat-tvi-false'},
    }
    payload = {'campaign_id': 'test', 'provider': 'stac', 'tiles': [tile]}
    assert client.post('/api/cache/warm-tiles', json=payload).status_code == 200
    assert submit.call_args.kwargs['kwargs']['provider'] == 'stac'
    tile['params']['provider'] = 'gee'
    assert client.post('/api/cache/warm-tiles', json=payload).status_code == 422
    assert submit.call_count == 1


def test_warm_list_forwards_the_tvi_campaign_credential(client, monkeypatch):
    from app.api import cache

    client.app.include_router(cache.router)
    submit = Mock(return_value=Mock(id='queued'))
    monkeypatch.setattr(cache.cache_warm_from_tiles_json, 'apply_async', submit)
    campaign = '7f1d0c3a-5d0b-4f5e-9c1a-2b8e6f4a9d10'
    payload = {'tvi_campaign_id': campaign, 'tiles': [{'x': 20, 'y': 30, 'z': 8}]}
    assert client.post('/api/cache/warm-tiles', json=payload).status_code == 200
    assert submit.call_args.kwargs['kwargs']['tvi_campaign_id'] == campaign
    for invalid in ({'tvi_campaign_id': '../x'}, {'provider': 'stac', 'campaign_id': 'test'}):
        assert client.post('/api/cache/warm-tiles', json={**payload, **invalid}).status_code == 422
    assert submit.call_count == 1


def test_offline_worker_uses_stac_and_pins_run(client, store, monkeypatch):
    from app.tasks.offline_campaign import process_window

    generate = Mock(return_value=service.Result(b'png', time.time() + 3600))
    monkeypatch.setattr(service, 'serve', generate)
    job = store.start('test', provider='stac')
    token = store.claim('test')
    store.prepare(job, token)
    current = store.jobs.find_one({'_id': 'test'})
    process_window(store, current, token, lambda **kw: pytest.fail('GEE'), limit=1)
    assert generate.call_args.kwargs['run_id'] == job['run_id']
    assert store.items.count_documents({'state': 'completed'}) == 1


def test_disabled_by_default(client, monkeypatch):
    monkeypatch.setattr(access, 'settings', {})
    assert client.post('/api/cache/campaign/test/offline', json={'provider': 'stac'}).status_code == 403


def test_sentinel_capabilities_and_saturation(client, store, monkeypatch):
    from app.api import capabilities
    from app.modules.stac.errors import Deferred

    client.app.include_router(capabilities.router)

    async def allow(_):
        return True

    monkeypatch.setattr(auth, 'verify_super_admin', allow)
    store.db.campaign.update_one(
        {'_id': 'test'}, {'$set': {'imageType': 'sentinel-2', 'visParams': ['tvi-red']}}
    )
    monkeypatch.setitem(access.settings, 'STAC_PROFILES', ['tvi-red'])
    query = '?campaign_id=test&provider=stac'
    credentials = ('test', 'test')
    available = client.get('/api/capabilities/' + query, auth=credentials)
    assert available.json()[0]['visparam'] == ['tvi-red']
    generate = Mock(side_effect=Deferred(75))
    monkeypatch.setattr(service, 'serve', generate)
    response = client.get('/s2_harmonized/12/10/10' + query + '&year=2020', auth=credentials)
    assert response.status_code == 503 and response.headers['retry-after'] == '75'
    assert generate.call_args.args[0]['layer'] == 's2_harmonized'
    headers = {'X-STAC-Source': 'microsoft'}
    path = '/s2_harmonized/12/10/10' + query + '&year=2020'
    monkeypatch.setitem(access.settings, 'STAC_SENTINEL_SOURCE', 'copernicus')
    assert client.get(path, auth=credentials, headers=headers).status_code == 409
    monkeypatch.setitem(access.settings, 'STAC_SENTINEL_SOURCE', 'microsoft')
    generate.side_effect = None
    generate.return_value = service.Result(b'png', time.time() + 300)
    assert client.get(path, auth=credentials, headers=headers).headers['X-STAC-Source'] == 'microsoft'


def test_offline_changes_block_and_budget_waits_do_not_count(client, store):
    job = store.start('test', provider='stac')
    token = store.claim('test')
    store.prepare(job, token)
    for result, state in [
        ({'status': 'deferred', 'reason': 'stac_busy', 'retry_after': 2}, 'retry_wait'),
        ({'status': 'blocked', 'reason': 'stac_selection_changed'}, 'blocked'),
    ]:
        item = store.next_item(job, token)
        assert store.complete_item(job, token, item, result)
        updated = store.items.find_one({'_id': item['_id']})
        assert updated['state'] == state
        if state == 'retry_wait':
            assert updated['attempts'] == 0
            assert 1 <= (updated['next_retry'] - item['started_at']).total_seconds() < 5


def test_list_dispatched_only_to_stac(monkeypatch):
    import fakeredis
    import orjson

    from app.tasks import cache_operations as jobs

    server = fakeredis.FakeServer()
    monkeypatch.setattr(jobs, '_warm_job_redis', lambda: fakeredis.FakeRedis(server=server))
    worker = Mock()
    monkeypatch.setattr(jobs, 'cache_warm_stac', worker)
    monkeypatch.setattr(jobs, 'cache_warm_tile', Mock())
    monkeypatch.setattr(jobs, 'chord', Mock())
    monkeypatch.setattr(jobs, 'group', Mock())
    monkeypatch.setattr(jobs, 'celery_app', Mock())
    params = {
        'x': 12,
        'y': 10,
        'z': 10,
        'year': 2020,
        'layer': 'landsat',
        'period': 'WET',
        'month': 1,
        'visparam': 'landsat-tvi-false',
        'composite_mode': 'BEST_IMAGE',
    }
    result = jobs.cache_warm_from_tiles_json.run([params, params], provider='stac', tvi_campaign_id='test')
    assert result['total_tiles'] == 1
    worker.si.assert_called_once_with('test', result['job_id'], params)
    jobs.cache_warm_tile.si.assert_not_called()
    with jobs._warm_job_redis() as redis:
        state = orjson.loads(redis.get(jobs._warm_job_keys(result['job_id'])[0]))
        assert state['provider'] == 'stac'


def test_comparison_requires_exclusive_microsoft_source(client, monkeypatch):
    async def allow(_):
        return True

    monkeypatch.setattr(auth, 'verify_super_admin', allow)
    serve = Mock(return_value=service.Result(b'png', time.time() + 300))
    monkeypatch.setattr(service, 'serve', serve)
    options = {'auth': ('test', 'test'), 'headers': {'X-STAC-Source': 'microsoft'}}
    assert client.get(URL, **options).headers['X-STAC-Source'] == 'microsoft'
    monkeypatch.setitem(access.settings, 'STAC_AWS_FALLBACK', True)
    assert client.get(URL, **options).status_code == 409
    monkeypatch.setitem(access.settings, 'STAC_AWS_FALLBACK', False)
    monkeypatch.setitem(access.settings, 'STAC_LANDSAT_SOURCE', 'aws')
    assert client.get(URL, **options).status_code == 409
    assert serve.call_count == 1


def test_campaign_service_access(client, store, monkeypatch):
    token = 'x' * 36
    monkeypatch.setenv('STAC_SERVICE_TOKEN', token)
    headers = {
        'Authorization': 'Bearer ' + token,
        'X-STAC-Source': 'microsoft',
        'X-STAC-Visualization': 'calibrated',
    }
    generate = Mock(return_value=service.Result(None, time.time() + 300))
    monkeypatch.setattr(service, 'serve', generate)
    assert client.get(URL, headers=headers).status_code == 409
    store.db.campaign.update_one(
        {'_id': 'test'}, {'$set': {'imagerySource': 'stac', 'stacVisualization': 'calibrated'}}
    )
    response = client.get(URL, headers=headers)
    assert response.status_code == 200
    assert response.headers['x-tile-status'] == 'no_data'
    assert response.headers['x-stac-visualization'] == 'calibrated'
    assert generate.call_args.args[0]['stac_mode'] == 'calibrated'
    assert client.get(URL, headers=headers | {'Authorization': 'Bearer wrong'}).status_code == 401
    assert client.get(URL, headers=headers | {'X-STAC-Visualization': 'original'}).status_code == 409
    monkeypatch.setitem(access.settings, 'STAC_AWS_FALLBACK', True)
    assert client.get(URL, headers=headers).status_code == 409
    generate.assert_called_once()


def test_campaign_mode_invalidates_job(client, store):
    store.db.campaign.update_one(
        {'_id': 'test'}, {'$set': {'imagerySource': 'stac', 'stacVisualization': 'calibrated'}}
    )
    job = store.start('test', provider='stac')
    token = store.claim('test')
    store.prepare(job, token)
    item = store.next_item(job, token)
    assert item['params']['stac_mode'] == 'calibrated'
    assert not store.configuration_changed(job)
    store.db.campaign.update_one({'_id': 'test'}, {'$set': {'stacVisualization': 'original'}})
    assert store.configuration_changed(job)


def test_campaign_calibration_and_storage(monkeypatch):
    vis = {'min': 0}
    assert service.calibrated('tvi-rgb', vis)['min'] == [-64, -190, 6]
    assert service.calibrated('tvi-ndvi', vis) == vis == {'min': 0}
    assert 'rgb_gain' in service.calibrated('landsat-tvi-false', vis)
    monkeypatch.setattr(service, 'settings', {'S3_ENDPOINT': 'https://s3.amazonaws.com'})
    cache = Mock()
    monkeypatch.setattr(service, 'SyncTileCache', cache)
    with pytest.raises(service.Unavailable):
        service.serve({'stac_mode': 'original'})
    cache.assert_not_called()


def test_expired_manifest_reads_only_same_campaign_pin(client, store, monkeypatch):
    import json
    from unittest.mock import AsyncMock
    from app.modules.stac.errors import Deferred

    token = 'x' * 36
    monkeypatch.setenv('STAC_SERVICE_TOKEN', token)
    headers = {'Authorization': 'Bearer ' + token, 'X-STAC-Source': 'microsoft', 'X-STAC-Visualization': 'original'}
    store.db.campaign.update_one({}, {'$set': {'imagerySource': 'stac'}})
    db = Mock()
    monkeypatch.setattr(access, 'get_database', lambda: db)
    recipe = dict(layer='landsat', region='aaa', year=2020, month=1, period='DRY',
                  composite_mode='BEST_IMAGE', visparam='landsat-tvi-false', stac_mode='original')
    db.offline_cache_jobs.find_one = AsyncMock(return_value={'run_id': 'active'})
    db.stac_run_manifests.find_one = AsyncMock(return_value={'selection': json.dumps({'recipe': recipe})})

    def serve(values, campaign_id, previous_lookup):
        if not previous_lookup(dict(recipe, x=1, y=2, z=10)):
            raise Deferred(100)
        return service.Result(b'png', time.time()+100)

    monkeypatch.setattr(service, 'serve', serve)
    assert client.get(URL, headers=headers).content == b'png'
    assert db.offline_cache_jobs.find_one.call_args.args[0]['_id'] == 'test'
    assert db.stac_run_manifests.find_one.call_args.args[0] == {
        '_id': service.selection_id('active', recipe), 'run': 'active', 'blocked': {'$ne': True}
    }
    recipe['stac_mode'] = 'calibrated'
    assert client.get(URL, headers=headers).status_code == 503
