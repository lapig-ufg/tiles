"""O middleware de tempo mede, observa a métrica e não interfere na resposta."""
import pytest
from fastapi import FastAPI, WebSocket
from fastapi.responses import Response
from fastapi.testclient import TestClient


@pytest.fixture
def observed(monkeypatch):
    from app.middleware import timing

    calls = []
    monkeypatch.setattr(timing, "observe_request", lambda **kw: calls.append(kw))
    app = FastAPI()
    app.add_middleware(timing.TimingMiddleware)

    @app.get("/tile")
    def _tile():
        return Response(b"png", media_type="image/png", status_code=503,
                        headers={"X-Error-Reason": "ee_unavailable"})

    @app.websocket("/ws")
    async def _ws(ws: WebSocket):
        await ws.accept()
        await ws.send_text("ok")
        await ws.close()

    return TestClient(app), calls, timing


def test_mede_e_observa_status_e_motivo(observed):
    client, calls, _ = observed
    response = client.get("/tile")
    assert response.content == b"png"
    assert float(response.headers["x-response-time"]) >= 0
    assert len(calls) == 1
    assert calls[0]["path"] == "/tile"
    assert calls[0]["status_code"] == 503
    assert calls[0]["error_reason"] == "ee_unavailable"


def test_falha_na_metrica_nao_quebra_a_resposta(observed, monkeypatch):
    client, _, timing = observed

    def boom(**kwargs):
        raise RuntimeError("métrica indisponível")

    monkeypatch.setattr(timing, "observe_request", boom)
    assert client.get("/tile").status_code == 503


def test_websocket_passa_direto(observed):
    client, calls, _ = observed
    with client.websocket_connect("/ws") as ws:
        assert ws.receive_text() == "ok"
    assert calls == []
