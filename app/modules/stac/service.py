import hashlib
import json
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import urlsplit

from botocore.exceptions import ClientError
from celery.exceptions import CeleryError
from kombu.exceptions import KombuError
from pymongo import ReturnDocument
from redis.exceptions import RedisError

from app.cache.campaign_manifest import fingerprint
from app.cache.metrics import stac_duration, stac_results
from app.cache.sync_cache import SyncTileCache, validate_offline_image
from app.core.config import settings
from app.modules.bdc.catalog import period_dates, tile_region
from app.visualization.catalog_config import (
    resolve_landsat_config_sync,
    resolve_s2_config_sync,
)

from .catalog import ADAPTIVE, for_tile, resolve, tile_geometry, verified
from .catalog import regional_search as search
from .errors import Deferred, Missing, NoData, Prepare, Unavailable
from .render import band_names, render
from .storage import Bands, CatalogCache, publish, reserve
from .transport import Transport

VERSION = 'stac-v1'
# O contrato do manifesto exige um instante finito para cada item concluído.
ARCHIVED = 253402300799
HOT_TTL = 30 * 86400


@dataclass(frozen=True)
class Result:
    data: bytes | None
    expires_at: float
    hit: bool = False
    empty: bool = False


def calibrated(name, vis):
    if vis.get('index'):
        return vis
    # Limites de exibição para reflectância de superfície, sem modificar os valores das bandas.
    ranges = {
        'tvi-red': ([594, 583, 135], [5499, 4644, 3016]),
        'tvi-green': ([583, 594, 135], [4644, 5499, 3016]),
        'tvi-rgb': ([-64, -190, 6], [3335, 2814, 2391]),
    }
    if name in ranges:
        low, high = ranges[name]
        return dict(vis, min=low, max=high)
    if name == 'landsat-tvi-false':
        # Ajuste linear de exibição estimado no recorte de Goiás, em agosto de 2024.
        return dict(vis, rgb_gain=[0.976569, 0.978329, 0.970811], rgb_bias=[2.659668, 2.872099, 3.085553])
    return vis


def region_for(params, collection):
    region, bbox = tile_region(params['x'], params['y'], params['z'])
    if collection in ('sentinel-2-l2a', ADAPTIVE):
        # Agrupa os vizinhos sazonais sem buscar todas as órbitas do geohash.
        z = params['z']
        shift = max(0, z - (13 if params['period'] == 'MONTH' else 10))
        if collection == ADAPTIVE:
            region = f"{z-shift}/{params['x'] >> shift}/{params['y'] >> shift}"
        bbox = list(
            tile_geometry({'x': params['x'] >> shift, 'y': params['y'] >> shift, 'z': z - shift}).bounds
        )
    return region, bbox


def recipe_for(params):
    year = params['year']
    landsat = params['layer'] == 'landsat'
    if landsat:
        collection, vis = resolve_landsat_config_sync(params['visparam'], year)
        profile = {'visparam': vis}
        source = settings.get('STAC_LANDSAT_SOURCE', 'microsoft')
        allowed = ('microsoft', 'aws')
    else:
        collection = 'COPERNICUS/S2_HARMONIZED'
        profile = resolve_s2_config_sync(params['visparam'])
        source = settings.get('STAC_SENTINEL_SOURCE', 'microsoft')
        allowed = ('aws', 'copernicus', 'microsoft')
        if source == 'microsoft':
            collection = 'sentinel-2-l2a'
    original_vis = profile['visparam']
    if 'stac_mode' in params:
        if source != 'microsoft' or settings.get('STAC_AWS_FALLBACK', False) is not False:
            raise Unavailable()
        if params['stac_mode'] not in ('original', 'calibrated'):
            raise Unavailable()
        if params['stac_mode'] == 'calibrated':
            profile = dict(profile, visparam=calibrated(params['visparam'], profile['visparam']))
    if source not in allowed:
        raise Unavailable()
    version = 'stac-best-v2' if landsat and params['composite_mode'] == 'BEST_IMAGE' else VERSION
    if version == 'stac-best-v2' and 'stac_mode' in params and params['period'] in ('WET', 'DRY'):
        version = ADAPTIVE
    region, bbox = region_for(params, ADAPTIVE if version == ADAPTIVE else collection)
    return dict(
        params,
        **({'original_vis': original_vis} if params.get('stac_mode') == 'calibrated' else {}),
        region=region,
        bbox=bbox,
        version=version,
        source=source,
        aws_fallback=landsat and settings.get('STAC_AWS_FALLBACK', False) is True,
        collection=collection,
        vis=profile['visparam'],
        bands=band_names(collection, profile),
        dates=list(period_dates(params['period'], year, params['month'])),
    )


class SelectionChanged(Unavailable):
    pass


def _manifest(redis, transport, region, historical):
    # A calibração afeta os pixels, mas não a busca de cenas ou as bandas.
    query = region.copy()
    query.pop('stac_mode', None)
    if 'original_vis' in query:
        query['vis'] = query.pop('original_vis')
    identity = query.copy()
    if 'stac_mode' in region and region['source'] == 'microsoft':
        identity.pop('vis', None)
        identity.pop('visparam', None)
        identity['bands'] = sorted(set(region['bands']))
    key = 'stac:manifest:' + fingerprint(identity)

    ttl = 604800 if historical else 21600

    def read():
        data = redis.get(key)
        if data is not None:
            selection = json.loads(data)
            lifetime = ttl if selection['scenes'] else 3600
            if time.time() < selection['checked'] + lifetime:
                return dict(selection, recipe=region)
        return None

    current = read()
    if current is not None or transport is None:
        return current
    with reserve(redis, key) as lease:
        current = read()
        if current is not None:
            return current
        with transport.searching(key):
            scenes = search(transport, query)
        selection = {'recipe': query, 'scenes': scenes, 'checked': time.time()}
        data = json.dumps(selection, allow_nan=False, separators=(',', ':')).encode()
        if len(data) > 12 * 1024 * 1024:
            raise Unavailable()
        publish(redis, lease, key, data, ttl if scenes else 3600)
        return dict(selection, recipe=region)


def selection_id(run_id, recipe):
    scope = {
        k: recipe[k] for k in ('region', 'year', 'month', 'layer', 'period', 'composite_mode', 'visparam')
    }
    if recipe['layer'] == 's2_harmonized':
        scope['tile'] = [recipe[k] for k in ('x', 'y', 'z')]
    if recipe.get('version') == ADAPTIVE:
        scope['version'] = ADAPTIVE
    return fingerprint([run_id, scope])


def _selection(redis, transport, recipe, historical, run_id, pins):
    region = {k: v for k, v in recipe.items() if k not in ('x', 'y', 'z')}
    if not run_id:
        return _manifest(redis, transport, region, historical)
    pin = selection_id(run_id, recipe)
    saved = pins.find_one({'_id': pin})
    if not saved:
        selection = _manifest(redis, transport, region, historical)
        saved = pins.find_one_and_update(
            {'_id': pin},
            {
                '$setOnInsert': {
                    'selection': json.dumps(selection),
                    'run': run_id,
                    'created': datetime.now(timezone.utc),
                }
            },
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
    while True:
        if saved.get('blocked'):
            raise SelectionChanged()
        frozen = json.loads(saved['selection'])
        if any(
            frozen['recipe'].get(field) != region.get(field)
            for field in ('version', 'collection', 'stac_mode', 'vis')
        ):
            raise SelectionChanged()
        if frozen['scenes'] or time.time() - frozen['checked'] < 3600:
            return frozen
        current = _manifest(redis, transport, frozen['recipe'], historical)
        update = {'blocked': True} if current['scenes'] else {'selection': json.dumps(current)}
        saved = pins.find_one_and_update(
            {'_id': pin, 'selection': saved['selection'], 'blocked': {'$ne': True}},
            {'$set': update},
            return_document=ReturnDocument.AFTER,
        ) or pins.find_one({'_id': pin})
        if saved is None:
            raise Unavailable()


def _object(cache, path, limit):
    try:
        obj = cache.s3.get_object(Bucket=cache.bucket, Key=path)
    except ClientError as exc:
        if exc.response.get('Error', {}).get('Code') in {'NoSuchKey', 'NotFound', '404'}:
            return None
        raise
    body = obj['Body']
    try:
        data = body.read(limit + 1)
    finally:
        body.close()
    if len(data) > limit:
        raise Unavailable()
    return data


def _index_path(key):
    identity = key.removeprefix('stac:png:')
    return f'stac/history/{identity[:2]}/{identity}.sha256'


def _entry(digest, expiry):
    return dict(expires=expiry, empty=False, digest=digest, path=f'stac/tiles/{digest[:2]}/{digest}.png')


def _read(cache, key):
    raw = cache.redis.get(key)
    if raw is None:
        return None
    entry = json.loads(raw)
    if entry['expires'] <= time.time():
        return None
    if entry.get('empty'):
        return Result(None, entry['expires'], True)
    return _image(cache, entry)


def _image(cache, entry):
    data = _object(cache, entry['path'], cache.max_tile_bytes)
    if data is None:
        return None
    if hashlib.sha256(data).hexdigest() != entry['digest']:
        raise Unavailable()
    return Result(data, entry['expires'], True)


def _archive(cache, key, lease, digest):
    # O índice local sobrevive à expiração do Valkey sem duplicar o PNG por cena ou campanha.
    lease.ensure_owned()
    cache.s3.put_object(Bucket=cache.bucket, Key=_index_path(key), Body=digest.encode(),
                        ContentType='text/plain')
    publish(cache.redis, lease, key, json.dumps(_entry(digest, ARCHIVED)), HOT_TTL)


def _restore(cache, key, lease):
    raw = _object(cache, _index_path(key), 64)
    if raw is None:
        return None
    if len(raw) != 64 or any(c not in b'0123456789abcdef' for c in raw):
        raise Unavailable()
    entry = _entry(raw.decode(), ARCHIVED)
    restored = _image(cache, entry)
    if restored:
        publish(cache.redis, lease, key, json.dumps(entry), HOT_TTL)
    return restored


def _write(cache, key, lease, data, ttl, archive=False):
    expiry = time.time() + ttl
    entry = {'expires': expiry, 'empty': data is None}
    if data is not None:
        if len(data) > cache.max_tile_bytes or validate_offline_image(data) != 'image/png':
            raise Unavailable()
        digest = hashlib.sha256(data).hexdigest()
        entry = _entry(digest, expiry)
        lease.ensure_owned()
        cache.s3.put_object(Bucket=cache.bucket, Key=entry['path'], Body=data, ContentType='image/png')
        if archive:
            _archive(cache, key, lease, digest)
            return Result(data, ARCHIVED)
    publish(cache.redis, lease, key, json.dumps(entry), ttl)
    return Result(data, expiry)


def select_region(redis, recipe, background, run_id=None, pins=None):
    historical = recipe['year'] < datetime.now(timezone.utc).year
    transport = CatalogCache(Transport(redis, background), redis)
    selected = _selection(redis, transport, recipe, historical, run_id, pins)
    return historical, transport, selected


def prepare_spectra(redis, recipe):
    if recipe['source'] != 'microsoft' or recipe['aws_fallback']:
        raise Unavailable()
    _, transport, selected = select_region(redis, recipe, True)
    if not selected['scenes']:
        return False
    frozen = dict(recipe, **selected['recipe'])
    scenes = for_tile(selected['scenes'], frozen)
    if not scenes:
        return False
    bands = Bands(redis, transport, resolve)
    return render(frozen, verified(transport, scenes, frozen), bands, spectral_only=True)


def generate(cache, recipe, background, run_id=None, pins=None):
    historical, transport, selected = select_region(cache.redis, recipe, background, run_id, pins)
    if not selected['scenes']:
        return Result(None, selected['checked'] + 3600, empty=True)
    frozen = dict(recipe, **selected['recipe'])
    scenes = for_tile(selected['scenes'], frozen)
    key = 'stac:png:' + fingerprint([frozen, scenes])
    archive = historical and 'stac_mode' in recipe and recipe['source'] == 'microsoft'
    previous = _read(cache, key)
    if previous and (not archive or previous.data is None or previous.expires_at == ARCHIVED):
        return previous
    with reserve(cache.redis, key) as lease:
        previous = _read(cache, key)
        if previous:
            if archive and previous.data is not None and previous.expires_at != ARCHIVED:
                _archive(cache, key, lease, hashlib.sha256(previous.data).hexdigest())
                return Result(previous.data, ARCHIVED, True)
            return previous
        if archive:
            restored = _restore(cache, key, lease)
            if restored:
                return restored
        bands = Bands(cache.redis, transport, resolve)
        try:
            data = render(frozen, verified(transport, scenes, frozen), bands)
        except NoData:
            return _write(cache, key, lease, None, 3600)
        return _write(cache, key, lease, data, (365 if historical else 30) * 86400, archive)


def check_coordinator(redis):
    info = redis.info()
    if (
        info.get('role') != 'master'
        or info.get('maxmemory_policy') != 'noeviction'
        or not info.get('aof_enabled')
        or info.get('aof_last_write_status') != 'ok'
    ):
        raise Unavailable()


def _schedule_key(campaign_id, params):
    return 'stac:scheduled:' + fingerprint([campaign_id, params])


def update_schedule(redis, campaign_id, params, task_id, delay=0):
    return redis.eval(
        """
        if tonumber(ARGV[2]) > 0 then
            redis.call('set', KEYS[1], ARGV[1], 'NX', 'EX', 900 + tonumber(ARGV[2]))
        end
        if redis.call('get', KEYS[1]) ~= ARGV[1] then return 0 end
        if tonumber(ARGV[2]) > 0 then
            return redis.call('expire', KEYS[1], 900 + tonumber(ARGV[2]))
        end
        return redis.call('del', KEYS[1])
    """,
        1,
        _schedule_key(campaign_id, params),
        task_id,
        delay,
    )


def _schedule(cache, campaign_id, params):
    from app.tasks.cache_operations import cache_warm_stac

    task_id = str(uuid.uuid4())
    if cache.redis.set(_schedule_key(campaign_id, params), task_id, nx=True, ex=900):
        try:
            cache_warm_stac.apply_async(
                args=(campaign_id, None, params), task_id=task_id, countdown=2, retry=False
            )
        except (KombuError, CeleryError, OSError, ValueError, RuntimeError, RedisError):
            update_schedule(cache.redis, campaign_id, params, task_id)
            raise Unavailable() from None


def _previous_tile(cache, recipe, lookup=None):
    region, bbox = tile_region(recipe['x'], recipe['y'], recipe['z'])
    old = dict(recipe, version='stac-best-v2', region=region, bbox=bbox)

    def cached(selected):
        if not selected:
            return None
        scenes = for_tile(selected['scenes'], old)
        result = _read(cache, 'stac:png:' + fingerprint([old, scenes]))
        return result if result and result.data else None

    current = _selection(cache.redis, None, old, old['year'] < datetime.now(timezone.utc).year, None, None)
    result = cached(current)
    if not result and lookup:
        # A seleção da campanha pode sobreviver ao manifesto regional de seis horas.
        return cached(lookup(old))
    return result


def serve(params, background=False, run_id=None, pins=None, campaign_id=None, previous_lookup=None, prepare=False):
    with stac_duration.labels('background' if background else 'interactive').time():
        try:
            if 'stac_mode' in params:
                endpoint = urlsplit(settings.get('S3_ENDPOINT', 'http://minio:9000') or '')
                host = (endpoint.hostname or '').rstrip('.')
                if not host or host.endswith(('amazonaws.com', 'amazonaws.com.cn', 'api.aws')):
                    raise Unavailable()
            with SyncTileCache(redis_url=settings.get('STAC_REDIS_URL')) as cache:
                check_coordinator(cache.redis)
                recipe = recipe_for(params)
                try:
                    result = generate(cache, recipe, background, run_id, pins)
                except Deferred as exc:
                    if background:
                        raise
                    if (campaign_id or prepare) and isinstance(exc, Prepare):
                        _schedule(cache, campaign_id, params)
                    if recipe.get('version') != ADAPTIVE:
                        raise
                    result = _previous_tile(cache, recipe, previous_lookup)
                    if not result:
                        raise
        except Missing as exc:
            raise Unavailable() from exc
    outcome = 'absent' if result.data is None else ('hit' if result.hit else 'generated')
    stac_results.labels(params['layer'], outcome).inc()
    return result
