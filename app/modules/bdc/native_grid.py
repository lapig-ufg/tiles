import numpy as np
import rasterio
from rasterio.warp import transform
from rasterio.windows import Window
from rio_tiler.constants import WEB_MERCATOR_TMS


def sample_centers(src, x, y, z=14, nodata=None):
    bounds = WEB_MERCATOR_TMS.xy_bounds(x, y, z)
    yy, xx = np.indices((256, 256))
    east = bounds.left + (xx + 0.5) * (bounds.right - bounds.left) / 256
    north = bounds.top - (yy + 0.5) * (bounds.top - bounds.bottom) / 256
    coordinates = transform('EPSG:3857', src.crs, east.ravel(), north.ravel())
    rows, cols = (np.asarray(axis, dtype=np.int64) for axis in rasterio.transform.rowcol(src.transform, *coordinates))
    inside = (rows >= 0) & (rows < src.height) & (cols >= 0) & (cols < src.width)
    if not inside.any():
        return np.ma.masked_all((256, 256), dtype=src.dtypes[0])
    rows, cols = rows[inside], cols[inside]
    top, left = rows.min(), cols.min()
    width, height = np.ptp(cols) + 1, np.ptp(rows) + 1
    if width * height > 2048 ** 2:
        raise ValueError('Janela nativa acima do limite de leitura')
    raw = src.read(1, window=Window(left, top, width, height), masked=True)
    result = np.ma.masked_all(256 * 256, dtype=raw.dtype)
    result[inside] = raw[rows - top, cols - left]
    if nodata is not None:
        result = np.ma.masked_equal(result, nodata, copy=False)
    return result.reshape(256, 256)
