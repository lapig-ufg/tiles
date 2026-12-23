import json
import math
import re
import secrets
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone

from shapely.geometry import Point, shape

from app.cache.campaign_manifest import fingerprint
from . import catalog
from .errors import Missing, Unavailable
from .storage import Bands, CatalogCache, publish, remember, reserve
from .transport import Transport

DAY = 86400
BANDS = {
    'landsat': ('qa_pixel', 'nir08', 'red', 'green'),
    's2_harmonized': ('scl', 'nir', 'red', 'green'),
}


def indices(layer, baseline, nir, red, green):
    def reflectance(raw):
        if raw is None or raw == 0:
            return None
        if layer == 'landsat':
            return raw * 0.0000275 - 0.2
        return (raw - (1000 if float(baseline) >= 4 else 0)) / 10000

    def ratio(a, b):
        if a is None or b is None or min(a, b) < 0 or a + b == 0:
            return None
        return round((a - b) / (a + b), 6)

    n, r, g = map(reflectance, (nir, red, green))
    ndvi = ratio(n, r)
    if layer == 'landsat' and ndvi is not None and ndvi < 0:
        ndvi = None
    return {'ndvi': ndvi, 'ndwi': ratio(g, n)}


def clear(layer, quality):
    if quality is None:
        return False
    if layer == 'landsat':
        # As séries históricas excluem nuvem e sombra, sem dilatar a máscara.
        return quality & ((1 << 0) | (1 << 3) | (1 << 4)) == 0
    return quality in (4, 5, 6, 7)


def scenes(transport, layer, xy, start, end):
    landsat = layer == 'landsat'
    collection = 'landsat-c2-l2' if landsat else 'sentinel-2-l2a'
    lon, lat = xy
    area = [max(-180, lon - 1e-5), lat - 1e-5, min(180, lon + 1e-5), lat + 1e-5]
    query = {'dates': [start.isoformat(), end.isoformat()], 'bbox': area}
    found = {}
    for item in catalog._pages(transport, collection, query):
        props = item['properties']
        when = catalog._utc(props['datetime'])
        key = item['id']
        if item['collection'] != collection:
            raise Unavailable()
        if not start <= when.date() < end or not shape(item['geometry']).covers(Point(*xy)):
            continue
        stamp = when.strftime('%Y%m%d')
        if landsat:
            if props['landsat:collection_category'] != 'T1':
                continue
            if not re.fullmatch(rf'(LT0[45]|LE07|LC0[89])_L2S[PR]_[0-9]{{6}}_{stamp}_02_T1', key):
                continue
            scene = catalog._landsat(item, BANDS[layer], 'microsoft')
        else:
            if not re.fullmatch(rf'S2[ABC]_[0-9]{{2}}[A-Z]{{3}}_{stamp}_[0-9]+_L2A', key):
                continue
            if props['eo:cloud_cover'] >= 20:
                continue
            scene = catalog._surface_scene(item)
            scene.pop('footprint_s2')
        found[key] = dict(scene, time=when.isoformat())
    return sorted(found.values(), key=lambda s: (s['time'], s['id']), reverse=True)


def sample(reader, scene, band, xy):
    # O leitor HTTP local precisa continuar atendendo enquanto o GDAL executa.
    with reader.open(scene, band) as source:
        try:
            result = subprocess.run(
                [sys.executable, '-m', 'app.modules.stac.point_worker', source],
                input=json.dumps(xy).encode(), stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, timeout=45, check=False,
            )
        except subprocess.TimeoutExpired:
            raise Unavailable() from None
        if result.returncode:
            raise Unavailable()
        return json.loads(result.stdout)


def observation(redis, transport, layer, xy, scene):
    bands = BANDS[layer]
    scene = dict(scene, assets=scene.get('assets', {}).copy())
    if layer == 'landsat':
        catalog._verify_mtl(transport, scene, False)
    else:
        scene = catalog.surface_assets(transport, scene, bands)
    reader = Bands(redis, transport, catalog.resolve)

    def read(band):
        key = 'stac:pixel:v1:' + fingerprint([scene['revision'], xy, band])
        return remember(redis, key, 7 * DAY, lambda: sample(reader, scene, band, xy))

    if not clear(layer, read(bands[0])):
        return None
    values = indices(layer, scene['baseline'], *(read(b) for b in bands[1:]))
    if all(v is None for v in values.values()):
        return None
    return dict(values, time=scene['time'], scene=scene['id'])


def months(layer, xy, first, last, today):
    if layer not in BANDS or not (-180 <= xy[0] < 180 and -90 < xy[1] < 90):
        raise ValueError('Ponto inválido')
    if not 1985 <= first <= last <= today.year:
        raise ValueError('Período inválido')
    version = 'v2' if layer == 'landsat' else 'v1'
    prefix = f'stac:series:{version}:' + fingerprint([layer, xy]) + ':'
    for year in range(last, first - 1, -1):
        for month in range(today.month if year == today.year else 12, 0, -1):
            start = date(year, month, 1)
            end = (start + timedelta(days=32)).replace(day=1)
            yield prefix + start.isoformat(), start, min(end, today + timedelta(days=1))


def advance(redis, layer, xy, key, start, end):
    transport = CatalogCache(Transport(redis, True), redis)
    ttl = 3600 if end > datetime.now(timezone.utc).date() - timedelta(days=60) else 180 * DAY
    with reserve(redis, key) as lease:
        state = json.loads(redis.get(key) or '{}')
        if state.get('done'):
            return
        if 'pending' not in state:
            with transport.searching(key):
                pending = scenes(transport, layer, xy, start, end)
            state = {'rows': [], 'pending': pending, 'done': not pending}
            publish(redis, lease, key, json.dumps(state), ttl)
        if state['pending']:
            scene = state['pending'][0]
            try:
                row = observation(redis, transport, layer, xy, scene)
            except Missing:
                state['missing'] = state.get('missing', 0) + 1
                ttl = 3600
                row = None
            if row:
                state['rows'].append(row)
            state['pending'].pop(0)
            state['done'] = not state['pending']
            publish(redis, lease, key, json.dumps(state), min(ttl, 3600) if state.get('missing') else ttl)


def coordinates(point):
    xy = point['lon'], point['lat']
    if any(type(value) not in (float, int) or not math.isfinite(value) for value in xy):
        raise ValueError('Coordenadas inválidas')
    return xy


def snapshot(layer, xy, first, last):
    from .regional import coordinator
    from .service import check_coordinator
    from app.tasks.cache_operations import prepare_stac_series

    windows = list(months(layer, xy, first, last, datetime.now(timezone.utc).date()))
    with coordinator() as redis:
        check_coordinator(redis)
        states = redis.mget([w[0] for w in windows])
        rows, waiting, missing = [], [], 0
        for window, raw in zip(windows, states, strict=True):
            state = json.loads(raw or '{}')
            rows.extend(state.get('rows', []))
            missing += state.get('missing', 0)
            if not state.get('done'):
                waiting.append(window)
        delay = 0
        if waiting:
            key, start, end = waiting[0]
            gate = key + ':job'
            token = secrets.token_hex(16)
            if redis.set(gate, token, ex=180, nx=True):
                try:
                    prepare_stac_series.apply_async(
                        args=(layer, xy, start.isoformat(), token), expires=90, retry=False,
                    )
                except Exception:
                    release_job(redis, key, token, 0)
                    raise
            delay = max(5, redis.ttl(key + ':pause'))
    rows.sort(key=lambda r: (r['time'], r['scene']))
    return dict(source='microsoft', layer=layer, rows=rows, months=len(windows),
                completed=len(windows) - len(waiting), missing=missing, retryAfter=delay)


def release_job(redis, key, token, delay):
    from redis.exceptions import WatchError

    gate = key + ':job'
    with redis.pipeline() as pipe:
        try:
            pipe.watch(gate)
            if pipe.get(gate) not in (token, token.encode()):
                return
            pipe.multi()
            if delay:
                pipe.set(key + ':pause', '1', ex=delay)
                pipe.set(gate, 'paused', ex=delay)
            else:
                pipe.delete(gate, key + ':pause')
            pipe.execute()
        except WatchError:
            return


def prepare(layer, xy, start, token):
    from .regional import coordinator
    from .service import check_coordinator

    start = date.fromisoformat(start)
    today = datetime.now(timezone.utc).date()
    key, start, end = next(w for w in months(layer, xy, start.year, start.year, today) if w[1] == start)
    with coordinator() as redis:
        check_coordinator(redis)
        if redis.get(key + ':job') not in (token, token.encode()):
            return
        delay = 0
        try:
            advance(redis, layer, xy, key, start, end)
        except Unavailable as error:
            delay = max(1, math.ceil(error.retry_after))
        except Exception:
            delay = 60
            raise
        finally:
            release_job(redis, key, token, delay)
