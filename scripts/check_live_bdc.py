"""Compara cenas públicas coincidentes e repete a renderização sem rede."""
import argparse
import io
import json
import math
import tempfile
import zlib
from collections import defaultdict
from pathlib import Path
from urllib.parse import urlencode

import numpy as np
import rasterio
from PIL import Image, JpegImagePlugin
from app.modules.bdc.native_grid import sample_centers

from app.modules.bdc.visualization import VIS, visualize
from app.modules.bdc.profiles import profiles
from app.modules.bdc.service import render_pixels
from app.modules.bdc.transport import Transport
from scripts.compare_bdc_archive import Archive, check_indices, compare, rgba

SCENES = [
    ('landsat-2', 'LT05_L2SP_222071_20100829_20200823_02_T1',
     'landsat', 'LANDSAT/LT05/C02/T1_L2/LT05_222071_20100829', 'landsat-tvi-true', 5943, 8963),
    ('S2_L2A-1', 'S2A_MSIL2A_20240331T135701_N0510_R067_T21MYS_20240331T213353',
     's2_harmonized', 'COPERNICUS/S2_HARMONIZED/20240331T135701_20240331T140117_T21MYS', 'tvi-rgb', 5693, 8333),
]


L1C_ITEM = 'S2A_MSIL1C_20240331T135701_N0510_R067_T21MYS_20240331T185805'
L1C_CRC = {'B02': 453478140, 'B03': 1854379020, 'B04': 2893104808}


def l1c_rgb(directory, x, y):
    names, low, high, gamma = VIS['tvi-rgb']
    bands = []
    for name in names:
        path = directory / f'T21MYS_20240331T135701_{name}.jp2'
        crc = 0
        with path.open('rb') as stream:
            while chunk := stream.read(1024 * 1024):
                crc = zlib.crc32(chunk, crc)
        if crc != L1C_CRC[name]:
            raise ValueError(f'Banda incompatível com {L1C_ITEM}')
        with rasterio.open(path, driver='JP2OpenJPEG') as src:
            bands.append(sample_centers(src, x, y).filled(0))
    data = np.asarray(bands, dtype=float)
    # O produto N0510 define RADIO_ADD_OFFSET de -1000 nas três bandas e zero como ausência.
    return visualize(data - 1000, (data != 0).all(axis=0), low, high, gamma)


def metrics(reference, pixels):
    difference = compare(reference, pixels)
    channels = 3 * difference['valid']
    if not channels:
        raise ValueError('Nenhum pixel válido em comum')
    return dict(valid=difference['valid'], mask=difference['mask'],
                mae=difference['abs'] / channels, rmse=math.sqrt(difference['squared'] / channels),
                same_rgb=bool(difference['exact']))


def compare_encoding(data, pixels):
    reference = rgba(data)
    result = metrics(reference, pixels)
    with Image.open(io.BytesIO(data)) as image:
        result['format'] = image.format
        if image.format == 'JPEG' and image.mode == 'RGB' and np.all(pixels[..., 3] == 255):
            buffer = io.BytesIO()
            Image.fromarray(pixels[..., :3]).save(
                buffer, format='JPEG', qtables=image.quantization,
                subsampling=JpegImagePlugin.get_sampling(image))
            result['jpeg'] = metrics(reference, rgba(buffer.getvalue()))
    return result


def evaluate(root, scene, l1c=None):
    collection, item_id, layer, image_id, vis, x, y = scene
    remote = Transport(root / 'cache/http')
    try:
        item = remote.json(f'https://data.inpe.br/bdc/stac/v1/collections/{collection}/items/{item_id}')
        if (item['collection'], item['id']) != (collection, item_id):
            raise ValueError('Identidade da cena divergente')
        params = urlencode({'imageId': image_id, 'visparam': vis})
        url = f'https://tiles.lapig.iesa.ufg.br/api/imagery/{layer}/{x}/{y}/14?{params}'
        meta, data = remote.request(url)
        if any(k.lower() in ('x-tile-error', 'x-error-reason') for k in meta['headers']):
            raise ValueError('Imagem de erro')
        profile = next(p for p in profiles({'id': collection}, item) if p['id'] == vis)
        pixels = render_pixels(remote, item, profile, x, y, 14)
        samples = defaultdict(int)
        check_indices(remote, item, {'x': x, 'y': y, 'z': 14, 'source': collection}, samples)
    finally:
        remote.session.close()
    archive = Archive(root)
    replay = render_pixels(archive, archive.scenes[collection, item_id], profile, x, y, 14)
    result = dict(scene=item_id, samples=samples, **compare_encoding(data, pixels),
                  offline_exact=bool(compare(pixels, replay)['exact']))
    if l1c and collection == 'S2_L2A-1':
        result['l1c'] = dict(scene=L1C_ITEM, **compare_encoding(data, l1c_rgb(l1c, x, y)))
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--l1c-directory', type=Path, help=f'Pasta IMG_DATA de {L1C_ITEM} (S2_L1C_BUNDLE-1)')
    args = parser.parse_args()
    failed = False
    for scene in SCENES:
        with tempfile.TemporaryDirectory() as folder:
            try:
                result = evaluate(Path(folder), scene, args.l1c_directory)
                print(json.dumps(result, allow_nan=False), flush=True)
                samples = result['samples']
                if (not result['offline_exact'] or not result['same_rgb']
                        or not result.get('l1c', {}).get('same_rgb', True)
                        or not all(samples.get(k + '_common') for k in ('ndvi', 'ndwi'))
                        or any(v for k, v in samples.items() if k.endswith('_different'))):
                    failed = True
            except Exception as error:
                print(json.dumps({'collection': scene[0], 'error': type(error).__name__}), flush=True)
                failed = True
    raise SystemExit(2 if failed else 0)
