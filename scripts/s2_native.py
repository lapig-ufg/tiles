import json
import os
import subprocess
import sys
import time

import numpy as np

from scripts.s2_parity import OUT, PRODUCTS, grid, pilot_recipe
from scripts.stac_pilot import BUDGETS, ROOT


def sample(url):
    import rasterio
    from pyproj import Transformer
    from rasterio.windows import Window

    from app.modules.stac.render import _GDAL_OPTIONS, _local_path

    affine = grid()['affineTransform']
    rows, cols = np.indices((256, 256)) + 0.5
    with rasterio.Env(**_GDAL_OPTIONS), rasterio.open(_local_path(url), driver='GTiff') as ds:
        x, y = Transformer.from_crs(3857, ds.crs, always_xy=True).transform(
            affine['translateX'] + cols * affine['scaleX'], affine['translateY'] + rows * affine['scaleY']
        )
        col, row = (~ds.transform) * (x, y)
        col, row = np.floor(col).astype(int), np.floor(row).astype(int)
        left, top = col.min(), row.min()
        width, height = np.ptp(col) + 1, np.ptp(row) + 1
        if (
            left < 0
            or top < 0
            or left + width > ds.width
            or top + height > ds.height
            or max(width, height) > 1024
        ):
            raise ValueError('Janela fora do piloto')
        data = ds.read(1, window=Window(left, top, width, height))
        sys.stdout.buffer.write(data[row - top, col - left].astype('<u2').tobytes())


def read(url, recipe):
    raw = subprocess.run(
        [sys.executable, '-m', 'scripts.s2_native', url], capture_output=True, timeout=45, check=True
    )
    return np.ma.masked_equal(np.frombuffer(raw.stdout, dtype='<u2').reshape(256, 256), 0)


def main():
    os.environ.update(
        STAC_BUDGETS=json.dumps(BUDGETS),
        USE_MONGODB_VIS_PARAMS='false',
        SKIP_GEE_INIT='true',
        STAC_SENTINEL_SOURCE='microsoft',
        STAC_AWS_FALLBACK='false',
    )
    from redis import Redis

    from app.modules.stac import service
    from app.modules.stac.admission import Spacing
    from app.modules.stac.errors import Deferred
    from app.modules.stac.storage import Bands, CatalogCache
    from app.modules.stac.transport import Transport

    redis = Redis(unix_socket_path=str(ROOT / 'redis/pilot.sock'))
    service.check_coordinator(redis)
    OUT.mkdir(exist_ok=True)
    recipe = pilot_recipe()
    transport = CatalogCache(Transport(redis, True), redis)
    scenes = service._selection(redis, transport, recipe, True, None, None)['scenes']
    bands = Bands(redis, transport, service.resolve)
    for product in PRODUCTS:
        (scene,) = (s for s in scenes if s['revision'] == product + '.SAFE')
        for band in recipe['bands']:
            target = OUT / (product + '.' + band + '.npy')
            if target.exists():
                continue
            for _ in range(20):
                try:
                    arr = bands.project(scene, band, dict(recipe, version='s2-native-pilot-v1'), read)
                    if np.ma.getmaskarray(arr).any():
                        raise ValueError('Amostra com lacunas')
                    np.save(target, np.maximum(arr.data.astype(int) - 1000, 0))
                    print(product, band, flush=True)
                    break
                except Spacing as exc:
                    time.sleep(exc.seconds)
                except Deferred as exc:
                    if exc.retry_after > 10:
                        raise
                    time.sleep(exc.retry_after)
            else:
                raise RuntimeError('Limite de adiamentos')


if __name__ == '__main__':
    if len(sys.argv) == 2:
        sample(sys.argv[1])
    else:
        main()
