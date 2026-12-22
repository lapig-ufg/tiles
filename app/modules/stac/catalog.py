import json
import math
import os
import re
from datetime import datetime, timedelta, timezone
from threading import Lock
from time import monotonic
from urllib.parse import parse_qs

from shapely.errors import ShapelyError
from shapely.geometry import box, shape

from .errors import Deferred, Missing, Unavailable

ADAPTIVE = 'stac-landsat-local-v1'
EARTH = 'https://earth-search.aws.element84.com/v1/search'
TOKEN = 'https://planetarycomputer.microsoft.com/api/sas/v1/token/landsateuwest/landsat-c2'
S2_TOKEN = 'https://planetarycomputer.microsoft.com/api/sas/v1/token/sentinel2l2a01/sentinel2-l2'
S2_ITEM = 'https://planetarycomputer.microsoft.com/api/stac/v1/collections/sentinel-2-l2a/items/'
S2_AZURE = 'https://sentinel2l2a01.blob.core.windows.net/sentinel2-l2/'
AZURE = 'https://landsateuwest.blob.core.windows.net/landsat-c2/'
USGS = 'https://usgs-landsat.s3.us-west-2.amazonaws.com/collection02/'
SENTINEL = 'https://sentinel-s2-l1c.s3.eu-central-1.amazonaws.com/'
CDSE = 'https://stac.dataspace.copernicus.eu/v1/collections/sentinel-2-l1c/items/'
EODATA = 'https://eodata.dataspace.copernicus.eu/eodata/'
S2_BANDS = {
    'scl': 'SCL',
    'blue': 'B02',
    'green': 'B03',
    'red': 'B04',
    'nir': 'B08',
    'nir08': 'B8A',
    'swir16': 'B11',
    'swir22': 'B12',
}
LS_BANDS = {'blue': 2, 'green': 3, 'red': 4, 'nir08': 5, 'swir16': 6, 'swir22': 7}
INVALID = (KeyError, ValueError, TypeError, AttributeError, IndexError, OverflowError, ShapelyError)


def _require(condition):
    if not condition:
        raise Unavailable()


def _utc(value):
    dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
    _require(dt.tzinfo is not None)
    return dt.astimezone(timezone.utc)


def _pages(transport, collection, recipe):
    start, end = recipe['dates']
    params = {
        'collections': collection,
        'bbox': ','.join(map(str, recipe['bbox'])),
        'datetime': f'{start}T00:00:00Z/{end}T00:00:00Z',
        'limit': 10,
    }
    if (collection == 'landsat-c2-l2' and recipe.get('composite_mode') == 'BEST_IMAGE'
            and recipe.get('version') != ADAPTIVE):
        sensor = recipe['collection'].split('/')[1]
        _require(sensor in ('LT05', 'LE07', 'LC08', 'LC09'))
        params['query'] = json.dumps({
            'platform': {'eq': f'landsat-{sensor[-1]}'},
            'eo:cloud_cover': {'lt': 40},
        }, separators=(',', ':'))
    deadline = monotonic() + 120
    cursors_seen = set()
    previous_ids = set()
    total = None
    for _ in range(100):
        _require(monotonic() < deadline)
        page = transport.json(EARTH, params=params)
        items = page['features']
        _require(page['type'] == 'FeatureCollection' and isinstance(items, list))
        _require(page['numberReturned'] == len(items) <= params['limit'])
        if total is None:
            total = page['numberMatched']
            _require(type(total) is int and 0 <= total <= 1000)
        ids = {item['id'] for item in items}
        _require(not items or ids - previous_ids)
        previous_ids.update(ids)
        _require(page['numberMatched'] == total and len(previous_ids) <= total)
        yield from items
        links = [link for link in page['links'] if link['rel'] == 'next']
        # O Earth Search pode incluir o cursor mesmo na última página.
        if len(previous_ids) == total:
            return
        _require(len(links) == 1 and items)
        link = links[0]
        href = link['href']
        _require(link.get('method', 'GET') == 'GET' and href.startswith(EARTH + '?'))
        cursors = parse_qs(href.split('?', 1)[1], max_num_fields=16)['next']
        _require(len(cursors) == 1 and cursors[0] not in cursors_seen and len(cursors[0]) <= 512)
        cursors_seen.add(cursors[0])
        params = dict(params, next=cursors[0])
    raise Unavailable()


_sas = {}
_sas_locks = {TOKEN: Lock(), S2_TOKEN: Lock()}
_REFRESH_MARGIN = timedelta(minutes=2)


def _reset_sas():
    global _sas, _sas_locks
    _sas = {}
    _sas_locks = {TOKEN: Lock(), S2_TOKEN: Lock()}


if hasattr(os, 'register_at_fork'):
    os.register_at_fork(after_in_child=_reset_sas)


def _request_sas(transport, endpoint):
    response = transport.json(endpoint)
    try:
        token = response['token']
        _require(isinstance(token, str) and token.isascii() and not re.search(r'[?#\x00-\x20\x7f]', token))
        params = parse_qs(token, keep_blank_values=True, strict_parsing=True, max_num_fields=32)
        _require(len(params['sig']) == 1 and params['sig'][0].strip())
        expirations = []
        if 'se' in params:
            _require(len(params['se']) == 1)
            expirations.append(_utc(params['se'][0]))
        if 'msft:expiry' in response:
            expirations.append(_utc(response['msft:expiry']))
        expiry = min(expirations)
        _require(expiry > datetime.now(timezone.utc) + _REFRESH_MARGIN)
        return expiry, token
    except INVALID:
        raise Unavailable() from None


def _signed(transport, url):
    endpoint = S2_TOKEN if url.startswith(S2_AZURE) else TOKEN
    lock = _sas_locks[endpoint]
    if not lock.acquire(timeout=2):
        raise Deferred()
    try:
        if endpoint not in _sas or _sas[endpoint][0] <= datetime.now(timezone.utc) + _REFRESH_MARGIN:
            _sas.pop(endpoint, None)
            _sas[endpoint] = _request_sas(transport, endpoint)
        return url + '?' + _sas[endpoint][1]
    finally:
        lock.release()


def resolve(transport, scene, band):
    try:
        url = scene['assets'][band]
        _require(url.startswith((AZURE, S2_AZURE, USGS, SENTINEL, EODATA)) and '?' not in url)
        return _signed(transport, url) if url.startswith((AZURE, S2_AZURE)) else url
    except INVALID + (Missing,):
        raise Unavailable() from None


def _landsat(item, bands, source):
    sensor, level, grid, date, _, _ = item['id'].split('_')
    instrument = {'LT04': 'tm', 'LT05': 'tm', 'LE07': 'etm'}.get(sensor, 'oli-tirs')
    directory = f'level-2/standard/{instrument}/{date[:4]}/{grid[:3]}/{grid[3:]}/'
    assets = item['assets']
    product = assets['mtl.json']['href'].split('/')[-2]
    _require(re.fullmatch(rf'{sensor}_{level}_{grid}_{date}_[0-9]{{8}}_02_T1', product))
    base = f'{directory}{product}/{product}_'
    files = {'mtl.json': 'MTL.json'}
    for band in bands:
        if band == 'qa_pixel':
            files[band] = 'QA_PIXEL.TIF'
        else:
            number = LS_BANDS[band]
            if sensor in ('LT04', 'LT05', 'LE07') and number < 7:
                number -= 1
            files[band] = f'SR_B{number}.TIF'
    _require(source in ('aws', 'microsoft'))
    prefix = AZURE if source == 'microsoft' else USGS
    for key, filename in files.items():
        _require(assets[key]['href'] == 's3://usgs-landsat/collection02/' + base + filename)
    return {
        'id': item['id'],
        'revision': product,
        'baseline': '02',
        'assets': {key: prefix + base + filename for key, filename in files.items()},
    }


def _verify_mtl(transport, scene, fallback):
    url = scene['assets'].pop('mtl.json')
    if url.startswith(AZURE):
        try:
            if hasattr(type(transport), 'signed_metadata'):
                metadata = transport.signed_metadata(url, _signed)
            else:
                metadata = transport.json(_signed(transport, url))
        except Missing:
            if not fallback:
                raise
            scene['assets'] = {key: value.replace(AZURE, USGS, 1) for key, value in scene['assets'].items()}
            metadata = transport.json(url.replace(AZURE, USGS, 1))
    else:
        metadata = transport.json(url)
    _require(metadata['LANDSAT_METADATA_FILE']['PRODUCT_CONTENTS']['LANDSAT_PRODUCT_ID'] == scene['revision'])


def _surface_scene(item):
    props = item['properties']
    platform, tile, date, _, _ = item['id'].split('_')
    baseline = props['s2:processing_baseline']
    _require(re.fullmatch(r'[0-9]{2}\.[0-9]{2}', baseline))
    product = props['s2:product_uri']
    _require(
        re.fullmatch(
            rf'{platform}_MSIL2A_{date}T[0-9]{{6}}_N{baseline.replace(".", "")}'
            rf'_R[0-9]{{3}}_T{tile}_[0-9]{{8}}T[0-9]{{6}}\.SAFE',
            product,
        )
    )
    return {'id': item['id'], 'revision': product, 'baseline': baseline, 'footprint_s2': item['geometry']}


def surface_assets(transport, scene, bands):
    try:
        product = scene['revision']
        key = re.sub(r'_N[0-9]{4}_', '_', product.removesuffix('.SAFE'))
        item = transport.json(S2_ITEM + key)
        _require(item['collection'] == 'sentinel-2-l2a' and item['id'] == key)
        _require(item['properties']['s2:product_uri'] == product)
        assets = {}
        for band in bands:
            code = S2_BANDS[band]
            href = item['assets'][code]['href']
            _require(href.startswith(S2_AZURE) and f'/{product}/GRANULE/' in href)
            _require(re.search(rf'_{code}_(10|20|60)m\.tif$', href) and '?' not in href)
            assets[band] = href
        return dict(scene, assets=assets)
    except INVALID + (Missing,):
        raise Unavailable() from None


def _sentinel(item, bands):
    props = item['properties']
    platform, tile, date, seq, _ = item['id'].split('_')
    baseline = props['s2:processing_baseline']
    _require(re.fullmatch(r'[0-9]{2}\.[0-9]{2}', baseline))
    product = props['s2:product_uri']
    _require(
        re.fullmatch(
            rf'{platform}_MSIL1C_[0-9]{{8}}T[0-9]{{6}}_N{baseline.replace(".", "")}'
            rf'_R[0-9]{{3}}_T{tile}_[0-9]{{8}}T[0-9]{{6}}\.SAFE',
            product,
        )
    )
    granule = props.get('s2:granule_id') or props['s2:tile_id']
    _require(props.get('s2:tile_id', granule) == granule)
    _require(
        re.fullmatch(
            rf'{platform}_OPER_MSI_L1C_TL_[A-Z0-9_]{{4}}_[0-9]{{8}}T[0-9]{{6}}'
            rf'_A[0-9]{{6}}_T{tile}_N{re.escape(baseline)}',
            granule,
        )
    )
    base = f'tiles/{int(tile[:2])}/{tile[2]}/{tile[3:]}/{date[:4]}/{int(date[4:6])}/{int(date[6:])}/{seq}/'
    assets = {}
    for band in bands:
        path = base + S2_BANDS[band] + '.jp2'
        _require(item['assets'][band]['href'] == 's3://sentinel-s2-l1c/' + path)
        assets[band] = SENTINEL + path
    return {'id': item['id'], 'baseline': baseline, 'revision': product, 'granule': granule, 'assets': assets}


def _copernicus(transport, scene, props):
    product = scene['revision']
    copy = transport.json(CDSE + product.removesuffix('.SAFE'))
    _require(copy['id'] + '.SAFE' == product)
    _require(copy['properties']['processing:version'] == scene['baseline'])
    strip = props['s2:datastrip_id']
    _require(copy['properties']['eopf:datastrip_id'] == strip)
    start = strip.split('_')[-2]
    _require(re.fullmatch(r'S[0-9]{8}T[0-9]{6}', start))
    orbit, tile, _ = scene['granule'].rsplit('_', 3)[1:]
    date = product.split('_')[2]
    base = (
        f'Sentinel-2/MSI/L1C/{date[:4]}/{date[4:6]}/{date[6:8]}/{product}/'
        f'GRANULE/L1C_{tile}_{orbit}_{start[1:]}/IMG_DATA/{tile}_{date}_'
    )
    for band in scene['assets']:
        code = S2_BANDS[band]
        path = base + code + '.jp2'
        _require(copy['assets'][code]['href'] == 's3://eodata/' + path)
        scene['assets'][band] = EODATA + path


def tile_geometry(recipe):
    x, y, z = (recipe[k] for k in ('x', 'y', 'z'))
    n = 2**z

    def latitude(row):
        return math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * row / n))))

    return box(x * 360 / n - 180, latitude(y + 1), (x + 1) * 360 / n - 180, latitude(y))


def for_tile(scenes, recipe):
    if scenes and 'footprint_s2' in scenes[0]:
        tile = tile_geometry(recipe)
        return [s for s in scenes if shape(s['footprint_s2']).intersects(tile)]
    if not scenes or 'footprint' not in scenes[0]:
        return scenes
    tile = tile_geometry(recipe)
    ranked = []
    for scene in scenes:
        footprint = shape(scene['footprint'])
        full = footprint.covers(tile)
        area = tile.area if full else footprint.intersection(tile).area
        if not area:
            continue
        # Em órbitas vizinhas, priorizar o interior da faixa quando data e nuvens coincidem.
        margin = footprint.boundary.distance(tile) if full else 0
        rank = (not full, -area, *scene['priority'], -margin, scene['id'])
        ranked.append((rank, scene))
    ranked.sort(key=lambda item: item[0])
    if recipe.get('version') != ADAPTIVE:
        ranked = ranked[:1]
    return [{k: v for k, v in scene.items() if k not in ('footprint', 'priority')} for _, scene in ranked]


def _verified_candidates(transport, scenes):
    missing = False
    for candidate in scenes:
        scene = dict(candidate, assets=candidate['assets'].copy())
        try:
            _verify_mtl(transport, scene, False)
        except Missing:
            missing = True
            continue
        except INVALID:
            raise Unavailable() from None
        yield scene
    # Uma revisão ausente não comprova a ausência de pixels nas lacunas restantes.
    if missing:
        raise Unavailable()


def verified(transport, scenes, recipe):
    if recipe.get('version') == ADAPTIVE:
        return _verified_candidates(transport, scenes)
    if not scenes or 'mtl.json' not in scenes[0].get('assets', {}):
        return scenes
    scene = dict(scenes[0], assets=scenes[0]['assets'].copy())
    try:
        _verify_mtl(transport, scene, recipe.get('aws_fallback', False))
    except INVALID + (Missing,):
        raise Unavailable() from None
    return [scene]


def search(transport, recipe):
    scenes = regional_search(transport, recipe)
    if scenes and 'footprint' in scenes[0]:
        scenes = for_tile(scenes, recipe) if 'x' in recipe else scenes[:1]
    return verified(transport, scenes, recipe)


def regional_search(transport, recipe):
    try:
        return _search(transport, recipe)
    except INVALID + (Missing,):
        raise Unavailable() from None


def _search(transport, recipe):
    landsat = recipe['layer'] == 'landsat'
    surface = not landsat and recipe['source'] == 'microsoft'
    collection = 'landsat-c2-l2' if landsat else 'sentinel-2-l1c'
    if surface:
        collection = 'sentinel-2-l2a'
    best = landsat and recipe['composite_mode'] == 'BEST_IMAGE'
    source = recipe['source']
    adaptive = recipe.get('version') == ADAPTIVE
    if adaptive:
        _require(best and source == 'microsoft' and not recipe.get('aws_fallback'))
    start, end = recipe['dates']
    region = box(*recipe['bbox'])
    bands = list(recipe['bands'])
    if landsat and (adaptive or not best) and 'qa_pixel' not in bands:
        bands.append('qa_pixel')
    selected = {}
    for item in _pages(transport, collection, recipe):
        _require(item['collection'] == collection)
        key = item['id']
        props = item['properties']
        dt = _utc(props['datetime'])
        if not start <= dt.date().isoformat() < end:
            continue
        date = dt.strftime('%Y%m%d')
        if landsat:
            sensor = key.split('_')[0] if adaptive else recipe['collection'].split('/')[1]
            if adaptive and sensor not in ('LT04', 'LT05', 'LE07', 'LC08', 'LC09'):
                continue
            _require(sensor in ('LT04', 'LT05', 'LE07', 'LC08', 'LC09'))
            if props['platform'] != f'landsat-{sensor[-1]}' or props['landsat:collection_category'] != 'T1':
                continue
            _require(props['landsat:collection_number'] == '02')
            _require(re.fullmatch(rf'{sensor}_L2S[PR]_[0-9]{{6}}_{date}_02_T1', key))
        else:
            level = '2A' if surface else '1C'
            _require(
                source in ('aws', 'copernicus', 'microsoft') and props['s2:product_type'] == 'S2MSI' + level
            )
            _require(re.fullmatch(rf'S2[ABC]_[0-9]{{2}}[A-Z]{{3}}_{date}_[0-9]+_L{level}', key))
            _require(props['platform'] == 'sentinel-2' + key[2].lower())
        footprint = shape(item['geometry'])
        _require(
            footprint.geom_type in ('Polygon', 'MultiPolygon')
            and footprint.is_valid
            and not footprint.is_empty
        )
        if not footprint.intersects(region):
            continue
        cloud = props['eo:cloud_cover']
        _require(0 <= cloud <= 100)
        if best and ((not adaptive and cloud >= 40) or not set(bands).issubset(item['assets'])):
            continue
        if landsat:
            scene = _landsat(item, bands, source)
            order = (key.split('_')[2], date, key)
            if best:
                land = props['landsat:cloud_cover_land']
                _require(-1 <= land <= 100)
                scene['footprint'] = item['geometry']
                scene['priority'] = [cloud, land if land >= 0 else 101, -int(date)]
                order = (*scene['priority'], key)
        else:
            scene = _surface_scene(item) if surface else _sentinel(item, bands)
            order = (-cloud, dt, key)
        value = (order, scene, props)
        _require(key not in selected or selected[key][:2] == value[:2])
        selected[key] = value
    entries = sorted(selected.values(), key=lambda entry: entry[0])
    if best:
        return [entry[1] for entry in entries]
    for _, scene, props in entries:
        if landsat:
            _verify_mtl(transport, scene, recipe.get('aws_fallback', False))
        elif source == 'copernicus':
            _copernicus(transport, scene, props)
    return [scene for _, scene, _ in entries]
