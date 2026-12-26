"""Lê quadrículas pedidas por `raster_pool`, uma por linha JSON na entrada padrão."""
import json
import os
import select
import sys

import numpy as np
import rasterio
from rio_tiler.errors import TileOutsideBounds

from .raster_pool import FAILED, OK, OUTSIDE
from .render import _GDAL_OPTIONS, _read_dataset


def _answer(request):
    try:
        source, x, y, z = json.loads(request)
        # Um ambiente por leitura descarta as opções e o cache HTTP da anterior.
        with rasterio.Env(CPL_VSIL_CURL_NON_CACHED='/vsicurl/http://127.0.0.1', **_GDAL_OPTIONS):
            tile = _read_dataset(source, {'x': x, 'y': y, 'z': z})
        return (bytes([OK]) + tile.data.astype('<u2').tobytes()
                + np.packbits(np.ma.getmaskarray(tile)).tobytes())
    except TileOutsideBounds:
        return bytes([OUTSIDE])
    except Exception:
        return bytes([FAILED])


def main():
    idle_ms = float(sys.argv[1]) * 1000
    # Bibliotecas nativas que escrevam na saída padrão não podem corromper o protocolo.
    output = os.fdopen(os.dup(1), 'wb', buffering=0)
    os.dup2(2, 1)
    poller = select.poll()
    poller.register(0, select.POLLIN | select.POLLHUP)
    while poller.poll(idle_ms):
        request = sys.stdin.buffer.readline()
        if not request:
            break
        answer = memoryview(_answer(request))
        while answer:
            answer = answer[output.write(answer):]


if __name__ == '__main__':
    main()
