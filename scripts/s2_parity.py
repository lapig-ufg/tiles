import json
import os
import socket
import uuid
from contextlib import contextmanager
from pathlib import Path

from scripts.stac_pilot import ROOT

PRODUCTS = [
    'S2A_MSIL2A_20240809T133151_N0511_R081_T22KFG_20240809T182258',
    'S2A_MSIL2A_20240819T133141_N0511_R081_T22KFG_20240819T182249',
]
SR = 'COPERNICUS/S2_SR_HARMONIZED'
TOA = 'COPERNICUS/S2_HARMONIZED'
OUT = ROOT / 'parity'
XYZ = (2971, 4481, 13)


def inventory():
    import ee

    from app.core.gee_admission import call_gee

    queries = {}
    for name, collection in [('sr', SR), ('toa', TOA)]:
        scenes = (
            ee.ImageCollection(collection)
            .filterDate('2024-08-01', '2024-09-01')
            .filter(ee.Filter.eq('MGRS_TILE', '22KFG'))
            .filter(ee.Filter.eq('SENSING_ORBIT_NUMBER', 81))
        )
        queries[name] = scenes.aggregate_array('PRODUCT_ID')
    return call_gee(ee.Dictionary(queries).getInfo, operation='compute', background=True)


def main():
    os.environ.update(
        GEE_HTTP_TIMEOUT_SECONDS='75',
        GEE_STARTUP_TIMEOUT_SECONDS='40',
        REDIS_URL='unix://' + str(ROOT / 'redis/pilot.sock'),
        USE_MONGODB_VIS_PARAMS='false',
        SKIP_GEE_INIT='true',
    )
    OUT.mkdir(exist_ok=True)

    if not all((OUT / (p + '.ms.npz')).exists() for p in PRODUCTS):
        microsoft()
    if all((OUT / (p + '.gee.npy')).exists() for p in PRODUCTS):
        return
    with gee_session():
        print('GEE inicializado', flush=True)
        catalog = inventory()
        print(catalog, flush=True)
        (OUT / 'catalog.json').write_text(json.dumps(catalog))
        fetch(catalog)


@contextmanager
def gee_session():
    from app.core.config import REDIS_URL, logger
    from app.core.gee_admission import gee_startup
    from app.core.gee_pool import ServiceAccountPool, WorkerGEEManager

    logger.remove()
    manager = WorkerGEEManager(ServiceAccountPool(str(ROOT.parents[1] / '.service-accounts'), REDIS_URL))
    try:
        previous = socket.getdefaulttimeout()
        try:
            # O Earth Engine 0.1.406 consulta o catálogo de descontinuações sem prazo HTTP.
            socket.setdefaulttimeout(8)
            with gee_startup():
                manager.initialize('s2-pilot-' + uuid.uuid4().hex)
        finally:
            socket.setdefaulttimeout(previous)
        yield
    finally:
        manager.shutdown()


def pilot_recipe():
    from app.modules.stac import catalog, service

    params = {
        'layer': 's2_harmonized',
        'year': 2024,
        'month': 8,
        'period': 'MONTH',
        'x': XYZ[0],
        'y': XYZ[1],
        'z': XYZ[2],
        'composite_mode': 'BEST_IMAGE',
        'visparam': 'tvi-red',
    }
    recipe = service.recipe_for(params)
    if (
        recipe['source'] != 'microsoft'
        or recipe['aws_fallback']
        or recipe['bands'] != ['nir08', 'swir16', 'red']
    ):
        raise ValueError('Receita fora do piloto')
    recipe['bbox'] = list(catalog.tile_geometry(recipe).bounds)
    return recipe


def microsoft():
    import numpy as np
    from redis import Redis

    from app.modules.stac import service
    from app.modules.stac.render import _read
    from app.modules.stac.storage import Bands

    class Offline:
        def json(self, *args, **kwargs):
            raise RuntimeError('Projeção ausente do cache local')

    redis = Redis(unix_socket_path=str(ROOT / 'redis/pilot.sock'))
    recipe = pilot_recipe()
    selection = service._selection(redis, Offline(), recipe, True, None, None)
    bands = Bands(redis, Offline(), service.resolve)
    for product in PRODUCTS:
        (scene,) = (s for s in selection['scenes'] if s['revision'] == product + '.SAFE')
        raw = np.ma.stack([bands.project(scene, b, recipe, _read) for b in recipe['bands']])
        valid = ~np.ma.getmaskarray(raw) & (raw.data != 0)
        values = np.maximum(raw.data.astype('int32') - 1000, 0)
        np.savez(OUT / (product + '.ms.npz'), values=values, valid=valid)
        print(product, valid.sum(axis=(1, 2)), values.mean(axis=(1, 2)))


def grid(xyz=XYZ):
    import math

    x, y, z = xyz
    origin = math.pi * 6378137
    step = 2 * origin / (256 * 2**z)
    return {
        'crsCode': 'EPSG:3857',
        'dimensions': {'width': 256, 'height': 256},
        'affineTransform': {
            'scaleX': step,
            'scaleY': -step,
            'translateX': x * 256 * step - origin,
            'translateY': origin - y * 256 * step,
            'shearX': 0,
            'shearY': 0,
        },
    }


def fetch(catalog):
    import ee
    import numpy as np

    from app.core.gee_admission import call_gee

    for product in PRODUCTS:
        if catalog['sr'].count(product) != 1:
            raise ValueError('Produto L2A ausente ou ambíguo')
        (toa,) = (p for p in catalog['toa'] if p.split('_')[2:6] == product.split('_')[2:6])
        target = OUT / (product + '.gee.npy')
        if target.exists():
            continue
        layers = []
        for key, collection, identity in [('sr', SR, product), ('toa', TOA, toa)]:
            image = (
                ee.ImageCollection(collection)
                .filterDate('2024-08-01', '2024-09-01')
                .filter(ee.Filter.eq('MGRS_TILE', '22KFG'))
                .filter(ee.Filter.eq('PRODUCT_ID', identity))
                .first()
            )
            bands = ee.Image(image).select(['B8A', 'B11', 'B4'])
            layers.append(bands.unmask(65535).rename([key + b for b in ('8A', '11', '4')]))
            rgb = bands.visualize(
                bands=['B8A', 'B11', 'B4'], min=[700, 600, 400], max=[5400, 4300, 2800], gamma=1.1
            )
            layers.append(rgb.rename([key + b for b in 'RGB']))
        data = call_gee(
            ee.data.computePixels,
            {'expression': ee.Image.cat(*layers), 'grid': grid(), 'fileFormat': 'NUMPY_NDARRAY'},
            operation='compute',
            background=True,
        )
        np.save(target, data, allow_pickle=False)
        print('GEE', product, toa, data.shape, flush=True)


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, RuntimeError) as error:
        import traceback

        print(
            type(error).__name__,
            [(Path(f.filename).name, f.lineno) for f in traceback.extract_tb(error.__traceback__)],
        )
        raise SystemExit(1)
