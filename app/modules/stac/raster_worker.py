import sys

import numpy as np
import rasterio
from rio_tiler.errors import TileOutsideBounds

from .render import _GDAL_OPTIONS, _read_dataset


def main():
    url, x, y, z = sys.argv[1:]
    with rasterio.Env(**_GDAL_OPTIONS):
        try:
            tile = _read_dataset(url, {'x': int(x), 'y': int(y), 'z': int(z)})
        except TileOutsideBounds:
            return 2
    sys.stdout.buffer.write(tile.data.astype('<u2').tobytes())
    sys.stdout.buffer.write(np.packbits(np.ma.getmaskarray(tile)).tobytes())
    return 0


if __name__ == '__main__':
    sys.exit(main())
