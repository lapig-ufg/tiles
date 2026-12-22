import re
import subprocess
import sys
from io import BytesIO
from pathlib import Path

import numpy as np
import rasterio
from PIL import Image
from rio_tiler.errors import TileOutsideBounds
from rio_tiler.io import Reader

from app.modules.bdc.visualization import PALETTE, visualize
from app.modules.stac.catalog import ADAPTIVE
from app.modules.stac.errors import NoData, Unavailable

_GDAL_OPTIONS = {
    'GDAL_DISABLE_READDIR_ON_OPEN': 'EMPTY_DIR',
    'GDAL_PAM_ENABLED': 'NO',
    'GDAL_HTTP_MULTIRANGE': 'SERIAL',
    'GDAL_HTTP_MAX_RETRY': 0,
    'GDAL_HTTP_PROXY': '',
    'GDAL_HTTP_TIMEOUT': 65,
    'GDAL_HTTP_CONNECTTIMEOUT': 5,
    'CPL_VSIL_CURL_ALLOWED_EXTENSIONS': '.tif,.jp2',
    'GDAL_NUM_THREADS': '1',
}
_SENTINEL = {'B2': 'blue', 'B3': 'green', 'B4': 'red', 'B8': 'nir', 'B8A': 'nir08', 'B11': 'swir16'}


def band_names(collection: str, profile: dict) -> list[str]:
    vis = profile['visparam']
    vis = vis.get(collection, vis)
    bands = (vis.get('index') or vis)['bands']
    if collection.startswith('LANDSAT/'):
        first = {'LT05': 1, 'LE07': 1, 'LC08': 2, 'LC09': 2}[collection.split('/')[1]]
        names = {
            f'SR_B{i}': name for i, name in enumerate(('blue', 'green', 'red', 'nir08', 'swir16'), first)
        }
        return [names[band] for band in bands]
    select = profile['select']
    aliases = dict(zip(select[1], select[0], strict=True)) if isinstance(select[0], list) else {}
    return [_SENTINEL[aliases.get(band, band)] for band in bands]


def _local_path(source):
    path = str(source)
    if re.fullmatch(r'http://127\.0\.0\.1:[0-9]{1,5}/[\w-]+\.(?:tif|jp2)', path):
        return '/vsicurl/' + path
    if '://' in path or path.startswith('/vsi') or not Path(path).is_file():
        raise Unavailable()
    return str(Path(path).resolve())


def _read(source, recipe):
    if not _local_path(source).startswith('/vsicurl/'):
        return _read_dataset(source, recipe)
    # O GDAL pode reter o GIL enquanto aguarda o servidor HTTP local de blocos.
    args = [sys.executable, '-m', 'app.modules.stac.raster_worker', source]
    try:
        result = subprocess.run(
            args + [str(recipe[k]) for k in ('x', 'y', 'z')],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=45,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise Unavailable() from None
    if result.returncode == 2:
        raise TileOutsideBounds()
    if result.returncode or len(result.stdout) != 139264:
        raise Unavailable()
    values = np.frombuffer(result.stdout, dtype='<u2', count=65536).reshape(256, 256)
    mask = np.unpackbits(np.frombuffer(result.stdout, dtype='uint8', offset=131072)).reshape(256, 256)
    return np.ma.array(values, mask=mask)


def _read_dataset(source, recipe):
    path = _local_path(source)
    with rasterio.open(path, driver='JP2OpenJPEG' if path.endswith('.jp2') else 'GTiff') as dataset:
        if dataset.count != 1 or dataset.crs is None or dataset.dtypes != ('uint16',):
            raise Unavailable()
        with Reader(path, dataset=dataset) as reader:
            return reader.tile(
                recipe['x'],
                recipe['y'],
                recipe['z'],
                tilesize=256,
                resampling_method='nearest',
                reproject_method='nearest',
            ).array[0]


def _numbers(value):
    if isinstance(value, str):
        value = value.split(',')
    return np.atleast_1d(np.asarray(value, dtype=float))


def _png(data, valid, vis):
    index = vis.get('index')
    if index and (
        index['type'] != 'normalized_difference'
        or [color.lstrip('#').lower() for color in vis['palette']] != PALETTE
    ):
        raise Unavailable()
    gamma = 1 if index else _numbers(vis.get('gamma', 1)).item()
    rgba = visualize(data, valid, _numbers(vis['min']), _numbers(vis['max']), gamma, bool(index))
    if not index and 'rgb_gain' in vis:
        rgb = rgba[valid, :3] * np.asarray(vis['rgb_gain']) + np.asarray(vis['rgb_bias'])
        rgba[valid, :3] = np.rint(rgb).clip(0, 255).astype('uint8')
    if not rgba[:, :, 3].any():
        raise NoData()
    stream = BytesIO()
    Image.fromarray(rgba).save(stream, format='PNG')
    return stream.getvalue()


def _project(read_band, scene, band, recipe):
    if hasattr(read_band, 'project'):
        return read_band.project(scene, band, recipe, _read)
    with read_band(scene, band) as source:
        return _read(source, recipe)


def _adaptive(recipe, scenes, read_band, spectral_only):
    data = np.zeros((len(recipe['bands']), 256, 256), dtype='float64')
    filled = np.zeros((256, 256), dtype=bool)
    for scene in scenes:
        try:
            qa = _project(read_band, scene, 'qa_pixel', recipe)
            # Collection 2: preenchimento, nuvem dilatada, cirrus, nuvem, sombra e neve.
            usable = ~filled & ~np.ma.getmaskarray(qa) & ((qa.data & 0b111111) == 0)
            tiles = []
            for band in recipe['bands']:
                if not usable.any():
                    break
                tile = _project(read_band, scene, band, recipe)
                usable &= ~np.ma.getmaskarray(tile) & (tile.data != 0)
                tiles.append(tile)
        except TileOutsideBounds:
            continue
        if not usable.any():
            continue
        # Todas as bandas de um pixel devem pertencer à mesma aquisição.
        for i, tile in enumerate(tiles):
            data[i, usable] = tile.data[usable].astype('float64') * 0.0000275 - 0.2
        filled |= usable
        if filled.all():
            break
    if spectral_only:
        return bool(filled.any())
    return _png(data, filled, recipe['vis'])


def _compose(recipe, scenes, read_band, *, spectral_only=False):
    if recipe.get('version') == ADAPTIVE:
        return _adaptive(recipe, scenes, read_band, spectral_only)
    landsat = recipe['layer'] == 'landsat'
    best = landsat and recipe['composite_mode'] == 'BEST_IMAGE'
    bands = recipe['bands']
    data = np.zeros((len(bands), 256, 256), dtype='float64')
    valid = np.zeros_like(data, dtype=bool)
    # O último pixel válido tem prioridade. Percorrer o mosaico Sentinel de trás para frente
    # evita consultar cenas e bandas que já não podem contribuir para a quadrícula.
    ordered = scenes[:1] if best else scenes
    for scene in ordered if landsat else reversed(ordered):
        if not landsat and valid.all():
            break
        clear = True
        if landsat and not best:
            try:
                qa = _project(read_band, scene, 'qa_pixel', recipe)
            except TileOutsideBounds:
                continue
            clear = ~np.ma.getmaskarray(qa) & ((qa.data & ((1 << 3) | (1 << 4))) == 0)
            if not clear.any():
                continue
        offset = 0
        if not landsat:
            # Os valores brutos de L1C e L2A incluem o deslocamento radiométrico desde a linha 04.00.
            baseline = float(scene['baseline'])
            if not np.isfinite(baseline):
                raise Unavailable()
            offset = 1000 if baseline >= 4 else 0
        for i, band in enumerate(bands):
            if not landsat and valid[i].all():
                continue
            try:
                tile = _project(read_band, scene, band, recipe)
            except TileOutsideBounds:
                continue
            mask = clear & ~np.ma.getmaskarray(tile) & (tile.data != 0)
            if not landsat:
                mask &= ~valid[i]
            values = tile.data[mask].astype('float64')
            data[i, mask] = values * 0.0000275 - 0.2 if landsat else np.maximum(values - offset, 0)
            valid[i] |= mask
    if spectral_only:
        return bool(valid.all(axis=0).any())
    return _png(data, valid.all(axis=0), recipe['vis'])


def render(recipe, scenes, read_band, *, spectral_only=False) -> bytes | bool:
    try:
        with rasterio.Env(**_GDAL_OPTIONS):
            return _compose(recipe, scenes, read_band, spectral_only=spectral_only)
    except (rasterio.errors.RasterioError, OSError, ValueError, KeyError, TypeError):
        raise Unavailable() from None
