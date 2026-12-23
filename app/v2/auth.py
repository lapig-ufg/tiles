import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Annotated

import jwt
from fastapi import Depends, HTTPException, Request

from app.v2.config import OIDC_AUDIENCE, OIDC_ISSUER, SERVICE_IDENTIFIER
from app.v2.jwks import KEY_ID, InstitutionalKeys, KeyProviderUnavailable

MAX_TOKEN_BYTES = 8192
# Diferença de relógio tolerada, em segundos, entre este servidor e o Keycloak.
CLOCK_SKEW = 30
BEARER = re.compile(rb"(?i:Bearer) ([A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)")
SCOPE = re.compile(r"[\x21\x23-\x5B\x5D-\x7E]+(?: [\x21\x23-\x5B\x5D-\x7E]+)*")
PRIVATE_HEADERS = {"Cache-Control": "no-store"}


class Operation(Enum):
    IMAGERY_READ = "imagery:read"
    CACHE_READ = "cache:read"
    CACHE_WRITE = "cache:write"


@dataclass(frozen=True, slots=True)
class ServicePrincipal:
    client_id: str
    subject: str
    scopes: frozenset[str]


def _unauthorized() -> HTTPException:
    return HTTPException(
        401, "Credencial inválida",
        headers={**PRIVATE_HEADERS, "WWW-Authenticate": "Bearer"},
    )


def _principal(claims: dict, service_accounts: Mapping[str, str]) -> ServicePrincipal:
    azp, subject = claims["azp"], claims["sub"]
    if (
        not isinstance(azp, str) or not SERVICE_IDENTIFIER.fullmatch(azp)
        or not isinstance(subject, str) or service_accounts.get(azp) != subject
    ):
        raise _unauthorized()

    audience = claims["aud"]
    if not isinstance(audience, str) and (
        not isinstance(audience, list)
        or not all(isinstance(value, str) and value for value in audience)
    ):
        raise _unauthorized()

    issued, expires = claims["iat"], claims["exp"]
    not_before = claims.get("nbf", issued)
    if (
        any(type(value) is not int or value < 0 for value in (issued, expires, not_before))
        or expires <= max(issued, not_before)
    ):
        raise _unauthorized()

    scope = claims.get("scope", "")
    if not isinstance(scope, str) or scope and not SCOPE.fullmatch(scope):
        raise HTTPException(403, "Escopo insuficiente", headers=PRIVATE_HEADERS)
    return ServicePrincipal(azp, subject, frozenset(scope.split()))


async def verified_claims(scope: Mapping, keys: InstitutionalKeys, audience: str | list[str]) -> dict:
    values = [value for name, value in scope["headers"] if name == b"authorization"]
    if len(values) != 1 or len(values[0]) > MAX_TOKEN_BYTES + len(b"Bearer "):
        raise _unauthorized()
    match = BEARER.fullmatch(values[0])
    if match is None:
        raise _unauthorized()
    token = match[1]
    try:
        header = jwt.get_unverified_header(token)
        kid = header.get("kid")
        if (
            header.get("alg") != "RS256"
            or not isinstance(kid, str) or not KEY_ID.fullmatch(kid)
            or {"jku", "x5u", "jwk", "x5c", "crit", "b64"} & header.keys()
        ):
            raise _unauthorized()

        key = await keys.get(kid)
        if key is None:
            raise _unauthorized()
        return jwt.decode(
            token, key,
            algorithms=["RS256"], audience=audience, issuer=OIDC_ISSUER, leeway=CLOCK_SKEW,
            options={"require": ["iss", "aud", "exp", "iat", "azp", "sub"]},
        )
    except (jwt.PyJWTError, ValueError, TypeError, OverflowError, RecursionError):
        raise _unauthorized() from None
    except KeyProviderUnavailable:
        raise HTTPException(503, "Autenticação indisponível", headers=PRIVATE_HEADERS) from None


async def authenticate(request: Request) -> ServicePrincipal:
    accounts = request.app.state.config.service_accounts
    if not accounts:
        raise _unauthorized()
    claims = await verified_claims(request.scope, request.app.state.oidc_keys, OIDC_AUDIENCE)
    return _principal(claims, accounts)


def require(operation: Operation):
    async def authorize(principal: Annotated[ServicePrincipal, Depends(authenticate)]) -> ServicePrincipal:
        if operation.value not in principal.scopes:
            raise HTTPException(403, "Escopo insuficiente", headers=PRIVATE_HEADERS)
        return principal

    return Depends(authorize)
