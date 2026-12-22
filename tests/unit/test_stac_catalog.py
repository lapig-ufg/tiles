import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
from unittest.mock import Mock

import pytest
from shapely.geometry import box, mapping

from app.modules.stac import catalog
from app.modules.stac.catalog import resolve, search
from app.modules.stac.errors import Deferred, Missing, Unavailable


@pytest.fixture(autouse=True)
def isolate_sas(monkeypatch):
    monkeypatch.setattr(catalog, '_sas', {})


def recipe(sensor='LC09', source='microsoft'):
    return {
        'layer': 'landsat',
        'source': source,
        'collection': f'LANDSAT/{sensor}/C02/T1_L2',
        'dates': ['2026-12-01', '2027-01-01'],
        'bbox': [-50, -17, -49, -16],
        'composite_mode': 'BEST_IMAGE',
        'bands': ['red'],
    }


def landsat(sensor='LC09', day='07', cloud=12):
    date = f'202612{day}'
    product = f'{sensor}_L2SP_222072_{date}_20261231_02_T1'
    instrument = {'LT05': 'tm', 'LE07': 'etm'}.get(sensor, 'oli-tirs')
    base = f's3://usgs-landsat/collection02/level-2/standard/{instrument}/2026/222/072/{product}/{product}'
    red = 4 if sensor.startswith('LC') else 3
    return {
        'id': product.replace('_20261231_', '_'),
        'collection': 'landsat-c2-l2',
        'geometry': mapping(box(-51, -18, -49, -16)),
        'properties': {
            'datetime': f'2026-12-{day}T12:00:00Z',
            'eo:cloud_cover': cloud,
            'platform': f'landsat-{sensor[-1]}',
            'landsat:cloud_cover_land': 12,
            'landsat:collection_category': 'T1',
            'landsat:collection_number': '02',
        },
        'assets': {
            'red': {'href': f'{base}_SR_B{red}.TIF'},
            'qa_pixel': {'href': f'{base}_QA_PIXEL.TIF'},
            'mtl.json': {'href': f'{base}_MTL.json'},
        },
    }


def page(*items):
    return {
        'type': 'FeatureCollection',
        'numberMatched': len({item['id'] for item in items}),
        'numberReturned': len(items),
        'features': list(items),
        'links': [],
    }


def metadata(item):
    product = item['assets']['red']['href'].split('/')[-2]
    return {'LANDSAT_METADATA_FILE': {'PRODUCT_CONTENTS': {'LANDSAT_PRODUCT_ID': product}}}


TOKEN = {'token': 'sig=test&se=2099-01-01T00:00:00Z', 'msft:expiry': '2099-01-01T00:00:00Z'}


@pytest.mark.parametrize('sensor', ['LT05', 'LE07', 'LC08', 'LC09'])
def test_landsat_copy(sensor):
    item = landsat(sensor)
    transport = Mock()
    transport.json.side_effect = [page(item), TOKEN, metadata(item)]
    (scene,) = search(transport, recipe(sensor))
    assert scene['id'] == item['id']
    assert 'sig=' not in json.dumps(scene)
    assert 'sig=test' in resolve(transport, scene, 'red')
    assert transport.json.call_count == 3


def test_best_image_and_mosaic_order():
    a, b, c = landsat(cloud=40), landsat(day='08'), landsat(day='09', cloud=39)
    outside = landsat(day='10')
    outside['properties']['datetime'] = '2027-01-01T00:00:00Z'
    missing = landsat(day='11', cloud=39.5)
    del missing['assets']['red']
    transport = Mock()
    transport.json.side_effect = [page(a, b, c, b, outside, missing, landsat('LC08')), metadata(b)]
    config = recipe(source='aws')
    (scene,) = search(transport, config)
    assert scene['id'] == b['id']
    config.update(composite_mode='MOSAIC')
    transport.json.side_effect = [page(c, a, b), metadata(a), metadata(b), metadata(c)]
    scenes = search(transport, config)
    assert [s['id'] for s in scenes] == [a['id'], b['id'], c['id']]
    assert all(s['assets']['qa_pixel'].endswith('_QA_PIXEL.TIF') for s in scenes)


def test_incomplete_page_and_invalid_geometry():
    transport = Mock()
    transport.json.return_value = dict(page(), numberMatched=2)
    with pytest.raises(Unavailable):
        search(transport, recipe())
    item = landsat()
    item['geometry'] = {'type': 'Polygon', 'coordinates': []}
    transport.json.return_value = page(item)
    with pytest.raises(Unavailable):
        search(transport, recipe())
    transport.json.return_value = page()
    assert search(transport, recipe()) == []


def test_pagination():
    item = landsat()
    link = {'rel': 'next', 'href': 'https://earth-search.aws.element84.com/v1/search?next=cursor'}
    transport = Mock()
    transport.json.side_effect = [
        dict(page(landsat('LC08')), links=[link], numberMatched=2),
        dict(page(item), numberMatched=2),
        metadata(item),
    ]
    assert search(transport, recipe(source='aws'))[0]['id'] == item['id']
    assert transport.json.call_args_list[1].kwargs['params']['next'] == 'cursor'


def test_fallback_only_for_missing_copy():
    item = landsat()
    transport = Mock()
    config = dict(recipe(), aws_fallback=True)
    transport.json.side_effect = [page(item), TOKEN, Missing(), metadata(item)]
    (scene,) = search(transport, config)
    assert resolve(transport, scene, 'red').startswith('https://usgs-landsat.')
    for response in (Deferred(), metadata(landsat('LT05'))):
        transport = Mock()
        transport.json.side_effect = [page(item), response]
        with pytest.raises(Unavailable):
            search(transport, config)


@pytest.mark.parametrize('granule_field', ['s2:granule_id', 's2:tile_id'])
def test_sentinel_granule(granule_field):
    product = 'S2A_MSIL1C_20261219T133221_N0513_R081_T22KFG_20261219T164408'
    item = {
        'id': 'S2A_22KFG_20261219_0_L1C',
        'collection': 'sentinel-2-l1c',
        'geometry': mapping(box(-51, -18, -49, -16)),
        'properties': {
            'datetime': '2026-12-19T13:37:01Z',
            'platform': 'sentinel-2a',
            'eo:cloud_cover': 87,
            's2:product_type': 'S2MSI1C',
            's2:processing_baseline': '05.13',
            's2:product_uri': product + '.SAFE',
            granule_field: 'S2A_OPER_MSI_L1C_TL_2APS_20261219T164408_A060024_T22KFG_N05.13',
            's2:datastrip_id': 'S2A_OPER_MSI_L1C_DS_2APS_20261219T164408_S20261219T133223_N05.13',
        },
        'assets': {'nir08': {'href': 's3://sentinel-s2-l1c/tiles/22/K/FG/2026/12/19/0/B8A.jp2'}},
    }
    config = dict(recipe(source='aws'), layer='s2_harmonized', bands=['nir08'], composite_mode='MOSAIC')
    transport = Mock()
    transport.json.return_value = page(item)
    (scene,) = search(transport, config)
    assert scene['baseline'] == '05.13'
    assert resolve(transport, scene, 'nir08').endswith('/B8A.jp2')
    config.update(source='copernicus')
    path = (
        f's3://eodata/Sentinel-2/MSI/L1C/2026/12/19/{product}.SAFE/GRANULE/'
        'L1C_T22KFG_A060024_20261219T133223/IMG_DATA/T22KFG_20261219T133221_B8A.jp2'
    )
    copy = {
        'id': product,
        'assets': {'B8A': {'href': path}},
        'properties': {
            'processing:version': '05.13',
            'eopf:datastrip_id': item['properties']['s2:datastrip_id'],
        },
    }
    transport.json.side_effect = [page(item), copy]
    (scene,) = search(transport, config)
    assert resolve(transport, scene, 'nir08').startswith('https://eodata.dataspace.copernicus.eu/')
    copy['assets']['B8A']['href'] = path.replace('A060024', 'A060023')
    transport.json.side_effect = [page(item), copy]
    with pytest.raises(Unavailable):
        search(transport, config)


@pytest.mark.parametrize('items', [[], [landsat('LC08')]])
def test_next_after_reported_total(items):
    transport = Mock()
    link = {'rel': 'next', 'href': 'https://earth-search.aws.element84.com/v1/search?next=cursor'}
    transport.json.return_value = dict(page(*items), links=[link])
    assert search(transport, recipe()) == []
    assert transport.json.call_count == 1


def test_reject_foreign_cursor():
    transport = Mock()
    link = {'rel': 'next', 'href': 'https://invalid.example/v1/search?next=cursor'}
    transport.json.return_value = dict(page(landsat()), numberMatched=2, links=[link])
    with pytest.raises(Unavailable):
        search(transport, recipe())
    assert transport.json.call_count == 1


def test_pagination_must_advance():
    item = landsat('LC08')
    link = {'rel': 'next', 'href': 'https://earth-search.aws.element84.com/v1/search?next=cursor'}
    transport = Mock()
    transport.json.return_value = dict(page(item), numberMatched=2, links=[link])
    with pytest.raises(Unavailable):
        search(transport, recipe())


def test_expired_sas_cannot_trigger_fallback():
    transport = Mock()
    transport.json.side_effect = [page(landsat()), {'token': 'sig=test&se=2001-01-01T00:00:00Z'}]
    with pytest.raises(Unavailable):
        search(transport, dict(recipe(), aws_fallback=True))
    assert transport.json.call_count == 2


def test_excludes_tier_two_and_disjoint_geometry():
    tier_two = landsat()
    tier_two['properties']['landsat:collection_category'] = 'T2'
    outside = landsat(day='08')
    outside['geometry'] = mapping(box(-41, -18, -39, -16))
    transport = Mock()
    transport.json.return_value = page(tier_two, outside)
    assert search(transport, recipe()) == []


def test_overlapping_pages_require_all_distinct_ids():
    a, b, c, d = [landsat('LC08', day=f'0{day}') for day in range(1, 5)]
    link = {'rel': 'next', 'href': catalog.EARTH + '?next=cursor'}
    first = dict(page(a, b), numberMatched=4, links=[link])
    second = dict(page(b, c), numberMatched=4)
    transport = Mock()
    transport.json.side_effect = [first, second]
    with pytest.raises(Unavailable):
        search(transport, recipe())
    second['links'] = [dict(link, href=catalog.EARTH + '?next=last')]
    transport.json.side_effect = [first, second, dict(page(d), numberMatched=4)]
    assert search(transport, recipe()) == []
    assert transport.json.call_count == 5


def test_sas_shared_between_concurrent_transports():
    clients = [Mock() for _ in range(4)]
    barrier = Barrier(len(clients))
    scene = {'assets': {'red': catalog.AZURE + 'red.TIF'}}

    def sign(client):
        client.json.return_value = TOKEN
        barrier.wait(timeout=5)
        return resolve(client, scene, 'red')

    with ThreadPoolExecutor(len(clients)) as pool:
        assert len(set(pool.map(sign, clients))) == 1
    assert sum(client.json.call_count for client in clients) == 1


def test_sas_refresh_and_fork(monkeypatch):
    expiry = datetime.now(timezone.utc) + timedelta(minutes=1)
    monkeypatch.setattr(catalog, '_sas', {catalog.TOKEN: (expiry, 'sig=old')})
    scene = {'assets': {'red': catalog.AZURE + 'red.TIF'}}
    transport = Mock()
    transport.json.return_value = TOKEN
    assert 'sig=test' in resolve(transport, scene, 'red')
    with catalog._sas_locks[catalog.TOKEN]:
        catalog._reset_sas()
        assert not catalog._sas_locks[catalog.TOKEN].locked()
    assert 'sig=test' in resolve(transport, scene, 'red')
    assert transport.json.call_count == 2


def test_best_image_uses_tile_coverage_before_cloud_and_reuses_region():
    outside = landsat(day='10', cloud=0)
    outside['geometry'] = mapping(box(-50.6, -16.86, -50.3, -16.4))
    partial = landsat(day='11', cloud=0)
    partial['geometry'] = mapping(box(-49.41, -17, -49, -16))
    clear = landsat(day='12', cloud=1)
    transport = Mock()
    transport.json.return_value = page(partial, outside, clear)
    config = dict(recipe(), bbox=[-50.625, -16.875, -49.21875, -15.46875])
    candidates = catalog.regional_search(transport, config)
    east = dict(config, x=2971, y=4481, z=13)
    west = dict(config, x=2945, y=4484, z=13)
    assert catalog.for_tile(candidates, east)[0]['id'] == clear['id']
    assert catalog.for_tile(candidates, west)[0]['id'] == outside['id']
    assert catalog.for_tile(candidates, dict(east, y=4400)) == []
    assert transport.json.call_count == 1


def test_best_image_ties_prefer_recent_then_interior_independent_of_input():
    older = landsat(day='07', cloud=0)
    recent = landsat(day='09', cloud=0)
    config = dict(recipe(source='aws'), x=2971, y=4481, z=13)
    for items in [(older, recent), (recent, older)]:
        transport = Mock()
        transport.json.side_effect = [page(*items), metadata(recent)]
        assert search(transport, config)[0]['id'] == recent['id']
    center = {'id': 'b', 'footprint': mapping(box(-50, -18, -49, -16)), 'priority': [0, 0, -20240819]}
    edge = dict(center, id='a', footprint=mapping(box(-49.5, -18, -49, -16)))
    assert catalog.for_tile([edge, center], config) == [{'id': 'b'}]
    assert catalog.for_tile([center, edge], config) == [{'id': 'b'}]


def test_surface_product_requires_same_revision_and_azure_container():
    product = 'S2A_MSIL2A_20261219T133221_N0513_R081_T22KFG_20261219T164408.SAFE'
    item = {
        'id': 'S2A_22KFG_20261219_0_L2A',
        'collection': 'sentinel-2-l2a',
        'geometry': mapping(box(-51, -18, -49, -16)),
        'properties': {
            'datetime': '2026-12-19T13:37:01Z',
            'platform': 'sentinel-2a',
            'eo:cloud_cover': 10,
            's2:product_type': 'S2MSI2A',
            's2:processing_baseline': '05.13',
            's2:product_uri': product,
        },
    }
    transport = Mock()
    transport.json.return_value = page(item)
    config = dict(recipe(), layer='s2_harmonized', collection='sentinel-2-l2a')
    (scene,) = search(transport, config)
    assert transport.json.call_args.args == (catalog.EARTH,)
    assert transport.json.call_args.kwargs['params']['collections'] == 'sentinel-2-l2a'
    key = product.replace('_N0513_', '_').removesuffix('.SAFE')
    href = (
        catalog.S2_AZURE
        + '22/K/FG/2026/12/19/'
        + product
        + '/GRANULE/L2A/IMG_DATA/R10m/T22KFG_20261219T133221_B04_10m.tif'
    )
    copy = {
        'id': key,
        'collection': 'sentinel-2-l2a',
        'properties': {'s2:product_uri': product},
        'assets': {'B04': {'href': href}},
    }
    transport.json.return_value = copy
    assert catalog.surface_assets(transport, scene, ['red'])['assets']['red'] == href
    transport.json.assert_called_with(catalog.S2_ITEM + key)
    copy['properties']['s2:product_uri'] = product.replace('0513', '0514')
    with pytest.raises(Unavailable):
        catalog.surface_assets(transport, scene, ['red'])
    copy['properties']['s2:product_uri'] = product
    copy['assets']['B04']['href'] = href.replace(catalog.S2_AZURE, catalog.SENTINEL)
    with pytest.raises(Unavailable):
        catalog.surface_assets(transport, scene, ['red'])


def test_microsoft_tokens_are_scoped_to_container():
    transport = Mock()
    transport.json.side_effect = [TOKEN, {'token': TOKEN['token'].replace('test', 'surface')}]
    for prefix, signature in [
        (catalog.AZURE, 'test'),
        (catalog.S2_AZURE, 'surface'),
        (catalog.AZURE, 'test'),
    ]:
        url = resolve(transport, {'assets': {'red': prefix + 'red.tif'}}, 'red')
        assert '?sig=' + signature + '&' in url
    assert [call.args[0] for call in transport.json.call_args_list] == [catalog.TOKEN, catalog.S2_TOKEN]


@pytest.mark.parametrize(
    'response',
    [
        TOKEN | {'msft:expiry': '2000-01-01T00:00:00Z'},
        TOKEN | {'token': 'sig=test&se=2000-01-01T00:00:00Z'},
        TOKEN | {'token': 'sig=test&se=invalid'},
        TOKEN | {'token': 'sig=a&sig=b'},
        TOKEN | {'token': 'sig='},
        TOKEN | {'token': 'sig=a\n'},
        {'token': 'sig=test'},
    ],
)
def test_invalid_sas_not_cached(response):
    transport = Mock()
    transport.json.return_value = response
    with pytest.raises(Unavailable):
        resolve(transport, {'assets': {'red': catalog.AZURE + 'a.tif'}}, 'red')
    assert not catalog._sas


def test_sas_refresh_uses_earliest_expiry_and_independent_locks(monkeypatch):
    now = datetime.now(timezone.utc)
    clock = Mock(wraps=datetime)
    clock.now.return_value = now
    monkeypatch.setattr(catalog, 'datetime', clock)
    transport = Mock()
    transport.json.side_effect = [
        TOKEN | {'msft:expiry': (now + timedelta(minutes=5)).isoformat()},
        TOKEN | {'token': 'sig=renewed'},
    ]
    scene = {'assets': {'red': catalog.S2_AZURE + 'a.tif'}}
    with catalog._sas_locks[catalog.TOKEN]:
        first = resolve(transport, scene, 'red')
        assert resolve(transport, scene, 'red') == first
        clock.now.return_value = now + timedelta(minutes=3)
        assert resolve(transport, scene, 'red').endswith('?sig=renewed')
        assert transport.json.call_count == 2


def test_best_landsat_pushes_existing_filters_to_earth_search():
    transport = Mock()
    transport.json.return_value = page()
    assert search(transport, recipe('LT05')) == []
    assert json.loads(transport.json.call_args.kwargs['params']['query']) == {
        'platform': {'eq': 'landsat-5'}, 'eo:cloud_cover': {'lt': 40}
    }
    assert search(transport, dict(recipe(), composite_mode='MOSAIC')) == []
    assert 'query' not in transport.json.call_args.kwargs['params']


def test_adaptive_combines_sensors_and_keeps_cloudy_candidates():
    config = dict(recipe(), version=catalog.ADAPTIVE)
    transport = Mock()
    cloudy = landsat('LC09', cloud=40.87)
    second = landsat('LC08', cloud=85)
    out = landsat('LE07', day='03', cloud=10)
    out['properties']['landsat:collection_category'] = 'T2'
    transport.json.return_value = page(second, out, cloudy)
    selected = catalog.regional_search(transport, config)
    assert 'query' not in transport.json.call_args.kwargs['params']
    assert [s['id'] for s in selected] == [cloudy['id'], second['id']]
    assert all('qa_pixel' in s['assets'] for s in selected)
    for invalid in [dict(config, source='aws'), dict(config, aws_fallback=True)]:
        with pytest.raises(Unavailable):
            catalog.regional_search(transport, invalid)


def test_adaptive_candidates_are_local_and_deterministic(monkeypatch):
    cfg = dict(recipe(), version=catalog.ADAPTIVE)
    monkeypatch.setattr(catalog, 'tile_geometry', lambda r: box(0, 0, 1, 1))
    def candidate(name, bounds, cloud):
        return dict(id=name, footprint=mapping(box(*bounds)), priority=[cloud])
    items = [candidate('outside', (2, 2, 3, 3), 0), candidate('partial', (0, 0, .5, 1), 5),
             candidate('high', (0, 0, 1, 1), 90), candidate('low', (0, 0, 1, 1), 50)]
    assert catalog.for_tile(items, cfg) == [{'id': 'low'}, {'id': 'high'}, {'id': 'partial'}]


def test_adaptive_checks_metadata_only_as_needed(monkeypatch):
    scenes = [{'assets': {'mtl.json': str(i)}} for i in range(3)]
    verify = Mock(side_effect=[Missing(), None, None])
    monkeypatch.setattr(catalog, '_verify_mtl', verify)
    candidates = catalog.verified(Mock(), scenes, dict(recipe(), version=catalog.ADAPTIVE))
    assert next(candidates) == scenes[1]
    assert verify.call_count == 2
    assert next(candidates) == scenes[2]
    with pytest.raises(Unavailable):
        next(candidates)
