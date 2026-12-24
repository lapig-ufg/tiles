"""Cliente de tokens GEE efêmeros do tvi-api (spec tvi-api 2026-08-12 §8)."""
import time

import pytest

from app.core import tvi_token
from app.core.tvi_token import TviTokenDenied, get_campaign_token


class FakeResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload
        self.text = str(payload)

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


def _ok(expires_in_ms):
    return FakeResponse(200, {
        "accessToken": "at-1",
        "projectId": "proj-1",
        "expiresAt": int(time.time() * 1000) + expires_in_ms,
        "mode": "OWNER",
    })


def test_token_cacheado_ate_5min_do_vencimento(monkeypatch):
    tvi_token.clear_cache()
    calls = []
    monkeypatch.setattr(tvi_token, "_post", lambda cid, renew: calls.append(cid) or _ok(3_600_000))
    first = get_campaign_token("c1")
    second = get_campaign_token("c1")
    assert first["access_token"] == "at-1" and second is not None
    assert calls == ["c1"]  # segunda chamada veio do cache


def test_token_perto_de_expirar_renova(monkeypatch):
    tvi_token.clear_cache()
    calls = []
    monkeypatch.setattr(tvi_token, "_post", lambda cid, renew: calls.append(cid) or _ok(60_000))
    get_campaign_token("c1")
    get_campaign_token("c1")
    assert calls == ["c1", "c1"]  # 60 s restantes < 5 min -> renova


def test_409_vira_excecao_nao_retentavel(monkeypatch):
    tvi_token.clear_cache()
    monkeypatch.setattr(
        tvi_token, "_post",
        lambda cid, renew: FakeResponse(409, {"code": "gee.campaign_unlinked"}),
    )
    with pytest.raises(TviTokenDenied):
        get_campaign_token("c1")


def test_erro_5xx_sobe_como_excecao_retentavel(monkeypatch):
    tvi_token.clear_cache()
    monkeypatch.setattr(tvi_token, "_post", lambda cid, renew: FakeResponse(500, {}))
    with pytest.raises(RuntimeError):
        get_campaign_token("c1")


def test_chamada_usa_token_de_servico_do_keycloak(monkeypatch):
    tvi_token.clear_cache()
    calls = []

    def post(url, **kwargs):
        calls.append((url, kwargs))
        if url.endswith("/openid-connect/token"):
            return FakeResponse(200, {"access_token": "kc-1", "expires_in": 300})
        return _ok(60_000)

    monkeypatch.setattr(tvi_token, "read_secret", lambda name: "s" * 40)
    monkeypatch.setattr(tvi_token.requests, "post", post)
    get_campaign_token("c1")
    get_campaign_token("c1")
    issued, first, second = calls
    assert issued[1]["data"]["grant_type"] == "client_credentials"
    assert first[1]["headers"] == second[1]["headers"] == {"Authorization": "Bearer kc-1"}
    assert not first[1]["allow_redirects"]


@pytest.mark.parametrize("code", ["gee.campaign_unlinked", "gee.not_configured"])
def test_503_de_configuracao_da_api_nao_e_retentado(monkeypatch, code):
    tvi_token.clear_cache()
    monkeypatch.setattr(tvi_token, "_post", lambda cid, renew: FakeResponse(503, {"code": code}))
    with pytest.raises(TviTokenDenied):
        get_campaign_token("c1")


def test_token_longo_e_reconsultado_apos_5_min(monkeypatch):
    tvi_token.clear_cache()
    calls, clock = [], [1000.0]
    monkeypatch.setattr(tvi_token.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(tvi_token, "_post", lambda cid, renew: calls.append(renew) or _ok(3_600_000))
    get_campaign_token("c1")
    clock[0] += 299
    get_campaign_token("c1")
    assert calls == [False]
    clock[0] += 2
    get_campaign_token("c1")
    get_campaign_token("c1", renew=True)
    assert calls == [False, False, True]
