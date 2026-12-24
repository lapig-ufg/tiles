"""
Tokens GEE efêmeros emitidos pelo tvi-api para operações de campanha
(spec tvi-api 2026-08-12 §8). O refresh token NUNCA chega aqui — apenas
access tokens de curta duração, renovados sob demanda pelo endpoint interno
POST /internal/gee/token, autenticado com o token de serviço do Keycloak.
"""
import threading
import time

import requests

from app.core.config import settings, logger
from app.core.stac_runtime import read_secret
from app.v2.config import OIDC_ISSUER

_RENEW_MARGIN_S = 300
# A troca de responsável, do modo da campanha ou a saída de um administrador não revoga o token no
# Google: sem um teto, o tiles seguiria gastando a cota antiga até o vencimento.
_MAX_AGE_S = 300
# A tvi-api responde 503 também nestes casos, que só mudam com ação de uma pessoa.
_PERMANENT_CODES = {"gee.campaign_unlinked", "gee.not_configured"}
_cache: dict = {}
_lock = threading.Lock()
_SERVICE_MARGIN_S = 30
_service: dict = {}


class TviTokenDenied(Exception):
    """tvi-api negou a credencial (conta revogada/campanha desvinculada) — não retentar."""

    def __init__(self, status: int, detail: str):
        super().__init__(f"tvi-api negou token GEE ({status}): {detail}")
        self.status = status
        self.detail = detail


def _service_token() -> str:
    with _lock:
        if _service and _service["expires_at"] - time.time() > _SERVICE_MARGIN_S:
            return _service["value"]
    resp = requests.post(
        f"{OIDC_ISSUER}/protocol/openid-connect/token",
        data={
            "grant_type": "client_credentials",
            "client_id": settings.TILES_KEYCLOAK_CLIENT_ID,
            "client_secret": read_secret("TILES_KEYCLOAK_CLIENT_SECRET"),
        },
        timeout=10,
        allow_redirects=False,
    )
    resp.raise_for_status()
    data = resp.json()
    with _lock:
        _service.update(value=data["access_token"], expires_at=time.time() + data["expires_in"])
    return data["access_token"]


def _post(campaign_id: str, renew: bool = False):
    return requests.post(
        f"{settings.TVI_API_URL}/api/v1/internal/gee/token",
        json={"campaignId": campaign_id, "renew": True} if renew else {"campaignId": campaign_id},
        headers={"Authorization": f"Bearer {_service_token()}"},
        timeout=15,
        allow_redirects=False,
    )


def _permanent(resp) -> bool:
    if resp.status_code in (400, 403, 404, 409, 422):
        return True
    try:
        return resp.status_code == 503 and resp.json().get("code") in _PERMANENT_CODES
    except (ValueError, AttributeError):
        return False


def get_campaign_token(campaign_id: str, *, renew: bool = False) -> dict:
    """Access token GEE da campanha, reaproveitado por até 5 min.

    ``renew`` descarta o token que o Earth Engine recusou. Retorna
    ``{"access_token", "project_id", "expires_at"}`` (epoch em ms). Recusas de
    negócio viram :class:`TviTokenDenied` (não retentável); rede e demais 5xx
    sobem como exceção normal (retentável).
    """
    with _lock:
        entry = None if renew else _cache.get(campaign_id)
        if (entry and entry["expires_at"] / 1000 - time.time() > _RENEW_MARGIN_S
                and time.monotonic() - entry["fetched_at"] < _MAX_AGE_S):
            return entry
        _cache.pop(campaign_id, None)

    resp = _post(campaign_id, renew)
    if _permanent(resp):
        raise TviTokenDenied(resp.status_code, resp.text)
    resp.raise_for_status()
    data = resp.json()
    entry = {
        "access_token": data["accessToken"],
        "project_id": data["projectId"],
        "expires_at": data["expiresAt"],
        "fetched_at": time.monotonic(),
    }
    with _lock:
        _cache[campaign_id] = entry
    logger.info(f"Token GEE renovado para campanha {campaign_id} (modo {data.get('mode')})")
    return entry


def clear_cache() -> None:
    with _lock:
        _cache.clear()
        _service.clear()
