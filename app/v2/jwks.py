import asyncio
import json
import logging
import re
from collections.abc import Callable

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey

from app.v2.config import OIDC_ISSUER

DISCOVERY_URL = f"{OIDC_ISSUER}/.well-known/openid-configuration"
JWKS_URL = f"{OIDC_ISSUER}/protocol/openid-connect/certs"
KEY_ID = re.compile(r"[A-Za-z0-9._~-]{1,128}")
MAX_DOCUMENT_BYTES = 128 * 1024
MAX_KEYS = 32
REFRESH_TIMEOUT = 4
CACHE_TTL = 300
# Com o Keycloak fora do ar, tokens ainda válidos seguem aceitos por mais este tempo.
STALE_GRACE = 300
REFRESH_COOLDOWN = 15

logger = logging.getLogger(__name__)


class KeyProviderUnavailable(Exception):
    pass


def _rsa_keys(document: dict) -> dict[str, RSAPublicKey]:
    entries = document.get("keys")
    if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_KEYS:
        raise ValueError
    keys = {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError
        if (
            entry.get("kty") != "RSA"
            or entry.get("alg", "RS256") != "RS256"
            or entry.get("use", "sig") != "sig"
            or "key_ops" in entry and entry["key_ops"] != ["verify"]
        ):
            continue
        kid, n, e = (entry.get(field) for field in ("kid", "n", "e"))
        if (
            not isinstance(kid, str) or not KEY_ID.fullmatch(kid) or kid in keys
            or not isinstance(n, str) or not re.fullmatch(r"[A-Za-z0-9_-]{342,683}", n)
            or not isinstance(e, str) or not re.fullmatch(r"[A-Za-z0-9_-]{2,6}", e)
            or "d" in entry
        ):
            raise ValueError
        key = jwt.PyJWK(entry, algorithm="RS256").key
        if not isinstance(key, RSAPublicKey) or not 2048 <= key.key_size <= 4096:
            raise ValueError
        keys[kid] = key
    if not keys:
        raise ValueError
    return keys


class InstitutionalKeys:
    def __init__(self, client: httpx.AsyncClient, monotonic: Callable[[], float]) -> None:
        self._client = client
        self._now = monotonic
        self._keys: dict[str, RSAPublicKey] = {}
        self._fresh_until = float("-inf")
        self._next_refresh = float("-inf")
        self._last_refresh_failed = False
        self._lock = asyncio.Lock()

    async def _document(self, url: str) -> dict:
        async with self._client.stream("GET", url, follow_redirects=False) as response:
            if response.status_code != 200 or response.headers.get("content-encoding", "identity") != "identity":
                raise ValueError
            length = response.headers.get("content-length")
            if length is not None and (not length.isascii() or not length.isdecimal() or int(length) > MAX_DOCUMENT_BYTES):
                raise ValueError
            body = bytearray()
            if response.is_stream_consumed:
                if len(response.content) > MAX_DOCUMENT_BYTES:
                    raise ValueError
                body.extend(response.content)
            else:
                async for chunk in response.aiter_raw():
                    if len(body) + len(chunk) > MAX_DOCUMENT_BYTES:
                        raise ValueError
                    body.extend(chunk)
            document = json.loads(body)
            if not isinstance(document, dict):
                raise ValueError
            return document

    async def _refresh(self) -> None:
        try:
            async with asyncio.timeout(REFRESH_TIMEOUT):
                discovery = await self._document(DISCOVERY_URL)
                if discovery.get("issuer") != OIDC_ISSUER or discovery.get("jwks_uri") != JWKS_URL:
                    raise ValueError
                keys = _rsa_keys(await self._document(JWKS_URL))
        except (httpx.HTTPError, TimeoutError, ValueError, TypeError, OverflowError, RecursionError, jwt.PyJWTError):
            self._last_refresh_failed = True
            logger.warning("Não foi possível atualizar as chaves de autenticação da API V2")
        else:
            self._keys = keys
            self._fresh_until = self._now() + CACHE_TTL
            self._last_refresh_failed = False

    async def get(self, kid: str) -> RSAPublicKey | None:
        now = self._now()
        if now < self._fresh_until and kid in self._keys:
            return self._keys[kid]
        async with self._lock:
            now = self._now()
            if now < self._fresh_until and kid in self._keys:
                return self._keys[kid]
            if now >= self._next_refresh:
                self._next_refresh = now + REFRESH_COOLDOWN
                await self._refresh()
            key = self._keys.get(kid)
            if self._now() >= self._fresh_until:
                if key is None or not self._last_refresh_failed or self._now() >= self._fresh_until + STALE_GRACE:
                    raise KeyProviderUnavailable()
                return key
            if key is None and self._last_refresh_failed:
                raise KeyProviderUnavailable()
            return key
