import json
from pathlib import Path

import pytest

from app.modules.bdc.selection_jobs import SelectionRequest


COLLECTIONS = json.loads((Path(__file__).parent / 'fixtures/bdc_cbers_profiles.json').read_text())['collections']
CMASK_IDS = {'CB4-WFI-L4-SR-1', 'CB4-MUX-L4-SR-1', 'CB4A-WFI-L4-SR-1', 'CB4A-MUX-L4-SR-1'}


def request(collection, criterion):
    return SelectionRequest(collection=collection, criterion=criterion, lon=-49, lat=-16,
                            start='2024-01-01', end='2024-02-01', idempotency_key='test')


@pytest.mark.parametrize('collection', COLLECTIONS, ids=lambda c: c['id'])
def test_all_cbers_accept_catalog_and_only_cmask_accepts_local(collection):
    name = collection['id']
    assert request(name, 'catalog_cloud').criterion == 'catalog_cloud'
    if name in CMASK_IDS:
        assert request(name, 'cloud').criterion == 'cloud'
    else:
        with pytest.raises(ValueError):
            request(name, 'cloud')
    with pytest.raises(ValueError):
        request(name, 'unusable')


@pytest.mark.parametrize('name', ['CB4-../bad', 'CB4-/bad', 'CB4-', 'CB4-foo\n', 'CB4-' + 'a' * 181,
                                  'CBERSX-WFI-1', 'AMZ-WFI-1', 'cb4-WFI-1'])
def test_unsafe_or_non_cbers_ids_rejected(name):
    with pytest.raises(ValueError):
        request(name, 'catalog_cloud')


def test_campaign_catalog_identity_and_legacy_hash():
    from app.modules.bdc.campaign_selection import identity, SelectionInvalid
    campaign = {'_id': 'campanha', 'imagerySource': 'bdc', 'initialYear': 2020, 'finalYear': 2024,
                'bdcConfig': {'collection': 'landsat-2', 'selectionRevision': 1, 'bufferRadiusM': 1000,
                              'selectionStrategy': 'local_cloud'}}
    point = {'_id': '1_campanha', 'campaign': 'campanha', 'lon': -49.25, 'lat': -16.5}
    assert identity(campaign, point, 2020, 'WET')['_id'] == 'f567e26bf213d01c1ddf07d826f10267ee713436bd745ff6e998c65232bdfa4f'
    campaign['bdcConfig'].update(collection='CB2B-HRC-L2-DN-1', selectionStrategy='catalog_cloud')
    result = identity(campaign, point, 2020, 'WET')
    assert result['params']['criterion'] == 'catalog_cloud'
    campaign['bdcConfig']['selectionStrategy'] = 'local_unusable'
    with pytest.raises(SelectionInvalid):
        identity(campaign, point, 2020, 'WET')


def test_catalog_ranking_numeric_bounds_dates_and_stable_ids():
    from app.modules.bdc.local_quality import rank_rows
    rows = [dict(id=name, eligible=True, scene_cloud_pct=cloud,
                 datetime=date) for name, cloud, date in [
        ('z', 5, '2024-01-02T00:00:00Z'), ('a', 5, '2024-01-02T00:00:00Z'),
        ('old', 5, '2024-01-01T00:00:00Z'), ('clear', 0, None),
        ('missing', None, '2024-01-01T00:00:00Z'), ('string', '0', None),
        ('bool', False, None), ('nan', float('nan'), None), ('over', 101, None),
        ('negative', -1, None), ('infinity', float('inf'), None)]]
    assert [r['id'] for r in rank_rows(rows, 'catalog_cloud')] == [
        'clear', 'a', 'z', 'old', 'missing', 'bool', 'infinity', 'nan', 'negative', 'over', 'string']


@pytest.fixture
def raster_assets(tmp_path, monkeypatch):
    import numpy as np
    import rasterio
    from rasterio.transform import from_bounds
    import importlib
    local_quality = importlib.import_module('app.modules.bdc.local_quality')

    class Bridge:
        def __init__(self, remote): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def url(self, url): return url

    monkeypatch.setattr(local_quality, 'RangeBridge', Bridge)

    def create(name, size=100, gap=False, nodata=0, value=12):
        path = tmp_path / (name + '.tif')
        data = np.full((size, size), value, dtype='uint8')
        if gap:
            data[size // 4:3 * size // 4, size // 4:3 * size // 4] = nodata
        with rasterio.open(path, 'w', driver='GTiff', height=size, width=size, count=1,
                           dtype='uint8', crs='EPSG:4326', nodata=nodata,
                           transform=from_bounds(-.02, -.02, .02, .02, size, size)) as dst:
            dst.write(data, 1)
        return {'href': str(path), 'type': 'image/tiff'}
    return create


@pytest.mark.parametrize('partitioned', [False, True])
def test_catalog_selection_checks_geometry_and_real_pixels(raster_assets, partitioned):
    from shapely.geometry import box, mapping
    from app.modules.bdc.local_quality import compare, compare_partitioned
    collection = next(c for c in COLLECTIONS if c['id'] == 'CB2B-HRC-L2-DN-1')
    items = []
    for name, cloud, gap, bounds in [('gap', 0, True, (-1, -1, 1, 1)),
                                      ('partial', 0, False, (0, 0, 1, 1)),
                                      ('selected', 10, False, (-1, -1, 1, 1)),
                                      ('missing', None, False, (-1, -1, 1, 1))]:
        items.append({'id': name, 'geometry': mapping(box(*bounds)),
                      'properties': {'eo:cloud_cover': cloud, 'datetime': '2024-01-01T00:00:00Z'},
                      'assets': {'BAND1': raster_assets(name, gap=gap)}})
    class Remote:
        def json(self, url): return {'features': items}
    compare_fn = compare_partitioned if partitioned else compare
    result = compare_fn(Remote(), collection['id'], 0, 0, 1000, '2024-01-01', '2024-01-31',
                        'catalog_cloud', catalog_collection=collection)
    assert result['best_local_id'] == 'selected'
    assert result['eligible'] == 2
    rows = {r['id']: r for r in result['rows']}
    assert rows['selected']['cloud_pct'] is None
    assert rows['selected']['scene_cloud_pct'] == 10
    assert rows['selected']['quality_source'] == 'catalog'
    assert rows['missing']['quality_source'] == 'date'
    assert rows['gap']['valid_pct'] < 100
    assert not rows['partial']['eligible']
    assert rows['selected']['profiles'] == ['catalog-rgb']


def test_large_raster_coverage_scans_native_blocks(raster_assets):
    from shapely.geometry import box, mapping
    from app.modules.bdc.local_quality import read_coverage
    collection = next(c for c in COLLECTIONS if c['id'] == 'CB2B-HRC-L2-DN-1')
    geom = box(-.019, -.019, .019, .019)
    item = {'geometry': mapping(box(-1, -1, 1, 1)), 'assets': {'BAND1': raster_assets('large', size=1600)}}
    result = read_coverage(None, item, geom, collection)
    assert result['eligible']
    assert result['coverage_sampled'] is False
    assert result['coverage_method'] == 'native_blocks'
    assert result['buffer_pixels'] > 2_000_000
    assert result['cloud_pct'] is None


def test_unproven_cmask_fails_closed(raster_assets):
    from shapely.geometry import box, mapping
    from app.modules.bdc.local_quality import read_quality
    item = {'geometry': mapping(box(-1, -1, 1, 1)), 'assets': {'CMASK': raster_assets('mask', nodata=255, value=127)}}
    result = read_quality(None, item, box(-.01, -.01, .01, .01), 'CB4-MUX-L4-SR-1')
    assert result['eligible'] is False
    assert result['cloud_pct'] is None
    assert 'CMASK' in result['reason']


def test_sr_cmask_only_measures_proven_cloud_class():
    import numpy as np
    from app.modules.bdc.local_quality import quality_metrics
    data = np.array([[0, 4, 255, 1, 2, 3, 127]], dtype='uint8')
    result = quality_metrics(data, np.ones(data.shape, bool), 'CB4-MUX-L4-SR-1')
    assert result['cloud_pct'] == 50
    assert result['valid_pixels'] == 2
    assert result['eligible'] is False
    assert result['shadow_pct'] is None
    assert result['snow_pct'] is None
    assert result['unusable_pct'] is None
    assert result['quality_source'] == 'local_cmask'


@pytest.mark.parametrize('value,nodata,eligible,cloud', [(127, 0, True, 0), (255, 0, True, 100),
                                                       (0, 0, False, None), (4, 0, False, None),
                                                       (127, 255, False, None)])
def test_cmask_raster_validates_codec_and_nodata(raster_assets, value, nodata, eligible, cloud):
    from shapely.geometry import box, mapping
    from app.modules.bdc.local_quality import read_quality
    item = {'geometry': mapping(box(-1, -1, 1, 1)),
            'assets': {'CMASK': raster_assets('cmask', value=value, nodata=nodata)}}
    result = read_quality(None, item, box(-.01, -.01, .01, .01), 'CB4-MUX-L4-SR-1')
    assert result['eligible'] is eligible
    assert result['cloud_pct'] == cloud


def test_native_blocks_detect_single_pixel_hole(raster_assets):
    import rasterio
    import numpy as np
    from rasterio.windows import Window
    from shapely.geometry import box, mapping
    from app.modules.bdc.local_quality import read_coverage
    collection = next(c for c in COLLECTIONS if c['id'] == 'CB2B-HRC-L2-DN-1')
    asset = raster_assets('hole', size=1600)
    with rasterio.open(asset['href'], 'r+') as src:
        src.write(np.zeros((1, 1), dtype='uint8'), 1, window=Window(801, 801, 1, 1))
    item = {'geometry': mapping(box(-1, -1, 1, 1)), 'assets': {'BAND1': asset}}
    checkpoints = []
    result = read_coverage(None, item, box(-.019, -.019, .019, .019), collection,
                           check=lambda: checkpoints.append(True))
    assert not result['eligible']
    assert result['valid_pixels'] < result['buffer_pixels']
    assert result['coverage_sampled'] is False
    assert len(checkpoints) >= 2


@pytest.mark.parametrize('value,cloud', [(127, 0), (255, 100), (0, None), (4, None)])
def test_sr_cmask_reads_native_legacy_codec_without_nodata_tag(raster_assets, value, cloud):
    from shapely.geometry import box, mapping
    from app.modules.bdc.local_quality import read_quality
    item = {'geometry': mapping(box(-1, -1, 1, 1)),
            'assets': {'CMASK': {**raster_assets('sr', value=value, nodata=None),
                                 'raster:bands': [{'nodata': 255, 'statistics': {'minimum': 0, 'maximum': 4}}]}}}
    result = read_quality(None, item, box(-.01, -.01, .01, .01), 'CB4A-MUX-L4-SR-1')
    assert result['cloud_pct'] == cloud
    assert result['eligible'] is (cloud is not None)


def test_sr_cloud_is_not_silently_discarded_as_nodata(raster_assets):
    from shapely.geometry import box, mapping
    from app.modules.bdc.local_quality import read_quality
    item = {'geometry': mapping(box(-1, -1, 1, 1)),
            'assets': {'CMASK': raster_assets('conflict', value=255, nodata=255)}}
    result = read_quality(None, item, box(-.01, -.01, .01, .01), 'CB4A-MUX-L4-SR-1')
    assert not result['eligible']
    assert result['cloud_pct'] is None


def test_catalog_ranking_uses_cube_start_datetime_before_enrichment():
    from app.modules.bdc.local_quality import rank_rows
    rows = [dict(id=name, eligible=True, scene_cloud_pct=None,
                 item={'properties': {'datetime': None, 'start_datetime': date}})
            for name, date in [('a-old', '2024-01-01T00:00:00Z'), ('z-new', '2024-02-01T00:00:00Z')]]
    assert [row['id'] for row in rank_rows(rows, 'catalog_cloud')] == ['z-new', 'a-old']


def test_sr_cmask_ignores_interpolated_overviews(raster_assets):
    import numpy as np
    import rasterio
    from shapely.geometry import box, mapping
    from app.modules.bdc.local_quality import read_quality
    asset = raster_assets('overviews', nodata=None, value=127)
    with rasterio.open(asset['href'], 'r+') as src:
        data = np.full((100, 100), 127, dtype='uint8')
        data[:, 1::2] = 255
        src.write(data, 1)
        src.build_overviews([2, 4], rasterio.enums.Resampling.average)
    item = {'geometry': mapping(box(-1, -1, 1, 1)), 'assets': {'CMASK': asset}}
    result = read_quality(None, item, box(-.01, -.01, .01, .01), 'CB4A-MUX-L4-SR-1')
    assert result['eligible']
    assert result['cloud_pct'] == 50


def test_local_cbers_requires_renderable_valid_bands(raster_assets):
    from shapely.geometry import box, mapping
    from app.modules.bdc.local_quality import compare
    collection = {'id': 'CB4A-MUX-L4-SR-1', 'properties': {'renders': {
        'rgb': {'assets': ['BAND1', 'BAND1', 'BAND1'], 'rescale': [[0, 255]] * 3}}}}
    mask = raster_assets('clear-mask', nodata=None, value=127)
    items = [{'id': 'missing-bands', 'geometry': mapping(box(-1, -1, 1, 1)), 'assets': {'CMASK': mask}},
             {'id': 'gap-bands', 'geometry': mapping(box(-1, -1, 1, 1)),
              'assets': {'CMASK': mask, 'BAND1': raster_assets('gap-band', gap=True)}},
             {'id': 'valid', 'geometry': mapping(box(-1, -1, 1, 1)),
              'assets': {'CMASK': mask, 'BAND1': raster_assets('valid-band')}}]
    class Remote:
        def json(self, url): return {'features': items}
    result = compare(Remote(), collection['id'], 0, 0, 1000, '2024-01-01', '2024-01-31',
                     'cloud', catalog_collection=collection)
    assert result['best_local_id'] == 'valid'
    assert result['eligible'] == 1
    assert result['rows'][0]['quality_source'] == 'local_cmask'
    assert result['rows'][0]['cloud_pct'] == 0


@pytest.mark.parametrize('name,expected', [
    ('CB9Z-BAND_1', True), ('CBERS9-BAND-1', True), ('CB4-_BAND', True),
    ('CB4-' + 'a' * 176, True), ('CB4-' + 'a' * 177, False),
    ('CB4-BAND.1', False), ('CB44-BAND', False), ('CBERS44-BAND', False),
    ('CB4-BAND\n', False), ('CB٤-BAND', False), (None, False),
])
def test_cbers_identifier_matches_shared_syntax(name, expected):
    from app.modules.bdc.collection_policy import is_cbers
    assert is_cbers(name) is expected


@pytest.mark.parametrize('name', ['mosaic-cbers4a-paraiba-3m-1', 'mosaic-cbers4-brazil-3m-1'])
def test_cbers_mosaics_only_accept_catalog_selection(name):
    assert request(name, 'catalog_cloud').collection == name
    for criterion in ('cloud', 'unusable'):
        with pytest.raises(ValueError):
            request(name, criterion)


@pytest.mark.parametrize('name', ['mosaic-cbers4a-../bad', 'mosaic-cbers4a-band.1',
                                  'mosaic-cbers4a-band\n', 'mosaic-cbers4A-band',
                                  'mosaic-cbers44-band', 'mosaic-cbers٤-band',
                                  'mosaic-cbers4-', 'mosaic-cbers4-' + 'a' * 168])
def test_cbers_mosaic_identifier_rejects_unsafe_values(name):
    from app.modules.bdc.collection_policy import is_cbers
    assert not is_cbers(name)


@pytest.mark.parametrize('collection_id', ['mosaic-cbers4a-paraiba-3m-1', 'mosaic-cbers4-brazil-3m-1'])
@pytest.mark.parametrize('alpha,eligible', [(0, False), (255, True)])
def test_mosaic_rgba_coverage_respects_alpha_without_nodata(
    tmp_path, raster_assets, collection_id, alpha, eligible
):
    import numpy as np
    import rasterio
    from rasterio.enums import ColorInterp, MaskFlags
    from rasterio.transform import from_bounds
    from shapely.geometry import box, mapping
    from app.modules.bdc.local_quality import read_coverage

    path = tmp_path / 'rgba.tif'
    data = np.full((4, 100, 100), 128, dtype='uint8')
    data[3] = 255
    data[3, 50, 50] = alpha
    with rasterio.open(path, 'w', driver='GTiff', height=100, width=100, count=4,
                       dtype='uint8', crs='EPSG:4326', nodata=None,
                       transform=from_bounds(-.02, -.02, .02, .02, 100, 100)) as dst:
        dst.colorinterp = (ColorInterp.red, ColorInterp.green, ColorInterp.blue, ColorInterp.alpha)
        dst.write(data)
    with rasterio.open(path) as src:
        assert src.nodata is None
        assert MaskFlags.alpha in src.mask_flag_enums[0]
        assert not np.ma.getmaskarray(src.read(4, masked=True)).any()

    collection = next(c for c in COLLECTIONS if c['id'] == collection_id)
    item = {'geometry': mapping(box(-1, -1, 1, 1)),
            'assets': {'visual': {'href': str(path), 'type': 'image/tiff'}}}
    result = read_coverage(None, item, box(-.01, -.01, .01, .01), collection)
    assert result['profiles'] == ['catalog-visual']
    assert result['eligible'] is eligible
    assert result['buffer_pixels'] == 2500
    assert result['valid_pixels'] == (2500 if eligible else 2499)
    assert result['valid_pct'] == (100 if eligible else pytest.approx(99.96))


def test_catalog_ranking_falls_back_after_invalid_datetime_strings():
    from app.modules.bdc.local_quality import rank_rows
    rows = [
        dict(id='january', eligible=True, scene_cloud_pct=10, datetime='2024-01-01T00:00:00Z'),
        dict(id='february', eligible=True, scene_cloud_pct=10, datetime='invalid-row',
             start_datetime='invalid-start', item={'properties': {
                 'datetime': 'invalid-item', 'start_datetime': '2024-02-01T00:00:00Z'}}),
        dict(id='invalid', eligible=True, scene_cloud_pct=10, datetime='invalid',
             start_datetime='2024-02-30T00:00:00Z'),
    ]
    assert [row['id'] for row in rank_rows(rows, 'catalog_cloud')] == ['february', 'january', 'invalid']


@pytest.mark.parametrize('field', ['item_datetime', 'row_start_datetime', 'item_start_datetime'])
def test_catalog_ranking_uses_first_valid_date_in_fallback_order(field):
    from app.modules.bdc.local_quality import rank_rows
    props = {'datetime': 'invalid', 'start_datetime': '2024-02-01T00:00:00Z'}
    row = dict(id='fallback', eligible=True, scene_cloud_pct=10, datetime='invalid',
               start_datetime='invalid', item={'properties': props})
    if field == 'item_datetime':
        props['datetime'] = '2024-04-01T00:00:00Z'
        row['start_datetime'] = '2024-06-01T00:00:00Z'
    elif field == 'row_start_datetime':
        row['start_datetime'] = '2024-04-01T00:00:00Z'
        props['start_datetime'] = '2024-06-01T00:00:00Z'
    else:
        props['start_datetime'] = '2024-04-01T00:00:00Z'
    newer = dict(id='may', eligible=True, scene_cloud_pct=10, datetime='2024-05-01T00:00:00Z')
    older = dict(id='march', eligible=True, scene_cloud_pct=10, datetime='2024-03-01T00:00:00Z')
    assert [r['id'] for r in rank_rows([row, older, newer], 'catalog_cloud')] == ['may', 'fallback', 'march']
