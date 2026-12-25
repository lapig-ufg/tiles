"""Google, coordenação da admissão e registro de log simulados."""
import json
from contextlib import contextmanager

import fakeredis

from app.core import gee_admission
from app.core.config import logger

TOKEN = "ya29.token-de-quem-explora"
PROJECT = "projeto-da-pessoa"


def credential(token=TOKEN, project=PROJECT):
    return {"accessToken": token, "projectId": project}


def google_error(code, message, status, reason=None):
    error = {"code": code, "message": message, "status": status}
    if reason:
        error["details"] = [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": reason,
                             "domain": "googleapis.com"}]
    return {"error": error}


class Response:
    def __init__(self, status, body, headers=None):
        self.status_code = status
        self.text = body if isinstance(body, str) else json.dumps(body)
        self.headers = headers or {}

    def json(self):
        return json.loads(self.text)


def coordinator(monkeypatch, **limits):
    client = fakeredis.FakeRedis(server=fakeredis.FakeServer(), decode_responses=True)
    values = {"wait_seconds": 0, **limits}
    controller = gee_admission.RedisAdmission(client, gee_admission.AdmissionLimits(**values))
    monkeypatch.setattr(gee_admission, "get_admission_controller", lambda: controller)
    return controller


@contextmanager
def captured_log():
    """Linhas com rastro e variáveis locais, como o registro de produção as escreveria."""
    lines = []
    sink = logger.add(lines.append, level=0, backtrace=True, diagnose=True)
    try:
        yield lines
    finally:
        logger.remove(sink)


class Visualized:
    """Imagem já montada: só o que o registro do mapa usa dela."""

    def __init__(self):
        self.vis = None

    def visualize(self, **vis):
        self.vis = vis
        return self
