import copy
import importlib
import json
from pathlib import Path

import numpy as np
import pytest
import rasterio
from rasterio.enums import ColorInterp
from rasterio.transform import from_bounds

from app.modules.bdc.profiles import profiles


COLLECTIONS = [c for c in json.loads(
    (Path(__file__).parent / 'fixtures/bdc_cbers_profiles.json').read_text()
)['collections'] if c['id'].startswith('mosaic-cbers')]


@pytest.mark.parametrize('collection', COLLECTIONS, ids=lambda c: c['id'])
@pytest.mark.parametrize('alias', ['visual', 'VISUAL'])
def test_mosaic_visual_alias_and_declared_byte_rgb(collection, alias):
    result = profiles(collection, {'assets': {alias: {'type': 'image/tiff'}}})
    assert len(result) == 1
    assert result[0]['id'] == 'catalog-visual'
    assert result[0]['bands'] == [alias]
    assert result[0]['min'] == [0, 0, 0]
    assert result[0]['max'] == [255, 255, 255]


@pytest.mark.parametrize('change', ['missing_bands', 'uint16', 'range', 'ambiguous', 'png'])
def test_mosaic_does_not_infer_rgb_from_title(change):
    collection = copy.deepcopy(COLLECTIONS[0])
    if change == 'missing_bands':
        collection['properties'].pop('eo:bands')
    elif change == 'uint16':
        collection['properties']['eo:bands'][0]['data_type'] = 'uint16'
    elif change == 'range':
        collection['properties']['eo:bands'][0]['max'] = 3000
    elif change == 'ambiguous':
        collection['item_assets']['VISUAL'] = collection['item_assets']['visual']
    elif change == 'png':
        collection['item_assets']['visual']['type'] = 'image/png'
    assert profiles(collection) == []


@pytest.mark.parametrize('dtype,count', [('uint8', 4), ('uint16', 4), ('uint8', 1)])
def test_mosaic_render_validates_raster_and_preserves_rgb_alpha(tmp_path, monkeypatch, dtype, count):
    service = importlib.import_module('app.modules.bdc.service')
    path = tmp_path / 'visual.tif'
    data = np.empty((count, 256, 256), dtype=dtype)
    for index, value in enumerate([32, 64, 128, 255][:count]):
        data[index] = value
    if count == 4:
        data[3, :32, :32] = 0
    with rasterio.open(path, 'w', driver='GTiff', width=256, height=256, count=count,
                       dtype=dtype, crs='EPSG:3857',
                       transform=from_bounds(-20037508.342789244, -20037508.342789244,
                                             20037508.342789244, 20037508.342789244, 256, 256)) as ds:
        ds.write(data)
        if count == 4:
            ds.colorinterp = (ColorInterp.red, ColorInterp.green, ColorInterp.blue, ColorInterp.alpha)

    class Bridge:
        def __init__(self, remote): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def url(self, url): return str(path)

    monkeypatch.setattr(service, 'RangeBridge', Bridge)
    item = {'assets': {'VISUAL': {'href': 'https://data.inpe.br/visual.tif', 'type': 'image/tiff'}}}
    profile = profiles(COLLECTIONS[0], item)[0]
    if dtype != 'uint8' or count != 4:
        with pytest.raises(ValueError, match='RGB'):
            service.BdcService(tmp_path).render_pixels(None, item, profile, 0, 0, 0)
        return
    rgba = service.BdcService(tmp_path).render_pixels(None, item, profile, 0, 0, 0)
    assert rgba.shape == (256, 256, 4)
    assert rgba[128, 128].tolist() == [32, 64, 128, 255]
    assert rgba[10, 10].tolist() == [0, 0, 0, 0]
