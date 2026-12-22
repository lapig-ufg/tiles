import json
import sys

import rasterio
from rasterio.warp import transform
from rasterio.windows import Window

from .render import _GDAL_OPTIONS, _local_path


def pixel(source, lon, lat):
    with rasterio.Env(**_GDAL_OPTIONS), rasterio.open(_local_path(source), driver='GTiff') as ds:
        if not ds.crs or ds.count != 1 or ds.dtypes[0] not in ('uint8', 'uint16'):
            raise ValueError('Banda inválida')
        x, y = transform('EPSG:4326', ds.crs, [lon], [lat])
        row, col = ds.index(x[0], y[0])
        if 0 <= row < ds.height and 0 <= col < ds.width:
            data = ds.read(1, window=Window(col, row, 1, 1), masked=True)
            if not data.mask.any():
                return int(data[0, 0])
    return None


if __name__ == '__main__':
    print(json.dumps(pixel(sys.argv[1], *json.load(sys.stdin))))
