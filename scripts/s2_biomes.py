import json
import math
import os
import time

import numpy as np
import requests

from scripts.stac_pilot import BUDGETS, ROOT

OUT = ROOT / 'biomes'
SITES = {
    'Amazônia': (-54.96, -3.12),
    'Cerrado': (-49.40, -16.70),
    'Caatinga': (-40.47, -9.16),
    'Mata Atlântica': (-48.20, -24.20),
    'Pantanal': (-56.80, -17.70),
    'Pampa': (-54.10, -30.76),
}
BANDS = ['B8A', 'B11', 'B04', 'B03', 'B02', 'B08']
PC = 'https://planetarycomputer.microsoft.com/api/'


def setup():
    from redis import Redis

    os.environ.update(
        STAC_BUDGETS=json.dumps(BUDGETS),
        STAC_AWS_FALLBACK='false',
        REDIS_URL='unix://' + str(ROOT / 'redis/pilot.sock'),
        GEE_HTTP_TIMEOUT_SECONDS='75',
        USE_MONGODB_VIS_PARAMS='false',
        SKIP_GEE_INIT='true',
    )
    from app.modules.stac.service import check_coordinator

    redis = Redis(unix_socket_path=str(ROOT / 'redis/pilot.sock'))
    check_coordinator(redis)
    OUT.mkdir(exist_ok=True)
    return redis


def get(redis, url, params, limit):
    from app.modules.stac.admission import Lease, Spacing
    from app.modules.stac.catalog import EARTH
    from app.modules.stac.errors import Deferred
    from app.modules.stac.transport import _retry_after

    if url != EARTH and not url.startswith(PC):
        raise ValueError('Origem inválida')
    origin = 'earth' if url == EARTH else 'microsoft'
    for _ in range(30):
        try:
            with (
                Lease(redis, origin, True, limit) as lease,
                requests.get(
                    url,
                    params=params,
                    headers={'Accept-Encoding': 'identity'},
                    stream=True,
                    allow_redirects=False,
                    timeout=(6, 18),
                ) as response,
            ):
                if response.status_code in (429, 503):
                    lease.pause(_retry_after(response.headers.get('Retry-After')))
                if response.status_code != 200:
                    raise RuntimeError(f'{origin} HTTP {response.status_code}')
                if int(response.headers.get('Content-Length', 0)) > limit:
                    raise ValueError('Resposta acima do limite')
                data = response.raw.read(limit)
                if len(data) == limit:
                    raise ValueError('Resposta acima do limite')
                lease.success()
                return data
        except Spacing as exc:
            time.sleep(exc.seconds)
        except Deferred as exc:
            if exc.retry_after > 10:
                raise
            time.sleep(exc.retry_after)
    raise RuntimeError('Limite de adiamentos')


def cases():
    for idx, (biome, (lon, lat)) in enumerate(SITES.items()):
        for wet in (False, True):
            z = 14 + ((idx // 2 + wet) % 2)
            n = 2**z
            x = int((lon + 180) * n / 360)
            y = int((1 - math.asinh(math.tan(math.radians(lat))) / math.pi) * n / 2)
            yield {
                'biome': biome,
                'period': 'WET' if wet else 'DRY',
                'year': 2025 if wet and idx != 2 else 2024,
                'month': (3 if idx in (3, 4) else 2) if wet else 8,
                'x': x,
                'y': y,
                'z': z,
                'site': idx,
            }


def folder(case):
    path = OUT / (
        f'{case["site"]}-{case["period"]}-{case["year"]}-z{case["z"]}'
        + (f'-{case["month"]:02d}' if case['month'] in (1, 4) else '-mar' if case['month'] == 3 else '')
    )
    if case.get('alternate'):
        path = path.with_name(path.name + '-clear')
    path.mkdir(exist_ok=True)
    return path


def choose(redis, c):
    from shapely.geometry import shape

    from app.modules.stac.catalog import EARTH, _surface_scene, tile_geometry

    dest = folder(c) / 'scene.json'
    if dest.exists():
        scene = json.loads(dest.read_text())
        if any(scene.get(k) != v for k, v in c.items()):
            raise ValueError('Amostra não corresponde ao cache')
        return scene
    tile = tile_geometry(c)
    date = f'{c["year"]}-{c["month"]:02d}'
    params = {
        'collections': 'sentinel-2-l2a',
        'bbox': ','.join(map(str, tile.bounds)),
        'datetime': f'{date}-01T00:00:00Z/{date}-28T23:59:59Z',
        'limit': 10,
        'sortby': '+properties.eo:cloud_cover',
    }
    page = json.loads(get(redis, EARTH, params, 524288))
    valid = [
        f
        for f in page['features']
        if f['collection'] == 'sentinel-2-l2a'
        and f['properties']['datetime'].startswith(date)
        and shape(f['geometry']).covers(tile)
    ]
    best = min(valid, key=lambda f: (f['properties']['eo:cloud_cover'], f['id']))
    scene = _surface_scene(best)
    result = dict(
        c,
        product=scene['revision'].removesuffix('.SAFE'),
        cloud=best['properties']['eo:cloud_cover'],
        earth_id=scene['id'],
    )
    dest.write_text(json.dumps(result, ensure_ascii=False))
    return result


def microsoft(redis, c):
    import re

    from rasterio.io import MemoryFile
    from rasterio.transform import from_bounds
    from rasterio.warp import transform_bounds

    from app.modules.stac.catalog import tile_geometry

    scene = choose(redis, c)
    product = scene['product']
    key = re.sub(r'_N[0-9]{4}_', '_', product)
    base = 'collections/sentinel-2-l2a/items/' + key
    target = folder(c) / 'microsoft.npy'
    copies = json.loads((folder(c) / 'copies.json').read_text())
    ids = json.loads((folder(c) / 'ids.json').read_text())
    if copies.get(key) != product or ids['sr'] != product:
        raise ValueError('Revisão diferente')
    if target.exists():
        return np.load(target)
    url = PC + 'data/v1/' + base + '/tiles/WebMercatorQuad/{z}/{x}/{y}@1x.tif'.format(**c)
    data = get(redis, url, {'assets': BANDS, 'return_mask': 'false'}, 800 * 1024)
    with MemoryFile(data) as mem, mem.open(driver='GTiff') as ds:
        bounds = transform_bounds(4326, 3857, *tile_geometry(c).bounds)

        if (
            ds.crs.to_epsg() != 3857
            or ds.shape != (256, 256)
            or ds.dtypes != ('uint16',) * 6
            or not ds.transform.almost_equals(from_bounds(*bounds, 256, 256))
        ):
            raise ValueError('Grade incompatível')
        raw = ds.read()
    np.save(target, raw)
    return raw


def same_pass(a, b):
    left, right = a.split('_'), b.split('_')
    return left[0] == right[0] and left[2:6] == right[2:6]


def inventory(scenes):
    import ee

    from app.core.gee_admission import call_gee
    from scripts.s2_parity import SR, TOA

    queries = {}
    for i, c in enumerate(scenes):
        prod = c['product']
        tile = prod.split('_')[5][1:]
        date = prod.split('_')[2][:8]
        day = ee.Date.parse('yyyyMMdd', date)
        for prefix, collection in [('sr', SR), ('toa', TOA)]:
            ic = (
                ee.ImageCollection(collection)
                .filterDate(day, day.advance(1, 'day'))
                .filter(ee.Filter.eq('MGRS_TILE', tile))
            )
            queries[prefix + str(i)] = ic.aggregate_array('PRODUCT_ID')
    found = call_gee(ee.Dictionary(queries).getInfo, operation='compute', background=True)
    for i, c in enumerate(scenes):
        ids = {}
        for prefix in ('sr', 'toa'):
            matches = [p for p in found[prefix + str(i)] if same_pass(p, c['product'])]
            if prefix == 'sr' and c['product'] in matches:
                matches = [c['product']]
            if len(matches) != 1:
                print(c['biome'], c['period'], prefix, found[prefix + str(i)], flush=True)
                break
            ids[prefix] = matches[0]
        else:
            (folder(c) / 'ids.json').write_text(json.dumps(ids))
            print(c['biome'], c['period'], ids['sr'], flush=True)


def gee(c):
    import ee

    from app.core.gee_admission import call_gee
    from scripts.s2_parity import SR, TOA, grid

    dest = folder(c) / 'gee.npy'
    if dest.exists() or not (folder(c) / 'ids.json').exists():
        return
    ids = json.loads((folder(c) / 'ids.json').read_text())
    layers = []
    for prefix, collection in [('sr', SR), ('toa', TOA)]:
        pid = ids[prefix]
        day = ee.Date.parse('yyyyMMdd', pid.split('_')[2][:8])
        ic = (
            ee.ImageCollection(collection)
            .filterDate(day, day.advance(1, 'day'))
            .filter(ee.Filter.eq('PRODUCT_ID', pid))
        )
        bands = ['B8A', 'B11', 'B4', 'B3', 'B2', 'B8'] + (['SCL'] if prefix == 'sr' else [])
        layers.append(
            ee.Image(ic.first()).select(bands).toUint16().unmask(65535).rename([prefix + b for b in bands])
        )
    data = call_gee(
        ee.data.computePixels,
        {
            'expression': ee.Image.cat(*layers),
            'grid': grid((c['x'], c['y'], c['z'])),
            'fileFormat': 'NUMPY_NDARRAY',
        },
        operation='compute',
        background=True,
    )
    if data.shape != (256, 256):
        raise ValueError('Grade inválida')
    np.save(dest, data, allow_pickle=False)
    print('GEE', c['biome'], c['period'], flush=True)


def references():
    from scripts.s2_parity import gee_session

    redis = setup()
    scenes = [choose(redis, c) for c in cases()]
    if all((folder(c) / 'gee.npy').exists() for c in scenes):
        return
    with gee_session():
        missing = [c for c in scenes if not (folder(c) / 'ids.json').exists()]
        if missing:
            inventory(missing)
        for c in scenes:
            gee(c)


def pc_inventory(redis, scenes):
    def clause(c):
        p = c['product'].split('_')
        day = p[2][:8]
        date = day[:4] + '-' + day[4:6] + '-' + day[6:]
        return {
            'op': 'and',
            'args': [
                {'op': '=', 'args': [{'property': 's2:mgrs_tile'}, p[5][1:]]},
                {'op': '>=', 'args': [{'property': 'datetime'}, {'timestamp': date + 'T00:00:00Z'}]},
                {'op': '<', 'args': [{'property': 'datetime'}, {'timestamp': date + 'T23:59:59Z'}]},
            ],
        }

    expr = {'op': 'or', 'args': [clause(c) for c in scenes]}
    params = {
        'collections': 'sentinel-2-l2a',
        'limit': 50,
        'filter-lang': 'cql2-json',
        'filter': json.dumps(expr, separators=(',', ':')),
        'fields': 'id,properties.s2:product_uri',
    }
    page = json.loads(get(redis, PC + 'stac/v1/search', params, 768 * 1024))
    items = {f['id']: f['properties']['s2:product_uri'].removesuffix('.SAFE') for f in page['features']}
    print(len(items), flush=True)
    for c in scenes:
        matches = {k: v for k, v in items.items() if same_pass(v, c['product'])}
        print(c['biome'], c['period'], list(matches), flush=True)
        (folder(c) / 'copies.json').write_text(json.dumps(matches))


def fetch_tiles():
    r = setup()
    for c in cases():
        if (folder(c) / 'ids.json').exists():
            microsoft(r, c)
            print('Microsoft', c['biome'], c['period'], flush=True)


def clear_amazon():
    from scripts.s2_parity import SR, gee_session

    r = setup()
    import ee

    from app.core.gee_admission import call_gee

    c = list(cases())[1]
    from app.modules.stac.catalog import tile_geometry

    tile = tile_geometry(c)
    with gee_session():
        roi = ee.Geometry.Rectangle(list(tile.bounds))

        def score(image):
            scl = image.select('SCL')
            clear = scl.gte(4).And(scl.lte(6))
            return image.set('fraction', clear.reduceRegion(ee.Reducer.mean(), roi, 40).get('SCL'))

        collection = (
            ee.ImageCollection(SR).filterDate('2025-01-01', '2025-04-30').filterBounds(roi).map(score)
        )
        pairs = call_gee(
            collection.reduceColumns(ee.Reducer.toList(2), ['PRODUCT_ID', 'fraction']).getInfo,
            operation='compute',
            background=True,
        )['list']
        ranked = sorted(((p, v) for p, v in pairs if v is not None), key=lambda pair: -pair[1])
        print('Candidatas', ranked[:5], flush=True)
        (OUT / 'amazon-options.json').write_text(json.dumps(ranked))
    alternate(r, ranked)


def alternate(r, ranked):
    import re

    from shapely.geometry import shape

    from app.modules.stac.catalog import EARTH, _surface_scene, tile_geometry
    from scripts.s2_parity import gee_session

    c = list(cases())[1]
    tile = tile_geometry(c)
    wanted = [p for p, v in ranked if v >= 0.2][:8]
    if not wanted:
        raise ValueError('Sem cobertura')
    ids = [f'{p[:3]}_{p.split("_")[5][1:]}_{p.split("_")[2][:8]}_0_L2A' for p in wanted]
    page = json.loads(
        get(r, EARTH, {'collections': 'sentinel-2-l2a', 'ids': ','.join(ids), 'limit': 10}, 524288)
    )
    earth = {
        _surface_scene(f)['revision'].removesuffix('.SAFE'): f
        for f in page['features']
        if shape(f['geometry']).covers(tile)
    }
    print('Earth', list(earth), flush=True)
    keys = [re.sub(r'_N[0-9]{4}_', '_', p) for p in wanted if p in earth]
    if not keys:
        raise ValueError('Sem cena completa')
    page = json.loads(
        get(
            r,
            PC + 'stac/v1/search',
            {
                'collections': 'sentinel-2-l2a',
                'ids': ','.join(keys),
                'limit': 10,
                'fields': 'id,properties.s2:product_uri',
            },
            256 * 1024,
        )
    )
    copies = {f['id']: f['properties']['s2:product_uri'].removesuffix('.SAFE') for f in page['features']}
    p = next(p for p in wanted if p in earth and p in copies.values())
    f = earth[p]
    c = dict(
        c,
        month=int(p.split('_')[2][4:6]),
        product=p,
        cloud=f['properties']['eo:cloud_cover'],
        earth_id=f['id'],
        alternate=True,
    )
    location = folder(c)
    (location / 'scene.json').write_text(json.dumps(c))
    (location / 'copies.json').write_text(json.dumps(copies))
    with gee_session():
        inventory([c])
        gee(c)
    microsoft(r, c)


def main():
    redis = setup()
    scenes = [choose(redis, c) for c in cases()]
    missing = [s for s in scenes if not (folder(s) / 'copies.json').exists()]
    if missing:
        pc_inventory(redis, missing)
    references()
    fetch_tiles()
    cloudy = folder(scenes[1]) / 'gee.npy'
    if cloudy.exists() and not np.isin(np.load(cloudy)['srSCL'], [4, 5, 6]).any():
        existing = list(OUT.glob('0-WET-*-clear/scene.json'))
        if not existing:
            clear_amazon()
        else:
            from scripts.s2_parity import gee_session

            for path in existing:
                scene = json.loads(path.read_text())
                if not (path.parent / 'gee.npy').exists():
                    with gee_session():
                        inventory([scene])
                        gee(scene)
                microsoft(redis, scene)


if __name__ == '__main__':
    main()
