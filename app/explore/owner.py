"""Chamadas ao Earth Engine com a credencial recebida no pedido."""
from __future__ import annotations

import hashlib
import math
from typing import Any

import ee
import requests
from pydantic import BaseModel, ConfigDict, Field

from app.core.config import logger
from app.core.gee_admission import GoogleAdmissionError, google_request

_EE_BASE = "https://earthengine.googleapis.com/v1"
_VIS_KEYS = ("bands", "min", "max", "gamma", "palette", "opacity")
_TIMEOUT_SECONDS = 90
_BUSY_SECONDS = 2


class Credential(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    # Os padrões impedem que um valor mude o caminho ou os cabeçalhos do pedido ao Google.
    accessToken: str = Field(max_length=4096, pattern=r"^[\x21-\x7e]+$", repr=False)
    projectId: str = Field(pattern=r"^[a-z0-9][a-z0-9.:-]{0,61}[a-z0-9]$")


class OwnerFailure(Exception):
    def __init__(self, status: int, reason: str, retry_after: float | None = None):
        super().__init__(reason)
        self.status = status
        self.reason = reason
        self.retry_after = retry_after


def register_map(image, vis: dict, credential: Credential) -> str:
    """Registra o mapa no projeto de quem pede e devolve o endereço XYZ."""
    visualized = image.visualize(**{key: value for key, value in vis.items() if key in _VIS_KEYS})
    body = {"expression": ee.serializer.encode(visualized, for_cloud_api=True), "fileFormat": "AUTO_JPEG_PNG"}
    name = _post(credential, "maps", body, "map", "name")
    return f"{_EE_BASE}/{name}/tiles/{{z}}/{{x}}/{{y}}"


def register_thumbnail(expression, credential: Credential) -> str:
    """Registra no projeto de quem pede a miniatura da imagem já preparada e devolve de onde baixá-la."""
    body = {"expression": ee.serializer.encode(expression, for_cloud_api=True), "fileFormat": "PNG"}
    name = _post(credential, "thumbnails", body, "map", "name")
    return f"{_EE_BASE}/{name}:getPixels"


def compute(expression, credential: Credential) -> Any:
    body = {"expression": ee.serializer.encode(expression, for_cloud_api=True)}
    return _post(credential, "value:compute", body, "compute", "result")


def _post(credential: Credential, path: str, body: dict, operation: str, field: str) -> Any:
    """Único ponto de saída: não renova o token, não repete e não segue redirecionamento."""
    project = credential.projectId
    try:
        with google_request(project=project, operation=operation, own_quota=True) as lease:
            response = requests.post(
                f"{_EE_BASE}/projects/{project}/{path}",
                json=body,
                headers={"Authorization": f"Bearer {credential.accessToken}", "X-Goog-User-Project": project},
                timeout=_TIMEOUT_SECONDS,
                allow_redirects=False,
            )
            lease.response(response.status_code, response.headers.get("Retry-After"),
                           content=response.text[:16384] if response.status_code == 429 else None)
    except GoogleAdmissionError as exc:
        raise admission_failure(exc) from None
    except requests.exceptions.ConnectionError:
        raise _refused(project, 503, "service_busy", 0, _BUSY_SECONDS) from None
    except requests.exceptions.RequestException:
        raise _refused(project, 502, "computation_failed", 0) from None
    if response.status_code != 200:
        status, reason = _classify(response)
        raise _refused(project, status, reason, response.status_code, lease.retry_after or None)
    try:
        return response.json()[field]
    except (ValueError, KeyError, TypeError):
        raise _refused(project, 502, "computation_failed", 200) from None


def admission_failure(exc: GoogleAdmissionError) -> OwnerFailure:
    # Com cota própria, a pausa só existe depois de o Google recusar o projeto de quem pede.
    if exc.reason == "project_restricted":
        return OwnerFailure(429, "project_restricted", exc.retry_after)
    if exc.reason == "cooldown":
        return OwnerFailure(429, "quota_exceeded", exc.retry_after)
    return OwnerFailure(503, "service_busy", exc.retry_after)


def _classify(response) -> tuple[int, str]:
    message, reasons = "", set()
    try:
        error = response.json()["error"]
        message = str(error.get("message", ""))
        reasons = {detail.get("reason") for detail in error.get("details", [])}
    except (ValueError, KeyError, TypeError, AttributeError):
        pass
    status = response.status_code
    # O acesso emitido sem o escopo exigido se resolve com nova autorização, não no projeto.
    if status == 401 or "ACCESS_TOKEN_SCOPE_INSUFFICIENT" in reasons:
        return 409, "token_rejected"
    if "SERVICE_DISABLED" in reasons:
        return 422, "project_api_disabled"
    # O mesmo motivo chega com 400 quando o projeto não existe e com 403 quando falta permissão.
    if "USER_PROJECT_DENIED" in reasons and status == 400:
        return 422, "project_not_found"
    if "USER_PROJECT_DENIED" in reasons and status == 403:
        return 422, "project_permission_denied"
    if "not registered" in message:
        return 422, "project_not_registered"
    if status == 403:
        return 422, "project_permission_denied"
    if status == 429:
        return 429, "project_restricted" if "restricted mode" in message.lower() else "quota_exceeded"
    if "Image.load" in message and "not found" in message:
        return 404, "image_not_found"
    return 502, "computation_failed"


def _refused(project: str, status: int, reason: str, google_status: int,
             retry_after: float | None = None) -> OwnerFailure:
    logger.warning("Earth Engine recusou o pedido de exploração: status={} motivo={} projeto={}",
                   google_status, reason, hashlib.sha256(project.encode()).hexdigest()[:12])
    if retry_after is None and status == 429:
        retry_after = 1
    return OwnerFailure(status, reason, math.ceil(retry_after) if retry_after else None)
