import json
import logging
import math
import os
import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http.client import HTTPException, HTTPSConnection
from socket import SHUT_RDWR
from threading import Timer
from urllib.parse import urlencode, urlsplit

from botocore.auth import S3SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials
from botocore.exceptions import BotoCoreError

from app.cache.metrics import stac_received, stac_requests

from .admission import MIB, Lease, Spacing
from .errors import Deferred, Missing, Unavailable

logger = logging.getLogger(__name__)

_ROUTES = {
    'earth-search.aws.element84.com': ('earth', r'/v1/search/?', None),
    'planetarycomputer.microsoft.com': (
        'microsoft',
        (
            r'/api/(?:sas/v1/token/(?:landsateuwest/landsat-c2|sentinel2l2a01/sentinel2-l2)'
            r'|stac/v1/collections/sentinel-2-l2a/items/[A-Z0-9_]+)'
        ),
        None,
    ),
    'sentinel2l2a01.blob.core.windows.net': ('microsoft', r'/sentinel2-l2/.+\.tif', None),
    'landsateuwest.blob.core.windows.net': ('microsoft', r'/landsat-c2/level-2/standard/.+', None),
    'stac.dataspace.copernicus.eu': ('cdse', r'/v1/collections/sentinel-2-l1c/items/[^/]+', None),
    'eodata.dataspace.copernicus.eu': ('cdse', r'/eodata/Sentinel-2/MSI/L1C/.+', 'default'),
    'usgs-landsat.s3.us-west-2.amazonaws.com': ('aws', r'/collection02/level-2/standard/.+', 'us-west-2'),
    'sentinel-s2-l1c.s3.eu-central-1.amazonaws.com': ('aws', r'/tiles/.+', 'eu-central-1'),
}


def _route(url):
    if not isinstance(url, str) or len(url) > 16384 or re.search(r'[^!-~]', url):
        raise Unavailable()
    parsed = urlsplit(url)
    origin, pattern, region = _ROUTES[parsed.netloc]
    if os.getenv('STAC_INTERNAL_ONLY') == '1' and origin not in ('earth', 'microsoft'):
        raise Unavailable()
    if (
        parsed.scheme != 'https'
        or parsed.fragment
        or not re.fullmatch(pattern, parsed.path)
        or not re.fullmatch(r'[/a-zA-Z0-9._+~-]+', parsed.path)
        or any(part in ('.', '..') for part in parsed.path.split('/'))
        or (region and parsed.query)
    ):
        raise Unavailable()
    return parsed, origin, region


def _headers(method, url, headers, origin, region):
    result = {'Accept-Encoding': 'identity'}
    for key, value in (headers or {}).items():
        if key.lower() not in ('accept', 'user-agent', 'if-match', 'range') or re.search(r'[\r\n]', value):
            raise Unavailable()
        result[key] = value
    if not region:
        return result
    prefix = 'STAC_' + origin.upper()
    access = os.environ[prefix + '_ACCESS_KEY_ID']
    secret = os.environ[prefix + '_SECRET_ACCESS_KEY']
    if not access or not secret:
        raise Unavailable()
    credentials = Credentials(access, secret, os.getenv(prefix + '_SESSION_TOKEN'))
    if origin == 'aws':
        result['x-amz-request-payer'] = 'requester'
    if origin == 'cdse':
        # O boto3 deixa a negociação de compressão a cargo do transporte HTTP.
        result.pop('Accept-Encoding')
    request = AWSRequest(method=method, url=url, headers=result)
    S3SigV4Auth(credentials, 's3', region).add_auth(request)
    return {**request.headers, 'Accept-Encoding': 'identity'}


def _retry_after(value):
    if not value:
        return 0
    try:
        if value.isdecimal():
            return int(value)
        return max(0, math.ceil((parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()))
    except (ValueError, TypeError, OverflowError):
        return 0


def _interrupt(sock):
    try:
        sock.shutdown(SHUT_RDWR)
    except OSError:
        pass


class CdseError(Unavailable):
    def __init__(self, status, code):
        super().__init__()
        self.status = status
        self.code = code


def _landsat_metadata(data):
    # O produto entregue é o primeiro identificador; os demais descrevem o processamento de origem.
    product = re.search(rb'<LANDSAT_PRODUCT_ID>([A-Z0-9_]+)</LANDSAT_PRODUCT_ID>', data)
    return {'LANDSAT_METADATA_FILE': {'PRODUCT_CONTENTS': {'LANDSAT_PRODUCT_ID': product[1].decode()}}}


def _receive(response, lease, method, interval, etag, limit, deadline, decode=None):
    status, headers = response.status, response.headers
    if status in (429, 503):
        lease.pause(_retry_after(headers.get('Retry-After')))
    if status in (401, 403):
        lease.forbid()
        raise Unavailable()
    if status == 404:
        lease.success()
        raise Missing()
    if status != (206 if interval else 200) or headers.get('Content-Encoding', 'identity') != 'identity':
        raise Unavailable()
    length = int(headers['Content-Length']) if 'Content-Length' in headers else None
    revision = headers.get('ETag')
    if method == 'HEAD':
        if not length or length < 0 or not revision or revision.startswith('W/'):
            raise Unavailable()
        return length, revision
    if interval:
        start, end = interval
        match = re.fullmatch(r'bytes (\d+)-(\d+)/(\d+)', headers.get('Content-Range', ''))
        if not match or (etag is not None and etag != revision):
            raise Unavailable()
        first, last, total = map(int, match.groups())
        if first != start or last != min(end, total - 1) or first > last:
            raise Unavailable()
        limit = last - first + 1
        if length is not None and length != limit:
            raise Unavailable()
    if length is not None and not 0 <= length <= limit:
        raise Unavailable()
    data = bytearray()
    renew_at = time.monotonic()
    deadline = min(renew_at + 15, deadline)
    while len(data) < limit:
        now = time.monotonic()
        if now > deadline:
            raise Unavailable()
        if now >= renew_at:
            lease.renew()
            renew_at = now + 5
        chunk = response.read1(min(65536, limit - len(data)))
        if not chunk:
            break
        stac_received.labels(lease.origin, lease.traffic).inc(len(chunk))
        data.extend(chunk)
    if (
        (interval and len(data) != limit)
        or (length is not None and len(data) != length)
        or (length is None and not interval and len(data) == limit)
    ):
        raise Unavailable()
    return bytes(data) if interval else (decode or json.loads)(data)


class Transport:
    def __init__(self, redis, background):
        self.redis = redis
        self.background = background
        self.deadline = math.inf if background else time.monotonic() + 18

    def _remaining(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise Deferred(1)
        return remaining

    def json(self, url, params=None, headers=None):
        if params:
            url += ('&' if '?' in url else '?') + urlencode(params, doseq=True)
        limit = (
            16 * 1024
            if url.startswith('https://planetarycomputer.microsoft.com/api/sas/v1/token/')
            else MIB // 2
        )
        decode = _landsat_metadata if urlsplit(url).path.endswith('_MTL.xml') else None
        return self._request('GET', url, headers, limit, decode=decode)

    def head(self, url, headers=None):
        if _route(url)[1:] == ('cdse', 'default'):
            return self._request(
                'GET', url, dict(headers or {}, Range='bytes=0-0'), 4096, (0, 0), metadata=True
            )
        return self._request('HEAD', url, headers, 0)

    def read(self, url, start, end, headers=None, etag=None):
        if type(start) is not int or type(end) is not int or not 0 <= start <= end < start + MIB:
            raise Unavailable()
        headers = dict(headers or {}, Range=f'bytes={start}-{end}')
        if etag is not None:
            headers['If-Match'] = etag
        return self._request('GET', url, headers, end - start + 1, (start, end), etag)

    def check_cdse(self, url):
        if _route(url)[1:] != ('cdse', 'default'):
            raise Unavailable()
        return self._request('GET', url, {'Range': 'bytes=0-0'}, 4096, (0, 0), check_cdse=True, metadata=True)

    def _request(
        self, method, url, headers, size, interval=None, etag=None, *,
        check_cdse=False, metadata=False, decode=None,
    ):
        try:
            parsed, origin, region = _route(url)
            target = parsed.path + ('?' + parsed.query if parsed.query else '')
            lease = Lease(self.redis, origin, self.background, size, check_cdse=check_cdse)
            signed = _headers(method, url, headers, origin, region)
            while True:
                self._remaining()
                try:
                    with lease:
                        conn = HTTPSConnection(parsed.netloc, timeout=min(5, self._remaining()))
                        timer = None
                        started = time.monotonic()
                        status = 0
                        try:
                            conn.connect()
                            lease.renew()
                            timer = Timer(min(20, self._remaining()), _interrupt, args=(conn.sock,))
                            timer.daemon = True
                            timer.start()
                            conn.request(method, target, headers=signed)
                            response = conn.getresponse()
                            status = response.status
                            try:
                                if metadata and 400 <= status < 500 and status != 429:
                                    if status in (401, 403):
                                        lease.forbid()
                                    body = response.read1(size)
                                    stac_received.labels(origin, lease.traffic).inc(len(body))
                                    match = re.search(rb'<Code>([A-Za-z]+)</Code>', body)
                                    code = match[1].decode() if match else ''
                                    if code not in {
                                        'SignatureDoesNotMatch',
                                        'InvalidAccessKeyId',
                                        'RequestTimeTooSkewed',
                                        'AccessDenied',
                                        'ExpiredToken',
                                        'NoSuchKey',
                                        'InvalidToken',
                                        'AuthorizationHeaderMalformed',
                                        'InvalidSecurity',
                                    }:
                                        code = 'Unknown'
                                    raise CdseError(status, code)
                                result = _receive(
                                    response, lease, method, interval, etag, size, self.deadline, decode
                                )
                                if metadata:
                                    revision = response.headers.get('ETag')
                                    total = int(response.headers['Content-Range'].split('/')[-1])
                                    if not revision or revision.startswith('W/') or total <= 0:
                                        raise Unavailable()
                                    result = total, revision
                            finally:
                                response.close()
                            self._remaining()
                            lease.success()
                            return result
                        finally:
                            if timer is not None:
                                timer.cancel()
                            conn.close()
                            stac_requests.labels(origin, lease.traffic, str(status)).inc()
                            logger.info(
                                'stac origin=%s background=%s reserved_bytes=%s status=%s duration_ms=%d',
                                origin,
                                self.background,
                                size,
                                status,
                                (time.monotonic() - started) * 1000,
                            )
                except Spacing as exc:
                    if self.background or exc.seconds > 4 or exc.seconds >= self._remaining():
                        raise
                    logger.info(
                        'stac origin=%s background=%s wait_ms=%d', origin, self.background, exc.seconds * 1000
                    )
                    time.sleep(exc.seconds)
        except (Missing, Unavailable):
            raise
        except (BotoCoreError, HTTPException, KeyError, ValueError, TypeError, OSError, OverflowError):
            raise Unavailable() from None
