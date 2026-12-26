import json
from unittest.mock import Mock

import fakeredis
import pytest

from app.modules.stac import admission, transport
from app.modules.stac.errors import Deferred, Missing, Unavailable

SEARCH = 'https://earth-search.aws.element84.com/v1/search'
BLOB = 'https://landsateuwest.blob.core.windows.net/landsat-c2/level-2/standard/a.tif'
BUDGET = {'window_seconds': 3600, 'requests': 1000, 'bytes': 100_000_000}


@pytest.fixture
def store(monkeypatch):
    monkeypatch.setenv('STAC_BUDGETS', json.dumps({'earth': BUDGET, 'microsoft': BUDGET}))
    return fakeredis.FakeRedis(server=fakeredis.FakeServer())


@pytest.fixture
def response(monkeypatch):
    conn = Mock()
    monkeypatch.setattr(transport, 'HTTPSConnection', conn)
    result = conn.return_value.getresponse.return_value
    result.status = 200
    result.headers = {}
    result.read1.side_effect = [b'{}', b'']
    return result


def test_replicas_share_spacing_and_background_bandwidth(store):
    with (
        admission.Lease(store, 'earth', True, 524288),
        pytest.raises(Deferred),
        admission.Lease(store, 'earth', True, 1),
    ):
        pytest.fail()
    with (
        pytest.raises(Deferred),
        admission.Lease(
            fakeredis.FakeRedis(server=store.connection_pool.connection_kwargs['server']), 'earth', False, 1
        ),
    ):
        pytest.fail()
    with pytest.raises(Unavailable), admission.Lease(store, 'earth', True, 524289):
        pytest.fail()


def test_missing_budget_or_redis_denies_request(store, response, monkeypatch):
    with pytest.raises(Unavailable):
        transport.Transport(None, False).json(SEARCH)
    monkeypatch.delenv('STAC_BUDGETS')
    with pytest.raises(Unavailable):
        transport.Transport(store, False).json(SEARCH)
    transport.HTTPSConnection.assert_not_called()


@pytest.mark.parametrize('status', [429, 503])
def test_shared_pause(store, response, status):
    response.status = status
    response.headers['Retry-After'] = '1800'
    with pytest.raises(Unavailable) as first:
        transport.Transport(store, False).json(SEARCH)
    assert not isinstance(first.value, Deferred)
    assert first.value.retry_after >= 1800
    with pytest.raises(Deferred) as second:
        transport.Transport(store, True).json(SEARCH)
    assert second.value.retry_after >= 1799
    transport.HTTPSConnection.assert_called_once()


@pytest.mark.parametrize('status', [200, 302, 206, 403, 404])
def test_invalid_ranges_stop_before_body(store, response, status):
    response.status = status
    response.headers.update({'Location': SEARCH, 'Content-Range': 'bytes 0-9/10'})
    with pytest.raises(Missing if status == 404 else Unavailable):
        transport.Transport(store, False).read(BLOB, 1, 9)
    response.read1.assert_not_called()
    transport.HTTPSConnection.assert_called_once()


@pytest.mark.parametrize('body', [b'<LANDSAT_METADATA_FILE/>', b'<LANDSAT_PRODUCT_ID>../x</LANDSAT_PRODUCT_ID>'])
def test_metadados_landsat_em_xml(store, response, body):
    url = BLOB.replace('a.tif', 'a_MTL.xml')
    product = 'LC08_L2SP_222071_20211201_20211209_02_T1'
    level1 = product.replace('L2SP', 'L1TP')
    response.read1.side_effect = [
        ''.join(f'<LANDSAT_PRODUCT_ID>{name}</LANDSAT_PRODUCT_ID>' for name in (product, level1)).encode(), b'',
    ]
    assert transport.Transport(store, True).json(url) == {
        'LANDSAT_METADATA_FILE': {'PRODUCT_CONTENTS': {'LANDSAT_PRODUCT_ID': product}}
    }
    store.flushall()
    response.read1.side_effect = [body, b'']
    with pytest.raises(Unavailable):
        transport.Transport(store, True).json(url)


def test_truncated_at_eof(store, response):
    response.status = 206
    response.headers.update({'Content-Range': 'bytes 1-2/3', 'ETag': '"v1"'})
    assert transport.Transport(store, False).read(BLOB, 1, 9, etag='"v1"') == b'{}'


@pytest.mark.parametrize(
    'url',
    [
        SEARCH.replace('https', 'http'),
        SEARCH + '/../search',
        SEARCH.replace('aws.', 'aws.evil.'),
        BLOB + '%2f..',
    ],
)
def test_invalid_urls(store, response, url):
    with pytest.raises(Unavailable):
        transport.Transport(store, False).json(url)
    transport.HTTPSConnection.assert_not_called()


def test_budget_and_policy_consistency(store, monkeypatch):
    from unittest.mock import Mock

    waits = Mock()
    monkeypatch.setattr(admission, 'stac_waits', waits)
    budget = dict(BUDGET, requests=1)
    monkeypatch.setenv('STAC_BUDGETS', json.dumps({'earth': budget}))
    with admission.Lease(store, 'earth', False, 100):
        pass
    with pytest.raises(Deferred) as denied, admission.Lease(store, 'earth', False, 100):
        pytest.fail()
    assert denied.value.retry_after >= 3599
    waits.labels.assert_called_once_with('earth', 'interactive', 'budget')
    monkeypatch.setenv('STAC_BUDGETS', json.dumps({'earth': BUDGET}))
    with pytest.raises(Unavailable) as mismatch, admission.Lease(store, 'earth', False, 100):
        pytest.fail()
    assert not isinstance(mismatch.value, Deferred)


def test_probe_and_lease_loss(store):
    with admission.Lease(store, 'earth', False, 10) as lease, pytest.raises(Unavailable):
        lease.pause(60)
    state = lease.keys[0]
    store.hset(state, mapping={'resume': 1, 'next': 0, 'recovery': 1})
    with admission.Lease(store, 'earth', False, 10) as probe:
        store.hset(state, 'next', 0)
        with pytest.raises(Deferred), admission.Lease(store, 'earth', False, 10):
            pytest.fail()
        probe.success()
        assert store.hget(state, 'resume') == b'0'
        store.zrem(probe.keys[1], probe.token)
        with pytest.raises(Unavailable):
            probe.success()


@pytest.mark.parametrize(
    'service,url',
    [
        ('aws', 'https://sentinel-s2-l1c.s3.eu-central-1.amazonaws.com/tiles/a.jp2'),
        ('cdse', 'https://eodata.dataspace.copernicus.eu/eodata/Sentinel-2/MSI/L1C/a.jp2'),
    ],
)
def test_signed_head_and_requester_pays(service, url, store, response, monkeypatch):
    budget = dict(BUDGET, request_micros=1, mib_micros=1, cost_micros=100)
    monkeypatch.setenv('STAC_BUDGETS', json.dumps({service: budget}))
    monkeypatch.setenv(f'STAC_{service.upper()}_ACCESS_KEY_ID', 'test')
    monkeypatch.setenv(f'STAC_{service.upper()}_SECRET_ACCESS_KEY', 'test')
    response.headers.update({'Content-Length': '500', 'ETag': '"v2"'})
    if service == 'cdse':
        response.status = 206
        response.headers.update({'Content-Length': '1', 'Content-Range': 'bytes 0-0/500'})
        response.read1.side_effect = [b'x']
    assert transport.Transport(store, False).head(url) == (500, '"v2"')
    headers = transport.HTTPSConnection.return_value.request.call_args.kwargs['headers']
    assert headers['Authorization'].startswith('AWS4-HMAC-SHA256')
    assert ('x-amz-request-payer' in headers) == (service == 'aws')
    if service == 'cdse':
        assert headers['Range'] == 'bytes=0-0'
    else:
        response.read1.assert_not_called()


def test_aws_without_cost_denied(store, response, monkeypatch):
    monkeypatch.setenv('STAC_BUDGETS', json.dumps({'aws': BUDGET}))
    with pytest.raises(Unavailable):
        admission.Lease(store, 'aws', False, 10)


def test_forbidden_blocks_replicas(store, response):
    response.status = 403
    for _ in range(2):
        with pytest.raises(Unavailable):
            transport.Transport(store, False).json(SEARCH)
    transport.HTTPSConnection.assert_called_once()


def test_expired_reservations_and_gradual_recovery(store, monkeypatch):
    budget = dict(BUDGET, requests=1, bytes=100)
    monkeypatch.setenv('STAC_BUDGETS', json.dumps({'earth': budget}))
    with admission.Lease(store, 'earth', True, 100) as lease:
        pass
    state, _, history = lease.keys
    event = store.zrange(history, 0, 0)[0]
    store.zadd(history, {event: 1})
    now = int(store.time()[0]) * 1000
    store.hset(state, mapping={'percent': 50, 'recovery': now - 300000, 'next': 0, 'batch': 0})
    with admission.Lease(store, 'earth', True, 70):
        assert store.hget(state, 'percent') == b'60'
        assert store.hget(state, 'bytes') == b'70'
        assert store.zcard(history) == 1


def test_mismatched_revision_and_short_read(store, response):
    response.status = 206
    response.headers.update({'Content-Range': 'bytes 0-2/3', 'ETag': '"v2"'})
    client = transport.Transport(store, False)
    with pytest.raises(Unavailable):
        client.read(BLOB, 0, 2, etag='"v1"')
    response.read1.assert_not_called()
    store.hset('stac:{microsoft}:policy', 'next', 0)
    with pytest.raises(Unavailable):
        client.read(BLOB, 0, 2, etag='"v2"')
    assert response.read1.call_count == 2


def test_background_spacing_never_sleeps(store, response, monkeypatch):
    sleep = Mock()
    monkeypatch.setattr(transport.time, 'sleep', sleep)
    client = transport.Transport(store, True)
    assert client.json(SEARCH) == {}
    with pytest.raises(Deferred):
        client.json(SEARCH)
    sleep.assert_not_called()
    transport.HTTPSConnection.assert_called_once()


def test_interactive_deadline_shared_across_calls(store, response, monkeypatch):
    clock = Mock()
    monkeypatch.setattr(transport, 'time', clock)
    clock.monotonic.return_value = 1
    client = transport.Transport(store, False)
    clock.monotonic.return_value = 18.5
    assert client.json(SEARCH) == {}
    assert transport.HTTPSConnection.call_args.kwargs['timeout'] == 0.5
    clock.monotonic.return_value = 19
    with pytest.raises(Deferred):
        client.json(SEARCH)
    transport.HTTPSConnection.assert_called_once()


def test_lower_limits_preserve_interactive_capacity(store, monkeypatch):
    budget = dict(BUDGET, rpm=10, concurrency=1, bytes_per_second=500)
    monkeypatch.setenv('STAC_BUDGETS', json.dumps({'earth': budget}))
    with pytest.raises(Unavailable):
        admission.Lease(store, 'earth', True, 10)
    with admission.Lease(store, 'earth', False, 500):
        pass
    with pytest.raises(Deferred) as delayed, admission.Lease(store, 'earth', False, 0):
        pytest.fail()
    assert delayed.value.retry_after == 6
    with pytest.raises(Deferred) as bandwidth, admission.Lease(store, 'earth', False, 1):
        pytest.fail()
    assert bandwidth.value.retry_after == 1


@pytest.mark.parametrize(
    'override',
    [{'concurrency': 3}, {'rpm': 31}, {'bytes_per_second': 0}, {'bytes_second': 1}, {'mib_micros': 1}],
)
def test_invalid_overrides_fail_closed(override, store, monkeypatch):
    monkeypatch.setenv('STAC_BUDGETS', json.dumps({'earth': dict(BUDGET, **override)}))
    with pytest.raises(Unavailable):
        admission.Lease(store, 'earth', False, 1)


def test_failed_probe_extends_pause(store, response):
    response.status = 429
    with pytest.raises(Unavailable):
        transport.Transport(store, False).json(SEARCH)
    state = 'stac:{earth}:policy'
    store.hset(state, mapping={'resume': 1, 'next': 0, 'recovery': 1})
    response.status = 500
    with pytest.raises(Unavailable) as failure:
        transport.Transport(store, False).json(SEARCH)
    assert failure.value.retry_after >= 60
    assert not isinstance(failure.value, Deferred)
    with pytest.raises(Deferred):
        transport.Transport(store, False).json(SEARCH)
    assert transport.HTTPSConnection.call_count == 2


@pytest.mark.parametrize('status', [403, 404, 206])
def test_cdse_manual_check_requires_verified_range(store, response, monkeypatch, status):
    monkeypatch.setenv('STAC_BUDGETS', json.dumps({'cdse': BUDGET}))
    monkeypatch.setenv('STAC_CDSE_ACCESS_KEY_ID', 'test')
    monkeypatch.setenv('STAC_CDSE_SECRET_ACCESS_KEY', 'test')
    key = 'stac:{cdse}:policy'
    store.hset(key, 'blocked', 1)
    url = 'https://eodata.dataspace.copernicus.eu/eodata/Sentinel-2/MSI/L1C/a.jp2'
    client = transport.Transport(store, True)
    with pytest.raises(Unavailable):
        client.head(url)
    response.status = status
    response.headers = {'ETag': '"v1"', 'Content-Range': 'bytes 0-0/500', 'Content-Length': '1'}
    response.read1.side_effect = [
        b'x' if status == 206 else b'<Code>SignatureDoesNotMatch</Code><Message>private</Message>'
    ]
    if status == 206:
        assert client.check_cdse(url) == (500, '"v1"')
        assert not store.hget(key, 'blocked')
    else:
        with pytest.raises(transport.CdseError) as exc:
            client.check_cdse(url)
        assert exc.value.status == status
        assert exc.value.code == 'SignatureDoesNotMatch'
        assert store.hget(key, 'blocked') == b'1'
    assert store.hget(key, 'events') == b'1'
    transport.HTTPSConnection.assert_called_once()


def test_cdse_signature_matches_boto3(monkeypatch):
    from datetime import datetime

    import boto3
    from botocore.config import Config

    class Captured(Exception):
        pass

    class Clock(datetime):
        @classmethod
        def utcnow(cls):
            return cls(2026, 12, 22)

    monkeypatch.setattr('botocore.auth.datetime.datetime', Clock)
    monkeypatch.setenv('STAC_CDSE_ACCESS_KEY_ID', 'test')
    monkeypatch.setenv('STAC_CDSE_SECRET_ACCESS_KEY', 'fixture')
    monkeypatch.delenv('STAC_CDSE_SESSION_TOKEN', raising=False)
    client = boto3.session.Session().client(
        's3', endpoint_url='https://eodata.dataspace.copernicus.eu', region_name='default',
        aws_access_key_id='test', aws_secret_access_key='fixture',
        config=Config(signature_version='s3v4', s3={'addressing_style': 'path'},
                      request_checksum_calculation='when_required', response_checksum_validation='when_required'),
    )

    def compare(request, **kwargs):
        _, origin, region = transport._route(request.url)
        headers = transport._headers('GET', request.url, {'Range': 'bytes=0-0'}, origin, region)
        assert headers['Accept-Encoding'] == 'identity'
        assert headers['Authorization'].encode() == request.headers['Authorization']
        raise Captured

    client.meta.events.register('before-send.s3.GetObject', compare)
    try:
        with pytest.raises(Captured):
            client.get_object(Bucket='eodata', Key='Sentinel-2/MSI/L1C/a.jp2', Range='bytes=0-0')
    finally:
        client.close()


def test_sas_response_has_separate_byte_limit(store, response):
    from app.modules.stac.catalog import TOKEN

    response.headers = {'Content-Length': str(16 * 1024 + 1)}
    with pytest.raises(Unavailable):
        transport.Transport(store, True).json(TOKEN)
    response.read1.assert_not_called()
    assert int(store.hget('stac:{microsoft}:policy', 'bytes')) == 16 * 1024


def test_budget_waits_for_enough_bytes_without_deducting_again(store, monkeypatch):
    monkeypatch.setenv('STAC_BUDGETS', json.dumps({'earth': dict(BUDGET, bytes=100)}))
    now = store.time()[0] * 1000
    store.zadd('stac:{earth}:history', {'i1:10:0': now-3000000, 'i2:90:0': now-1000000})
    store.hset('stac:{earth}:policy', mapping={'events': 2, 'bytes': 100})
    with pytest.raises(Deferred) as err:
        with admission.Lease(store, 'earth', True, 50):
            pytest.fail()
    assert 2595 <= err.value.retry_after <= 2600
    assert store.zcard('stac:{earth}:history') == 2
