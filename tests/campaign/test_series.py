import pytest

from app.modules.timeseries_data import parse_smoothing_method, series_response
from tests.campaign.conftest import CALLERS, post
from tests.explore.fakes import PROJECT, TOKEN, Response, captured_log, google_error

SERIES = {"sensor": "sentinel2", "index": "ndvi", "lat": -16.5, "lon": -49.5}
TIMES = [1672531200000, 1672617600000]
ROWS = {"indice": [["time", "NDVI"], [TIMES[0], 0.5], [TIMES[1], 0.7]],
        "chuva": [["time", "precipitation"], [TIMES[0], 3.0]]}


@pytest.fixture
def expressions(monkeypatch):
    from app.api import campaign

    seen = []
    monkeypatch.setattr(campaign, "series_expressions", lambda *args: seen.append(args) or ("indice", "chuva"))
    return seen


def answers(google):
    google.answers.extend([Response(200, {"result": ROWS["indice"]}), Response(200, {"result": ROWS["chuva"]})])


def test_serie_sai_pela_credencial_recebida(google, expressions, sem_plataforma):
    answers(google)
    response = post("series", {**SERIES, "method": "raw"})
    assert response.status_code == 200, response.text
    by_expression = {options["json"]["expression"]["expressao"]: url for url, options in google.calls}
    assert set(by_expression) == {"indice", "chuva"}
    for url, options in google.calls:
        assert url == f"https://earthengine.googleapis.com/v1/projects/{PROJECT}/value:compute"
        assert options["headers"] == {"Authorization": f"Bearer {TOKEN}", "X-Goog-User-Project": PROJECT}
    assert google.orcamento.taken and not google.orcamento.shared


def test_serie_tem_o_formato_da_rota_atual(google, expressions, monkeypatch):
    from app.explore import owner

    monkeypatch.setattr(owner, "compute", lambda expression, who: ROWS[expression])
    response = post("series", {**SERIES, "method": "raw"})
    assert response.status_code == 200, response.text
    assert response.json() == series_response("sentinel2", "ndvi", ROWS["indice"], ROWS["chuva"],
                                              parse_smoothing_method("raw"))
    assert expressions[0][:5] == ("sentinel2", "ndvi", -49.5, -16.5, "2017-03-28")


def test_fim_do_periodo_nao_ganha_um_dia(google, expressions):
    answers(google)
    assert post("series", {**SERIES, "data_inicio": "2023-01-01", "data_fim": "2024-12-31"}).status_code == 200
    assert expressions[0][4:] == ("2023-01-01", "2024-12-31")


@pytest.mark.parametrize("status, body, expected, reason", [
    (401, google_error(401, "Invalid credentials", "UNAUTHENTICATED"), 409, "token_rejected"),
    (403, google_error(403, "disabled", "PERMISSION_DENIED", "SERVICE_DISABLED"), 422, "project_api_disabled"),
    (400, google_error(400, "denied", "INVALID_ARGUMENT", "USER_PROJECT_DENIED"), 422, "project_not_found"),
    (403, google_error(403, "denied", "PERMISSION_DENIED", "USER_PROJECT_DENIED"), 422,
     "project_permission_denied"),
    (403, google_error(403, "Project is not registered to use Earth Engine", "PERMISSION_DENIED"), 422,
     "project_not_registered"),
    (429, google_error(429, "The project is in restricted mode", "RESOURCE_EXHAUSTED"), 429,
     "project_restricted"),
    (429, google_error(429, "Quota exceeded", "RESOURCE_EXHAUSTED"), 429, "quota_exceeded"),
    (500, google_error(500, "Internal error", "INTERNAL"), 502, "computation_failed"),
])
def test_recusa_do_google_devolve_motivo(google, expressions, status, body, expected, reason):
    google.answers.extend([Response(status, body), Response(status, body)])
    response = post("series", SERIES)
    assert response.status_code == expected
    assert response.headers["x-error-reason"] == reason
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {"detail": reason}


def test_cota_informa_quando_tentar_de_novo(google, expressions):
    refusal = Response(429, google_error(429, "Quota exceeded", "RESOURCE_EXHAUSTED"), {"Retry-After": "7"})
    google.answers.extend([refusal, refusal])
    response = post("series", SERIES)
    assert response.status_code == 429 and response.headers["retry-after"] == "7"


def test_executor_cheio_e_servico_ocupado(google, expressions, monkeypatch):
    from app.campaign import runner

    monkeypatch.setattr(runner._slots, "acquire", lambda *args: False)
    response = post("series", SERIES)
    assert response.status_code == 503
    assert response.headers["x-error-reason"] == "service_busy"
    assert response.headers["retry-after"] == "2"
    assert not google.calls


def test_credencial_nao_aparece_em_log_nem_resposta(google, expressions, monkeypatch):
    from app.explore import owner

    def broken(expression, who):
        raise RuntimeError(f"falha com {who.accessToken} em {who.projectId}")

    with captured_log() as lines:
        invalid = post("series", {**SERIES, "sensor": "outro"})
        refusal = Response(403, google_error(403, "denied", "PERMISSION_DENIED", "USER_PROJECT_DENIED"))
        google.answers.extend([refusal, refusal])
        refused = post("series", SERIES)
        monkeypatch.setattr(owner, "compute", broken)
        failed = post("series", SERIES)
    assert (invalid.status_code, refused.status_code, failed.status_code) == (400, 422, 500)
    written = "".join(str(line) for line in lines)
    assert written
    assert TOKEN not in written and PROJECT not in written
    for response in (invalid, refused, failed):
        assert TOKEN not in response.text and PROJECT not in response.text


def test_campo_desconhecido_e_recusado(google, expressions):
    response = post("series", {**SERIES, "segredo-de-quem-envia": "valor-enviado"})
    assert response.status_code == 400
    assert "segredo-de-quem-envia" not in response.text and "valor-enviado" not in response.text
    assert not google.calls


@pytest.mark.parametrize("change", [{"campaign": "nao-e-uuid"}, {"campaign": None},
                                    {"credential": {"accessToken": "a b", "projectId": PROJECT}},
                                    {"credential": {"accessToken": TOKEN, "projectId": "../outro"}},
                                    {"lat": 91}, {"index": "evi"}])
def test_pedido_invalido_e_recusado_sem_chamar_o_google(google, expressions, change):
    from tests.campaign.conftest import SERVICE, client
    from tests.explore.fakes import credential

    body = {"credential": credential(), "campaign": "2f0c0a3e-6f0b-4b7e-9d53-0d2a7b1c9e11", **SERIES, **change}
    response = client().post("/api/campaign/series", json=body, headers=SERVICE)
    assert response.status_code == 400
    assert not google.calls


@pytest.mark.parametrize("caller", ["user", "admin"])
def test_sem_conta_de_servico_e_recusado(google, expressions, caller):
    assert caller in CALLERS
    response = post("series", SERIES, headers={"X-Test-Caller": caller})
    assert response.status_code == 403
    assert response.headers["x-error-reason"] == "service_account_required"
    assert not google.calls


def test_chamada_sem_identidade_nao_existe(google, expressions):
    assert post("series", SERIES, headers={}).status_code == 404
