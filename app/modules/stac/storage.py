import json
import re
import secrets
from contextlib import contextmanager
from urllib.parse import urlsplit

import numpy as np

from app.cache.campaign_manifest import fingerprint
from app.cache.errors import TileLockUnavailable
from app.cache.sync_lock import sync_tile_lock
from app.core.config import settings
from app.modules.bdc.transport import RangeBridge

from .catalog import AZURE, surface_assets
from .errors import Deferred, Missing, Prepare, Unavailable

# A última verificação e a publicação precisam ocorrer na mesma operação.
_PUBLISH = """
if redis.call('get', KEYS[1]) ~= ARGV[1] then return 0 end
redis.call('set', KEYS[2], ARGV[2], 'EX', ARGV[3])
return 1
"""


def publish(redis, lease, key, data, ttl):
    lease.ensure_owned()
    if not redis.eval(_PUBLISH, 2, lease.lock.name, key, lease.lock.local.token, data, ttl):
        raise TileLockUnavailable('Concessão STAC expirada')


@contextmanager
def reserve(redis, key):
    try:
        with sync_tile_lock(redis, key, wait_timeout=2) as lease:
            yield lease
    except TileLockUnavailable as exc:
        raise Deferred(3) from exc


def remember(redis, key, ttl, load):
    data = redis.get(key)
    if data is None:
        with reserve(redis, key) as lease:
            data = redis.get(key)
            if data is None:
                data = json.dumps(load(), allow_nan=False, separators=(',', ':')).encode()
                if len(data) > 12 * 1024 * 1024:
                    raise Unavailable()
                publish(redis, lease, key, data, ttl)
    return json.loads(data)


class CatalogCache:
    def __init__(self, transport, redis):
        self.transport = transport
        self.redis = redis
        self.pages = []
        self.query = None

    @contextmanager
    def searching(self, manifest):
        key = 'stac:search:' + manifest
        self.query = self.redis.getex(key, ex=86400)
        if self.query is None:
            self.query = secrets.token_hex(16).encode()
            self.redis.set(key, self.query, ex=86400)
        self.pages = []
        yield
        self.redis.eval(
            """
            if redis.call('get', KEYS[1]) == ARGV[1] then
                return redis.call('unlink', unpack(KEYS))
            end
            return 0
        """,
            1 + len(self.pages),
            key,
            *self.pages,
            self.query,
        )
        self.query = None

    def signed_metadata(self, url, sign):
        return self.json(url, sign=sign)

    def _landsat_metadata(self, url, key, sign):
        """A Planetary Computer guarda parte das cenas de 2021 a 2023 só com o MTL.xml, e outras nem isso.

        Cada ausência fica registrada: a cota interrompe o preparo entre um pedido e outro, e a
        tentativa seguinte precisa partir do ponto em que a anterior parou para avançar.
        """
        for extension in ('json', 'xml'):
            absent = f'{key}:{extension}'
            if self.redis.exists(absent):
                continue
            address = f"{url.removesuffix('json')}{extension}"
            try:
                return self.transport.json(sign(self, address) if sign else address)
            except Missing:
                if not url.startswith(AZURE):
                    raise
                self.redis.set(absent, 1, ex=86400)
        raise Missing()

    def json(self, url, params=None, headers=None, *, sign=None):
        target = urlsplit(url)
        if target.path.endswith('_MTL.json') and target.hostname in {
            'landsateuwest.blob.core.windows.net',
            'usgs-landsat.s3.us-west-2.amazonaws.com',
        }:
            key = 'stac:mtl:' + fingerprint([target.hostname, target.path])

            def product_id():
                metadata = self._landsat_metadata(url, key, sign)
                return metadata['LANDSAT_METADATA_FILE']['PRODUCT_CONTENTS']['LANDSAT_PRODUCT_ID']

            product = remember(self.redis, key, 86400, product_id)
            return {'LANDSAT_METADATA_FILE': {'PRODUCT_CONTENTS': {'LANDSAT_PRODUCT_ID': product}}}
        if sign:
            return self.transport.json(sign(self, url))
        if (
            headers
            or target.query
            or '/sas/' in target.path
            or target.hostname
            not in {
                'earth-search.aws.element84.com',
                'stac.dataspace.copernicus.eu',
                'planetarycomputer.microsoft.com',
            }
        ):
            return self.transport.json(url, params=params, headers=headers)
        key = 'stac:page:' + fingerprint([self.query.decode() if self.query else None, url, params])
        if self.query:
            self.pages.append(key)
            data = self.redis.getex(key, ex=86400)
            if data is not None:
                return json.loads(data)

        def load():
            page = self.transport.json(url, params=params)
            if re.search(r'(?i)(?:[?&](?:sig|token|x-amz-signature)=|bearer )', json.dumps(page)):
                raise Unavailable()
            return page

        return remember(self.redis, key, 86400 if self.query else 900, load)

    def __getattr__(self, name):
        return getattr(self.transport, name)


_BLOCK = 1024 * 1024
# O índice admite no máximo um bloco de 1 MiB por posição, inclusive entre réplicas.
_STORE_BLOCK = """
if redis.call('get', KEYS[1]) ~= ARGV[1] then return 0 end
redis.call('set', KEYS[2], ARGV[2], 'EX', 86400)
redis.call('zadd', KEYS[3], ARGV[3], KEYS[2])
local excess = redis.call('zcard', KEYS[3]) - tonumber(ARGV[4])
if excess > 0 then
    local old = redis.call('zrange', KEYS[3], 0, excess-1)
    for _, key in ipairs(old) do
        redis.call('del', key)
        redis.call('zrem', KEYS[3], key)
    end
end
return 1
"""


class Bands:
    def __init__(self, redis, transport, resolve):
        self.redis = redis
        self.transport = transport
        self.resolve = resolve
        self.fetched = 0
        self.limit = int(settings.get('STAC_BLOCK_CACHE_MIB', 128))
        if not 1 <= self.limit <= 4096:
            raise Unavailable()

    def block(self, identity, url, etag, start, end):
        key = 'stac:block:' + fingerprint([identity, etag, start, end])

        def load():
            length = end - start + 1
            if not self.transport.background and self.fetched + length > 8 * _BLOCK:
                raise Prepare(2)
            self.fetched += length
            data = self.transport.read(url(), start, end, etag=etag)
            if len(data) != length:
                raise Unavailable()
            return data

        return self.cached(key, 'stac:blocks', self.limit, load)

    def cached(self, key, index, limit, load):
        data = self.redis.get(key)
        if data is None:
            with reserve(self.redis, key) as lease:
                data = self.redis.get(key)
                if data is None:
                    data = load()
                    if not self.redis.eval(
                        _STORE_BLOCK,
                        3,
                        lease.lock.name,
                        key,
                        index,
                        lease.lock.local.token,
                        data,
                        self.timestamp(),
                        limit,
                    ):
                        raise Deferred()
        else:
            self.redis.zadd(index, {key: self.timestamp()}, xx=True)
        return data

    def timestamp(self):
        seconds, micros = self.redis.time()
        return seconds * 1000000 + micros

    def project(self, scene, band, recipe, read):
        surface = recipe.get('collection') == 'sentinel-2-l2a'
        # Uma retomada não deve decodificar novamente as bandas já reprojetadas.
        key = 'stac:projected:' + fingerprint(
            [
                recipe['version'],
                scene['revision'],
                ['sentinel-2-l2a', band] if surface else scene['assets'][band],
                recipe['x'],
                recipe['y'],
                recipe['z'],
            ]
        )

        def load():
            selected = surface_assets(self.transport, scene, recipe['bands']) if surface else scene
            with self.open(selected, band) as source:
                tile = read(source, recipe)
                return tile.data.astype('<u2').tobytes() + np.packbits(np.ma.getmaskarray(tile)).tobytes()

        data = self.cached(key, 'stac:projections', self.limit * 2, load)
        values = np.frombuffer(data, dtype='<u2', count=65536).reshape(256, 256)
        mask = np.unpackbits(np.frombuffer(data, dtype='uint8', offset=131072)).reshape(256, 256)
        return np.ma.array(values, mask=mask)

    @contextmanager
    def open(self, scene, band):
        asset = scene['assets'][band]
        identity = fingerprint([asset, scene['revision'], band])

        def url():
            return self.resolve(self.transport, scene, band)

        size, etag = remember(self.redis, 'stac:head:' + identity, 21600, lambda: self.transport.head(url()))
        if not etag or not 0 < size <= 1024**3:
            raise Unavailable()
        touched = set()

        def fetch(start, end):
            touched.add(start)
            if len(touched) > self.limit:
                raise Unavailable()
            return self.block(identity, url, etag, start, end)

        reader = RangeReader(size, fetch)
        with RangeBridge(reader) as bridge:
            path = '/' + secrets.token_hex(24) + ('.jp2' if asset.lower().endswith('.jp2') else '.tif')
            bridge.urls[path] = identity
            try:
                yield f'http://127.0.0.1:{bridge.server.server_port}{path}'
            finally:
                if bridge.failures:
                    raise bridge.failures[0]


class RangeReader:
    def __init__(self, size, fetch):
        self.size = size
        self.fetch = fetch

    def request(self, url, method, byte_range):
        headers = {'Accept-Ranges': 'bytes', 'Content-Length': str(self.size)}
        if method == 'HEAD':
            return {'status': 200, 'headers': headers}, b''
        match = re.fullmatch(r'bytes=(\d+)-(\d*)', byte_range or '')
        if not match:
            raise Unavailable()
        start = int(match[1])
        end = min(int(match[2] or self.size), self.size - 1)
        if not 0 <= start <= end or end - start >= 8 * _BLOCK:
            raise Unavailable()
        pieces = []
        for offset in range(start // _BLOCK * _BLOCK, end + 1, _BLOCK):
            data = self.fetch(offset, min(self.size, offset + _BLOCK) - 1)
            pieces.append(data[max(0, start - offset) : end + 1 - offset])
        headers.update(
            {'Content-Length': str(end - start + 1), 'Content-Range': f'bytes {start}-{end}/{self.size}'}
        )
        return {'status': 206, 'headers': headers}, b''.join(pieces)
