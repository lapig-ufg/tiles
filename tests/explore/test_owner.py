import ee
import pytest
import requests

from app.core.gee_admission import AdmissionLimits
from app.explore import owner
from tests.explore.fakes import (
    PROJECT, TOKEN, Response, Visualized, captured_log, coordinator, credential, google_error,
)

MAP_NAME = f"projects/{PROJECT}/maps/abc123"


@pytest.fixture
def google(monkeypatch):
    controller = coordinator(monkeypatch)
    calls = []
    answers = []

    def post(url, **options):
        calls.append((url, options))
        answer = answers.pop(0) if answers else Response(200, {"name": MAP_NAME, "result": [1]})
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(owner.requests, "post", post)
    monkeypatch.setattr(ee.serializer, "encode", lambda value, **options: {"values": {"0": "expressao"}})
    return calls, answers, controller


def who(**values):
    return owner.Credential(**credential(**values))


def test_credencial_nao_mostra_o_token():
    assert TOKEN not in repr(who()) and TOKEN not in str(who()) and PROJECT in repr(who())


@pytest.mark.parametrize("values", [
    {"token": "com espaco"}, {"token": "linha\nnova"}, {"token": "linha\n"}, {"token": ""},
    {"project": "outro/projeto"}, {"project": "projeto\n"}, {"project": "Projeto"}, {"project": "a?b"}, {"project": ""},
])
def test_credencial_recusa_o_que_mudaria_o_pedido(values):
    with pytest.raises(ValueError) as error:
        who(**values)
    assert "com espaco" not in str(error.value) and "linha" not in str(error.value)


def test_mapa_e_registrado_com_a_credencial_recebida(google):
    calls, _, _ = google
    image = Visualized()
    url = owner.register_map(image, {"bands": ["B4"], "min": [0], "index": {}, "max": [1]}, who())
    assert url == f"https://earthengine.googleapis.com/v1/{MAP_NAME}/tiles/{{z}}/{{x}}/{{y}}"
    assert image.vis == {"bands": ["B4"], "min": [0], "max": [1]}
    (address, options), = calls
    assert address == f"https://earthengine.googleapis.com/v1/projects/{PROJECT}/maps"
    assert options["headers"] == {"Authorization": f"Bearer {TOKEN}", "X-Goog-User-Project": PROJECT}
    assert options["json"] == {"expression": {"values": {"0": "expressao"}}, "fileFormat": "AUTO_JPEG_PNG"}
    assert options["timeout"] == 90 and options["allow_redirects"] is False


def test_calculo_devolve_o_resultado(google):
    calls, _, _ = google
    assert owner.compute(object(), who()) == [1]
    assert calls[0][0] == f"https://earthengine.googleapis.com/v1/projects/{PROJECT}/value:compute"
    assert calls[0][1]["json"] == {"expression": {"values": {"0": "expressao"}}}


DISABLED = "Earth Engine API has not been used in project 123 before or it is disabled."
FAILURES = [
    (401, google_error(401, "Request had invalid authentication credentials. Expected OAuth 2 access token.",
                       "UNAUTHENTICATED"), 409, "token_rejected"),
    (403, google_error(403, DISABLED, "PERMISSION_DENIED", "SERVICE_DISABLED"), 422, "project_api_disabled"),
    (400, google_error(400, "Project projects/fantasma not found or deleted.", "INVALID_ARGUMENT",
                       "USER_PROJECT_DENIED"), 422, "project_not_found"),
    (403, google_error(403, "Caller does not have required permission to use project fantasma.",
                       "PERMISSION_DENIED", "USER_PROJECT_DENIED"), 422, "project_permission_denied"),
    (403, google_error(403, "Project 123 is not registered to use Earth Engine.", "PERMISSION_DENIED"),
     422, "project_not_registered"),
    (403, google_error(403, "Permission 'earthengine.maps.create' denied.", "PERMISSION_DENIED"),
     422, "project_permission_denied"),
    (429, google_error(429, "Too Many Requests: quota exceeded.", "RESOURCE_EXHAUSTED"), 429, "quota_exceeded"),
    (429, google_error(429, "The project is in restricted mode.", "RESOURCE_EXHAUSTED"),
     429, "project_restricted"),
    (400, google_error(400, "Image.load: Image asset 'LANDSAT/x' not found (does not exist or caller does not "
                            "have access).", "INVALID_ARGUMENT"), 404, "image_not_found"),
    (400, google_error(400, "Image.visualize: No band named 'B99'.", "INVALID_ARGUMENT"),
     502, "computation_failed"),
    (400, google_error(400, "User memory limit exceeded.", "INVALID_ARGUMENT"), 502, "computation_failed"),
    (500, "<html>erro</html>", 502, "computation_failed"),
    (302, "", 502, "computation_failed"),
    (403, google_error(403, "Request had insufficient authentication scopes.", "PERMISSION_DENIED",
                       "ACCESS_TOKEN_SCOPE_INSUFFICIENT"), 409, "token_rejected"),
    (403, ["inesperado"], 422, "project_permission_denied"),
    (400, {"error": "texto"}, 502, "computation_failed"),
    (200, "não é JSON", 502, "computation_failed"),
    (200, {"outro": 1}, 502, "computation_failed"),
]


@pytest.mark.parametrize("status, body, expected, reason", FAILURES)
def test_cada_recusa_do_google_vira_um_motivo(google, status, body, expected, reason):
    calls, answers, _ = google
    answers.append(Response(status, body))
    with captured_log() as lines:
        with pytest.raises(owner.OwnerFailure) as error:
            owner.register_map(Visualized(), {}, who())
    assert (error.value.status, error.value.reason) == (expected, reason)
    assert len(calls) == 1
    text = "".join(lines)
    assert TOKEN not in text and PROJECT not in text and "fantasma" not in text
    assert TOKEN not in str(error.value)


def test_cota_informa_quando_tentar_de_novo(google, monkeypatch):
    calls, answers, _ = google
    coordinator(monkeypatch, wait_seconds=AdmissionLimits.wait_seconds)
    answers.append(Response(429, google_error(429, "quota", "RESOURCE_EXHAUSTED"), {"Retry-After": "7"}))
    with pytest.raises(owner.OwnerFailure) as error:
        owner.compute(object(), who())
    assert error.value.retry_after == 7
    # A pausa é do projeto e cabe na espera da admissão: mesmo assim o pedido seguinte nem sai.
    with pytest.raises(owner.OwnerFailure) as paused:
        owner.compute(object(), who())
    assert (paused.value.status, paused.value.reason) == (429, "quota_exceeded")
    assert 0 < paused.value.retry_after <= 7 and len(calls) == 1
    owner.compute(object(), who(project="outro-projeto"))
    assert len(calls) == 2


def test_projeto_restrito_segue_identificado_durante_a_pausa(google):
    _, answers, _ = google
    answers.append(Response(429, google_error(429, "project is in restricted mode", "RESOURCE_EXHAUSTED")))
    for _ in range(2):
        with pytest.raises(owner.OwnerFailure) as error:
            owner.compute(object(), who())
        assert (error.value.status, error.value.reason) == (429, "project_restricted")
        assert 0 < error.value.retry_after <= 2


@pytest.mark.parametrize("failure, status, reason", [
    (requests.exceptions.ReadTimeout("x"), 502, "computation_failed"),
    (requests.exceptions.ConnectTimeout("x"), 503, "service_busy"),
    (requests.exceptions.ConnectionError("x"), 503, "service_busy"),
])
def test_falha_de_transporte_nao_repete(google, failure, status, reason):
    calls, answers, _ = google
    answers.append(failure)
    with pytest.raises(owner.OwnerFailure) as error:
        owner.compute(object(), who())
    assert (error.value.status, error.value.reason) == (status, reason)
    assert len(calls) == 1


def test_orcamento_do_projeto_cheio_e_servico_ocupado(google):
    calls, _, controller = google
    held = [controller.acquire(project=PROJECT, own_quota=True) for _ in range(controller.limits.max_concurrent)]
    try:
        with pytest.raises(owner.OwnerFailure) as error:
            owner.compute(object(), who())
    finally:
        for lease in held:
            lease.release()
    assert (error.value.status, error.value.reason) == (503, "service_busy")
    assert error.value.retry_after > 0 and not calls
