from contextlib import nullcontext
from io import BytesIO

import numpy as np
import pytest
import rasterio
from morecantile import tms
from PIL import Image
from rasterio.transform import from_bounds

from app.modules.stac.errors import NoData, Unavailable
from app.modules.stac.render import band_names, render
from app.visualization.visParam import VISPARAMS, get_landsat_collection


def recipe(name, year=2020, mode='MOSAIC'):
    landsat = name.startswith('landsat')
    collection = get_landsat_collection(year) if landsat else 'COPERNICUS/S2_HARMONIZED'
    profile = VISPARAMS[name]
    vis = profile['visparam']
    return {
        'layer': 'landsat' if landsat else 's2_harmonized',
        'collection': collection,
        'bands': band_names(collection, profile),
        'vis': vis.get(collection, vis),
        'composite_mode': mode,
        'x': 100,
        'y': 100,
        'z': 8,
    }


def scene(root, baseline='03.00', **values):
    root.mkdir()
    driver = 'JP2OpenJPEG' if root.name.startswith('jp2') else 'COG'
    assets = {}
    bounds = tms.get('WebMercatorQuad').xy_bounds(100, 100, 8)
    for name, value in values.items():
        path = root / (name + ('.jp2' if driver == 'JP2OpenJPEG' else '.tif'))
        options = {'REVERSIBLE': 'YES', 'QUALITY': 100} if driver == 'JP2OpenJPEG' else {}
        with rasterio.open(
            path,
            'w',
            driver=driver,
            count=1,
            dtype='uint16',
            crs='EPSG:3857',
            transform=from_bounds(*bounds, 256, 256),
            width=256,
            height=256,
            **options,
        ) as dst:
            dst.write(np.broadcast_to(value, (256, 256)).astype('uint16'), 1)
        assets[name] = path
    return {'assets': assets, 'baseline': baseline}


def read_band(item, name):
    return nullcontext(item['assets'][name])


def pixels(params, scenes):
    png = render(params, scenes, read_band)
    with Image.open(BytesIO(png)) as image:
        assert image.format == 'PNG' and image.size == (256, 256)
        return np.array(image)


@pytest.mark.parametrize('year', [1985, 2012, 2014, 2025])
def test_landsat_profiles(year):
    assert recipe('landsat-tvi-true', year)['bands'] == ['red', 'green', 'blue']
    assert recipe('landsat-tvi-agri', year)['bands'] == ['swir16', 'nir08', 'red']
    assert recipe('landsat-tvi-false', year)['bands'] == ['nir08', 'swir16', 'red']
    assert recipe('landsat-tvi-ndvi', year)['bands'] == ['nir08', 'red']


def test_sentinel_profiles():
    assert recipe('tvi-green')['bands'] == ['swir16', 'nir08', 'red']
    assert recipe('tvi-red')['bands'] == ['nir08', 'swir16', 'red']
    assert recipe('tvi-rgb')['bands'] == ['red', 'green', 'blue']
    assert recipe('tvi-ndvi')['bands'] == ['nir', 'red']


def test_mosaic_masks_clouds_and_shadows_and_uses_last_valid_pixel(tmp_path):
    params = recipe('landsat-tvi-true')
    left = np.arange(256) < 128
    first = scene(tmp_path / 'first', red=12000, green=12000, blue=12000, qa_pixel=0)
    last = scene(
        tmp_path / 'last',
        red=20000,
        green=20000,
        blue=20000,
        qa_pixel=np.select([left, np.arange(256) < 200], [8, 16], default=4),
    )
    rgba = pixels(params, [first, last])
    np.testing.assert_array_equal(
        rgba[0, 0],
        [round(255 * (0.1 / 0.22) ** (1 / 1.2))] * 2 + [round(255 * (0.13 / 0.25) ** (1 / 1.2)), 255],
    )
    assert (rgba[:, :200] == rgba[0, 0]).all()
    assert (rgba[:, 200:] == 255).all()


def test_best_does_not_fill_gaps_or_require_qa(tmp_path):
    params = recipe('landsat-tvi-true', mode='BEST_IMAGE')
    first = scene(tmp_path / 'first', red=np.where(np.arange(256) < 128, 0, 12000), green=12000, blue=12000)
    rgba = pixels(params, [first, {}])
    assert (rgba[:, :128] == 0).all()
    assert (rgba[:, 128:, 3] == 255).all()
    with pytest.raises(NoData):
        pixels(dict(params, x=102), [first])


def test_negative_landsat_ndvi_input_is_masked(tmp_path):
    item = scene(tmp_path / 'scene', nir08=7000, red=12000)
    with pytest.raises(NoData):
        pixels(recipe('landsat-tvi-ndvi', mode='BEST_IMAGE'), [item])


def test_jp2_harmonization_and_palette(tmp_path):
    params = recipe('tvi-ndvi')
    old = scene(tmp_path / 'jp2old', nir=2700, red=1300)
    new = scene(tmp_path / 'jp2new', '04.00', nir=3700, red=2300)
    rgba = pixels(params, [old])
    np.testing.assert_array_equal(rgba[0, 0], [217, 239, 139, 255])
    np.testing.assert_array_equal(rgba, pixels(params, [new]))
    zero = scene(tmp_path / 'jp2zero', '05.00', nir=1000, red=1000)
    with pytest.raises(NoData):
        pixels(params, [zero])


@pytest.mark.parametrize('source', ['https://example.org/a.tif', '/vsicurl/http://example.org/a.tif'])
def test_external_read_rejected_before_gdal(monkeypatch, source):
    monkeypatch.setattr(rasterio, 'open', lambda *a, **kw: pytest.fail('Acesso externo'))
    with pytest.raises(Unavailable):
        render(recipe('tvi-ndvi'), [{'baseline': '04.00'}], lambda *_: nullcontext(source))


@pytest.mark.parametrize('folder', ['jp2', 'cog'])
def test_range_bridge_matches_file(tmp_path, folder):
    from contextlib import contextmanager

    from app.modules.stac.storage import RangeBridge, RangeReader

    @contextmanager
    def local_bridge(item, band):
        path = item['assets'][band]
        data = path.read_bytes()
        reader = RangeReader(len(data), lambda start, end: data[start : end + 1])
        with RangeBridge(reader) as bridge:
            bridge.urls['/' + path.name] = band
            yield f'http://127.0.0.1:{bridge.server.server_port}/{path.name}'
            assert not bridge.failures

    item = scene(tmp_path / folder, nir=2700, red=1300)
    params = recipe('tvi-ndvi')
    assert render(params, [item], local_bridge) == render(params, [item], read_band)


def test_partial_mosaic_cannot_hide_throttling(tmp_path):
    first = scene(tmp_path / 'first', nir=2700, red=1300)

    def throttled(item, band):
        if item is first:
            return read_band(item, band)
        raise Unavailable(retry_after=120)

    with pytest.raises(Unavailable) as failure:
        render(recipe('tvi-ndvi'), [first, {'baseline': '05.00'}], throttled)
    assert failure.value.retry_after == 120


def test_sentinel_mixed_resolutions_reprojected_to_same_grid(tmp_path):
    from rasterio.warp import transform_bounds

    params = dict(recipe('tvi-green'), x=2987, y=4458, z=13)
    bounds = tms.get('WebMercatorQuad').xy_bounds(params['x'], params['y'], params['z'])
    utm = transform_bounds('EPSG:3857', 'EPSG:32722', *bounds)
    assets = {}
    for band, size in [('swir16', 256), ('nir08', 256), ('red', 512)]:
        path = tmp_path / (band + '.tif')
        with rasterio.open(
            path,
            'w',
            driver='COG',
            count=1,
            dtype='uint16',
            crs='EPSG:32722',
            transform=from_bounds(*utm, size, size),
            width=size,
            height=size,
        ) as dst:
            data = np.full((size, size), 6000, dtype='uint16')
            data[:, : size // 2] = 1000
            dst.write(data, 1)
        assets[band] = path
    rgba = pixels(params, [{'assets': assets, 'baseline': '05.00'}])
    np.testing.assert_array_equal(rgba[128, 16], [0, 0, 0, 255])
    np.testing.assert_array_equal(rgba[128, 240], [255, round(255 * (4300 / 4700) ** (1 / 1.1)), 255, 255])


def test_sentinel_reads_only_bands_with_gaps_in_higher_priority_image(tmp_path):
    params = recipe('tvi-ndvi')
    first = scene(tmp_path / 'first', nir=2700, red=800)
    last = scene(tmp_path / 'last', nir=np.where(np.arange(256) < 128, 0, 3000), red=1300)
    expected = scene(tmp_path / 'expected', nir=np.where(np.arange(256) < 128, 2700, 3000), red=1300)
    calls = []

    def track(item, band):
        calls.append((item is last, band))
        return read_band(item, band)

    assert render(params, [first, last], track) == render(params, [expected], read_band)
    assert calls == [(True, 'nir'), (True, 'red'), (False, 'nir')]


def test_adaptive_per_pixel_qa_and_consistent_dates(tmp_path):
    from app.modules.stac.catalog import ADAPTIVE

    params = dict(recipe('landsat-tvi-true', mode='BEST_IMAGE'), version=ADAPTIVE)
    qa = np.full(256, 64, dtype='uint16')
    qa[:6] = [1, 2, 4, 8, 16, 32]
    qa[6] = 128
    first = scene(tmp_path / 'first', red=12000, green=12000,
                  blue=np.where(np.arange(256) == 7, 0, 12000), qa_pixel=qa)
    second = scene(tmp_path / 'second', red=20000, green=20000, blue=20000,
                   qa_pixel=np.where(np.arange(256) == 1, 8, 64))
    def candidates():
        yield first
        yield second
    rgba = pixels(params, candidates())
    assert rgba[0, 1, 3] == 0
    assert (rgba[0, [0, 2, 3, 4, 5, 7]] == 255).all()
    assert (rgba[0, 6] == rgba[0, 8]).all() and rgba[0, 6, 0] < 255
    assert (rgba[0, 6:, 3] == 255).all()


def test_adaptive_skips_cloudy_bands_and_stops_at_full_coverage(tmp_path):
    from app.modules.stac.catalog import ADAPTIVE

    params = dict(recipe('landsat-tvi-ndvi', mode='BEST_IMAGE'), version=ADAPTIVE)
    cloudy = scene(tmp_path / 'clouds', qa_pixel=8)
    clear = scene(tmp_path / 'clear', qa_pixel=64, red=10000, nir08=20000)
    def candidates():
        yield cloudy
        yield clear
        pytest.fail('A cobertura completa dispensa a próxima cena')
    assert (pixels(params, candidates())[:, :, 3] == 255).all()
    with pytest.raises(NoData):
        pixels(params, [cloudy])
