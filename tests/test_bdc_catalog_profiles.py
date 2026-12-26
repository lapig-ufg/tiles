import re

import numpy as np
import pytest
import rasterio
from rasterio.shutil import copy
from rasterio.transform import from_bounds

from app.modules.bdc import service
from app.modules.bdc.profiles import profiles

EDGE = 20037508.342789244
COG = 'image/tiff; application=geotiff; profile=cloud-optimized'


def scene(*names, kind=COG):
    return {'id': 'scene', 'assets': {name: {'href': f'https://data.inpe.br/{name}.tif', 'type': kind}
                                      for name in names}}


def catalog(source, **renders):
    return {'id': source, 'properties': {'renders': renders}}


@pytest.mark.parametrize('source, bands, limit', [
    ('S2-16D-2', ['B04', 'B03', 'B02'], 2000),
    ('LANDSAT-16D-1', ['red', 'green', 'blue'], 3000),
])
def test_sixteen_day_mosaics_offer_the_catalog_composition_after_their_own(source, bands, limit):
    collection = catalog(source, rgb={'title': 'True Color', 'assets': bands, 'rescale': [[0, limit]] * 3})

    offered = profiles(collection, scene(*bands, 'B8A', 'B11', 'B08', 'nir08', 'swir16'))

    assert offered[-1]['id'] == 'catalog-rgb'
    assert offered[-1]['bands'] == bands
    assert (offered[-1]['max'], offered[-1]['scale'], offered[-1]['offset']) == ([limit] * 3, 1, 0)
    assert len(offered) > 1 and not offered[0]['id'].startswith('catalog-')


@pytest.mark.parametrize('source, asset, expected', [
    ('mosaic-s2-cerrado-4m-1', 'visual', 'catalog-visual'),
    ('s2_msi_mq_rrs-1', 'TCI', 'catalog-rgb'),
])
def test_ready_made_color_file_is_offered_with_the_name_the_catalog_implies(source, asset, expected):
    offered = profiles(catalog(source, ready={'assets': [asset]}), scene(asset))

    assert [(p['id'], p['bands'], p['native_rgb'], p['max']) for p in offered] == [
        (expected, [asset], True, [255] * 3)]


def test_single_band_with_limits_feeds_the_three_channels():
    offered = profiles(catalog('s2_msi_mq_wqp-1', Chla={'assets': ['Chla'], 'rescale': [[0, 75]]}), scene('Chla'))

    assert [(p['id'], p['bands'], p['max']) for p in offered] == [('catalog-Chla', ['Chla'] * 3, [75] * 3)]


@pytest.mark.parametrize('kind', ['image/tiff', 'image/png', ''])
def test_file_that_cannot_be_read_in_parts_is_not_offered(kind):
    collection = catalog('s3-olci-rrs-water-1', rgb={'assets': ['rgb']})

    assert profiles(collection, scene('rgb', kind=kind)) == []


def test_scene_without_the_declared_file_is_not_offered():
    assert profiles(catalog('mosaic-s2-cerrado-4m-1', ready={'assets': ['visual']}), scene('thumbnail')) == []


@pytest.fixture
def ready_made(tmp_path, monkeypatch):
    def create(dtype='uint8', tiled=True, colors=''):
        layout = {'tiled': True, 'blockxsize': 128, 'blockysize': 128} if tiled else {}
        width = 256 if tiled else 8192
        with rasterio.open(tmp_path / 'visual.tif', 'w', driver='GTiff', width=width, height=256, count=3, dtype=dtype,
                           crs='EPSG:3857', photometric='RGB',
                           transform=from_bounds(-EDGE, -EDGE, EDGE, EDGE, width, 256), **layout) as target:
            target.write(np.stack([np.full((256, width), value, dtype) for value in (30, 60, 90)]))
        path = tmp_path / 'visual.tif'
        if colors != 'rgb':
            path = tmp_path / 'visual.vrt'
            copy(tmp_path / 'visual.tif', path, driver='VRT')
            path.write_text(re.sub('<ColorInterp>.*?</ColorInterp>', colors, path.read_text()))

        class Bridge:
            def __init__(self, remote): pass
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def url(self, url): return str(path)

        monkeypatch.setattr(service, 'RangeBridge', Bridge)
        item = scene('visual')
        return item, profiles(catalog('mosaic-s2-brazil-3m-1', ready={'assets': ['visual']}), item)[0]

    return create


def test_three_unnamed_bands_are_read_as_red_green_and_blue(ready_made):
    image = service.render_pixels(None, *ready_made(), 0, 0, 0)

    assert image[128, 128].tolist() == [30, 60, 90, 255]


@pytest.mark.parametrize('file, reason', [
    (dict(dtype='float32'), 'RGB de 8 bits'),
    (dict(colors='<ColorInterp>Gray</ColorInterp>'), 'RGB de 8 bits'),
    (dict(colors='rgb', tiled=False), 'dividido em blocos'),
])
def test_unsuitable_color_file_is_refused_with_the_reason(ready_made, file, reason):
    with pytest.raises(ValueError, match=reason):
        service.render_pixels(None, *ready_made(**file), 0, 0, 0)
