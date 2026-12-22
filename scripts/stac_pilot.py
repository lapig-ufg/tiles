import argparse
import json
import os
import sys
import time
import traceback
from pathlib import Path

from redis import Redis, RedisError

ROOT = Path(__file__).resolve().parents[1] / 'output' / 'stac-pilot'
BUDGETS = {
    'earth': {
        'window_seconds': 3600,
        'requests': 30,
        'bytes': 15 * 2**20,
        'rpm': 15,
        'concurrency': 2,
        'bytes_per_second': 2**20,
    },
    'microsoft': {
        'window_seconds': 3600,
        'requests': 60,
        'bytes': 40 * 2**20,
        'rpm': 24,
        'concurrency': 2,
        'bytes_per_second': 2**21,
    },
    'cdse': {
        'window_seconds': 3600,
        'requests': 40,
        'bytes': 32 * 2**20,
        'rpm': 12,
        'concurrency': 2,
        'bytes_per_second': 2**21,
    },
}


def run(layer, west=False, control=False, catalog_only=False, check_cdse=False):
    os.environ.update(
        STAC_BUDGETS=json.dumps(BUDGETS),
        USE_MONGODB_VIS_PARAMS='false',
        SKIP_GEE_INIT='true',
        STAC_AWS_FALLBACK='false',
        STAC_LANDSAT_SOURCE='microsoft',
        STAC_SENTINEL_SOURCE='copernicus' if check_cdse else 'microsoft',
    )
    from app.modules.stac import catalog, service
    from app.modules.stac.admission import Spacing
    from app.modules.stac.errors import Deferred
    from app.modules.stac.storage import Bands, CatalogCache
    from app.modules.stac.transport import CdseError, Transport
    from scripts.compare_stac_tiles import compare

    redis = Redis(unix_socket_path=str(ROOT / 'redis/pilot.sock'))
    service.check_coordinator(redis)
    landsat = layer == 'landsat'
    if layer not in ('landsat', 's2_harmonized') or (west and not landsat):
        raise ValueError('Recorte inválido')
    if (
        check_cdse
        and not catalog_only
        and not all(os.getenv('STAC_CDSE_' + key) for key in ('ACCESS_KEY_ID', 'SECRET_ACCESS_KEY'))
    ):
        raise RuntimeError('Credenciais CDSE ausentes')
    name = layer + ('-west' if west else '')
    recipe = service.recipe_for(
        {
            'layer': layer,
            'year': 2024,
            'month': 8,
            'period': 'MONTH',
            'x': 2945 if west else 2971,
            'y': 4484 if west else 4481,
            'z': 13,
            'composite_mode': 'BEST_IMAGE',
            'visparam': 'landsat-tvi-false' if landsat else 'tvi-red',
        }
    )
    if recipe['aws_fallback'] or recipe['source'] != ('copernicus' if check_cdse else 'microsoft'):
        raise ValueError('Origem fora do piloto')
    if not landsat:
        recipe['bbox'] = list(catalog.tile_geometry(recipe).bounds)
    output = name + ('-l2a' if not landsat and not check_cdse else '')
    target = ROOT / (output + ('-control.png' if control else '-stac.png'))
    reference = ROOT / (name + '.jpg')
    if not reference.is_file():
        raise FileNotFoundError(reference)
    reported = False
    for _ in range(120):
        transport = CatalogCache(Transport(redis, True), redis)
        try:
            if control and landsat:
                product = 'LC08_L2SP_222072_20240819_02_T1'
                page = transport.json(
                    catalog.EARTH, params={'collections': 'landsat-c2-l2', 'ids': product, 'limit': 1}
                )
                (item,) = page['features']
                if item['id'] != product or item['collection'] != 'landsat-c2-l2':
                    raise ValueError('Produto de controle incompatível')
                scene = catalog._landsat(item, recipe['bands'], 'microsoft')
                catalog._verify_mtl(transport, scene, False)
                scenes = [scene]
            else:
                selection = service._selection(redis, transport, recipe, True, None, None)
                scenes = catalog.verified(transport, catalog.for_tile(selection['scenes'], recipe), recipe)
                if control:
                    scenes = [
                        s
                        for s in scenes
                        if s['revision'].startswith('S2A_MSIL2A_20240819T133141_N0511_R081_T22KFG_')
                    ]
                    if len(scenes) != 1:
                        raise RuntimeError('Cena Sentinel-2 de controle ausente ou ambígua')
            if not reported:
                print('Produtos', [s['revision'] for s in scenes])
                reported = True
            if catalog_only:
                return
            if check_cdse:
                if not scenes:
                    raise RuntimeError('Nenhuma cena disponível')
                try:
                    scene = scenes[-1]
                    asset = scene['assets']['red']
                    metadata = transport.check_cdse(asset)
                except CdseError as exc:
                    sys.exit(f'Copernicus HTTP {exc.status} ({exc.code}). Verificação interrompida.')
                check_cdse = False
                identity = service.fingerprint([asset, scene['revision'], 'red'])
                redis.set('stac:head:' + identity, json.dumps(metadata), ex=21600, nx=True)
                print('Copernicus HTTP 206. Acesso à banda B04 confirmado.')
            data = service.render(recipe, scenes, Bands(redis, transport, service.resolve))
            target.write_bytes(data)
            print(compare(reference, target))
            return
        except Spacing as exc:
            time.sleep(exc.seconds)
        except Deferred as exc:
            if exc.retry_after > 10:
                raise
            time.sleep(exc.retry_after)
    raise RuntimeError('Limite de adiamentos')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('layer', choices=['landsat', 's2_harmonized'])
    parser.add_argument('area', nargs='?', choices=['west'])
    parser.add_argument('--control', action='store_true')
    parser.add_argument('--catalog-only', action='store_true')
    parser.add_argument('--check-cdse', action='store_true')
    args = parser.parse_args()
    if args.check_cdse and (args.layer != 's2_harmonized' or args.catalog_only):
        parser.error('A verificação exige o piloto Sentinel-2 com leitura de imagens')
    if args.layer != 'landsat' and (args.area or (args.control and args.check_cdse)):
        parser.error('Recorte ou controle incompatível com o provedor')
    try:
        run(args.layer, bool(args.area), args.control, args.catalog_only, args.check_cdse)
    except (RuntimeError, RedisError, KeyError, ValueError, OSError) as exc:
        print(
            type(exc).__name__,
            [(Path(f.filename).name, f.lineno) for f in traceback.extract_tb(exc.__traceback__)],
        )
        sys.exit(1)
