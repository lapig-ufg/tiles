import ee
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import explore, imagery, layers
from app.explore import images, owner, runner
from app.v2.gateway import Principal
from tests.explore.fakes import (
    PROJECT, TOKEN, Response, Visualized, captured_log, coordinator, credential, google_error,
)

CALLERS = {"service": Principal("tvi-api", "s", False, True), "user": Principal("tvi-app", "u", False),
           "admin": Principal("tvi-app", "a", True)}
SERVICE = {"X-Test-Caller": "service"}
MOSAIC = {"collection": "s2_harmonized", "visParam": "tvi-green", "period": "WET", "year": 2023,
          "month": None, "cell": {"x": 93, "y": 139}}
SCENE = {"collection": "landsat", "visParam": "landsat-tvi-false",
         "imageId": "LANDSAT/LC08/C02/T1_L2/LC08_223071_20240703"}
SCENES = {"collection": "landsat", "lat": -16.5, "lon": -49.5, "start": "2023-01-01", "end": "2023-12-31",
          "maxCloud": 80, "sort": "cloud_asc", "limit": 2, "offset": 0}
SERIES = {"sensor": "sentinel2", "index": "ndvi", "lat": -16.5, "lon": -49.5}
ROUTES = {"map": MOSAIC, "scenes": SCENES, "series": SERIES}
MAP_NAME = f"projects/{PROJECT}/maps/abc"


def client():
    app = FastAPI()

    @app.middleware("http")
    async def identify(request, call_next):
        caller = CALLERS.get(request.headers.get("x-test-caller"))
        if caller:
            request.scope.setdefault("state", {})["principal"] = caller
        return await call_next(request)

    app.include_router(explore.router, prefix="/api/explore")
    return TestClient(app)


@pytest.fixture
def world(monkeypatch):
    coordinator(monkeypatch)
    calls, answers, built = [], [], []

    def post(url, **options):
        calls.append((url, options))
        return answers.pop(0) if answers else Response(200, {"name": MAP_NAME, "result": None})

    async def capabilities():
        return {"collections": [
            {"name": name, "year": list(range(2017, 2027)), "period": ["WET", "DRY", "MONTH"],
             "visparam": [visparam]}
            for name, visparam in (("s2_harmonized", "tvi-green"), ("landsat", "landsat-tvi-false"))]}

    async def load_catalog():
        return None

    async def mosaic(collection, vis_name, dates, cell):
        built.append((collection, vis_name, dates, cell))
        return Visualized(), {"bands": ["B4"]}

    async def scene(collection, vis_name, image_id):
        built.append((collection, vis_name, image_id))
        return Visualized(), {"bands": ["SR_B4"]}

    provider = type("Provider", (), {"get_capabilities": staticmethod(capabilities)})
    monkeypatch.setattr(layers, "get_capabilities_provider", lambda: provider)
    monkeypatch.setattr(images, "load_catalog", load_catalog)
    monkeypatch.setattr(images, "mosaic", mosaic)
    monkeypatch.setattr(images, "scene", scene)
    monkeypatch.setattr(owner.requests, "post", post)
    monkeypatch.setattr(ee.serializer, "encode", lambda value, **options: {})
    monkeypatch.setattr(ee.Geometry, "Point", lambda coordinates: tuple(coordinates), raising=False)
    monkeypatch.setattr(explore, "series_expressions", lambda *args: ("indice", "chuva"))
    for name in ("s2_catalog_expression", "landsat_catalog_expression"):
        monkeypatch.setattr(imagery, name, lambda *args, **options: "catalogo")
    return type("World", (), {"calls": calls, "answers": answers, "built": built})


def post(route, body, headers=SERVICE, token=TOKEN):
    return client().post(f"/api/explore/{route}", json={"credential": credential(token), **body}, headers=headers)


def test_mosaico_devolve_o_endereco_do_mapa(world):
    response = post("map", MOSAIC)
    assert response.status_code == 200, response.text
    assert response.json() == {"url": f"https://earthengine.googleapis.com/v1/{MAP_NAME}/tiles/{{z}}/{{x}}/{{y}}"}
    assert world.built == [("s2_harmonized", "tvi-green",
                            {"dtStart": "2023-01-01", "dtEnd": "2023-04-30"}, (93, 139))]


def test_mosaico_mensal_usa_o_mes_inteiro(world):
    assert post("map", {**MOSAIC, "period": "MONTH", "year": 2024, "month": 2}).status_code == 200
    assert world.built[0][2] == {"dtStart": "2024-02-01", "dtEnd": "2024-02-29"}


def test_cena_dispensa_periodo_e_celula(world):
    assert post("map", SCENE).status_code == 200
    assert world.built == [("landsat", "landsat-tvi-false", SCENE["imageId"])]


@pytest.mark.parametrize("change, status", [
    ({"period": "MONTH"}, 400),
    ({"month": 3}, 400),
    ({"period": "MONTH", "month": 13}, 400),
    ({"cell": None}, 400),
    ({"cell": {"x": 256, "y": 0}}, 400),
    ({"cell": {"x": 0, "y": -1}}, 400),
    ({"year": None}, 400),
    ({"imageId": SCENE["imageId"]}, 400),
    ({"collection": "modis"}, 400),
    ({"year": 1900}, 404),
    ({"visParam": "landsat-tvi-false"}, 404),
    ({"inesperado": 1}, 400),
])
def test_mosaico_invalido_nao_chega_ao_google(world, change, status):
    response = post("map", {**MOSAIC, **change})
    assert response.status_code == status, response.text
    assert "x-error-reason" not in response.headers
    assert not world.calls and not world.built


@pytest.mark.parametrize("change, status", [
    ({"imageId": "users/alguem/privado"}, 400),
    ({"imageId": "COPERNICUS/S2_HARMONIZED/x"}, 400),
    ({"period": "WET"}, 400),
    ({"visParam": "tvi-green"}, 404),
])
def test_cena_invalida_nao_chega_ao_google(world, change, status):
    assert post("map", {**SCENE, **change}).status_code == status
    assert not world.calls


def test_cenas_saem_no_formato_do_catalogo(world):
    items = [{"id": "LANDSAT/LC08/C02/T1_L2/a", "time_start": 1688385600000, "cloud": 1.234,
              "SPACECRAFT_ID": "LANDSAT_8", "CLOUD_COVER_LAND": 1.234, "WRS_PATH": 222, "WRS_ROW": 71}]
    world.answers.append(Response(200, {"result": {"total": 3, "items": items}}))
    response = post("scenes", SCENES)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body == imagery._format_catalog_response("landsat", {"total": 3, "items": items}, body["query"], 2, 0)
    assert body["nextOffset"] == 2 and body["items"][0]["cloud"] == 1.23
    assert body["query"] == {"lat": -16.5, "lon": -49.5, "start": "2023-01-01", "end": "2023-12-31",
                             "sort": "cloud_asc", "maxCloud": 80}


@pytest.mark.parametrize("change", [
    {"start": "2023-02-30"}, {"start": "2024-01-01"}, {"start": "2020-01-01"}, {"lat": 91},
    {"start": "9999-01-01", "end": "9999-12-31"}, {"end": "2024-06-25"},
    {"maxCloud": 101}, {"limit": 201}, {"offset": -1}, {"sort": "outra"}, {"bufferMeters": 1000},
])
def test_cenas_invalidas(world, change):
    assert post("scenes", {**SCENES, **change}).status_code == 400
    assert not world.calls


@pytest.mark.parametrize("collection", ["s2_harmonized", "landsat"])
def test_as_cenas_sao_as_que_contem_o_ponto(world, monkeypatch, collection):
    regions = []
    for name in ("s2_catalog_expression", "landsat_catalog_expression"):
        monkeypatch.setattr(imagery, name, lambda region, *args, **extra: regions.append(region) or "catalogo")
    world.answers.append(Response(200, {"result": {"total": 0, "items": []}}))
    assert post("scenes", {**SCENES, "collection": collection}).status_code == 200
    assert regions == [(-49.5, -16.5)]


@pytest.mark.parametrize("collection, options", [("s2_harmonized", {}), ("landsat", {"concurrent": True})])
@pytest.mark.parametrize("start, end, excluded", [
    ("2023-01-01", "2023-12-31", "2024-01-01"),
    ("2023-07-10", "2023-07-10", "2023-07-11"),
    ("2023-01-01", "2024-06-24", "2024-06-25"),
])
def test_o_ultimo_dia_pedido_entra_na_busca_de_cenas(world, monkeypatch, collection, options, start, end, excluded):
    seen = []
    for name in ("s2_catalog_expression", "landsat_catalog_expression"):
        monkeypatch.setattr(imagery, name,
                            lambda *args, **extra: seen.append((*args[1:3], extra)) or "catalogo")
    world.answers.append(Response(200, {"result": {"total": 0, "items": []}}))
    response = post("scenes", {**SCENES, "collection": collection, "start": start, "end": end})
    assert response.status_code == 200, response.text
    assert seen == [(start, excluded, options)]
    assert response.json()["query"]["end"] == end


@pytest.mark.parametrize("concurrent, expected", [(True, (2023, 2023)), (False, (2023, 2024))])
def test_so_em_explorar_o_ano_que_o_filtro_exclui_deixa_de_escolher_colecao_landsat(monkeypatch, concurrent, expected):
    years = []
    monkeypatch.setattr(imagery, "generate_landsat_list", lambda first, last: years.append((first, last)) or [])
    args = ("region", "2023-01-01", "2024-01-01", "date_asc", 100, 1, 0)
    assert imagery.landsat_catalog_expression(*args, concurrent=concurrent) is None
    assert years == [expected]


def test_serie_sai_no_formato_das_series_atuais(world, monkeypatch):
    seen = []
    monkeypatch.setattr(explore, "series_expressions", lambda *args: seen.append(args) or ("indice", "chuva"))
    times = [1672531200000, 1672617600000]
    rows = {"indice": [["time", "NDVI"], [times[0], 0.5], [times[1], 0.7]],
            "chuva": [["time", "precipitation"], [times[0], 3.0]]}

    def compute(expression, who):
        return rows[expression]

    monkeypatch.setattr(owner, "compute", compute)
    response = post("series", {**SERIES, "method": "raw"})
    assert response.status_code == 200, response.text
    from app.modules.timeseries_data import parse_smoothing_method, series_response

    assert response.json() == series_response("sentinel2", "ndvi", rows["indice"], rows["chuva"],
                                              parse_smoothing_method("raw"))
    assert seen[0][:4] == ("sentinel2", "ndvi", -49.5, -16.5)
    assert seen[0][4] == "2017-03-28"

    seen.clear()
    assert post("series", {**SERIES, "start": "2023-01-01", "end": "2023-12-31"}).status_code == 200
    assert seen[0][4:] == ("2023-01-01", "2024-01-01")


@pytest.mark.parametrize("sensor, index, kept", [
    ("landsat", "ndvi", [0.5]), ("modis", "ndvi", [-0.5, 0.5]), ("sentinel2", "ndvi", [-0.5, 0.5, 1.5]),
    ("landsat", "ndwi", [-0.5, 0.5]), ("modis", "ndwi", [-0.5, 0.5]), ("sentinel2", "ndwi", [-0.5, 0.5]),
])
def test_cada_serie_mantem_o_seu_corte_de_valores(sensor, index, kept):
    from app.modules.timeseries_data import parse_smoothing_method, series_response

    day = 86_400_000
    rows = [["time", index.upper()], [day, -0.5], [2 * day, 0.5], [3 * day, 1.5]]
    traces = series_response(sensor, index, rows, [], parse_smoothing_method("raw"))
    original = next(trace for trace in traces if trace["name"] == f"{index.upper()} (Original)")
    assert original["y"] == kept


@pytest.mark.parametrize("change", [
    {"sensor": "cbers"}, {"index": "evi"}, {"lat": -91}, {"start": "ontem"},
    {"start": "2023-01-02", "end": "2023-01-01"},
])
def test_serie_invalida(world, change):
    assert post("series", {**SERIES, **change}).status_code == 400
    assert not world.calls


@pytest.mark.parametrize("route", ROUTES)
def test_recusa_do_google_sai_com_o_motivo(world, route):
    body = google_error(403, "Caller does not have required permission", "PERMISSION_DENIED", "USER_PROJECT_DENIED")
    world.answers.extend([Response(403, body), Response(403, body)])
    response = post(route, ROUTES[route])
    assert response.status_code == 422
    assert response.headers["x-error-reason"] == "project_permission_denied"
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {"detail": "project_permission_denied"}


def test_cota_sai_com_o_prazo(world):
    world.answers.append(Response(429, google_error(429, "quota", "RESOURCE_EXHAUSTED"), {"Retry-After": "7"}))
    response = post("map", MOSAIC)
    assert response.status_code == 429 and response.headers["retry-after"] == "7"
    assert response.headers["x-error-reason"] == "quota_exceeded"


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("headers, status", [({}, 404), ({"X-Test-Caller": "user"}, 403),
                                             ({"X-Test-Caller": "admin"}, 403)])
def test_so_a_conta_de_servico_entra(world, route, headers, status):
    for body in (ROUTES[route], {}):
        response = post(route, body, headers)
        assert response.status_code == status
        if status == 403:
            assert response.headers["x-error-reason"] == "service_account_required"
    assert not world.calls


@pytest.mark.parametrize("route", ROUTES)
def test_recusa_de_validacao_nao_devolve_o_corpo_recebido(world, route):
    bodies = [
        {"credential": credential(), **ROUTES[route], "lat": "x", "cell": "x"},
        {"credential": {**credential(), "extra": TOKEN}, **ROUTES[route]},
        {"credential": credential(TOKEN + " com espaco"), **ROUTES[route]},
        {"credential": {"accessToken": TOKEN}, **ROUTES[route]},
        {"credential": TOKEN, **ROUTES[route]},
        {TOKEN: TOKEN},
        [TOKEN],
    ]
    with captured_log() as lines:
        for body in bodies:
            response = client().post(f"/api/explore/{route}", json=body, headers=SERVICE)
            assert response.status_code == 400, response.text
            assert TOKEN not in response.text and "input" not in response.text
        broken = client().post(f"/api/explore/{route}", content='{"credential": "' + TOKEN,
                               headers={**SERVICE, "Content-Type": "application/json"})
    assert broken.status_code == 400 and TOKEN not in broken.text
    assert TOKEN not in "".join(lines)


@pytest.mark.parametrize("route", ROUTES)
def test_falha_inesperada_nao_leva_o_token_ao_registro(world, monkeypatch, route, caplog):
    def explode(*args, **options):
        raise KeyError(args[-1].accessToken)

    monkeypatch.setattr(owner, "compute", explode)
    monkeypatch.setattr(owner, "register_map", explode)
    with captured_log() as lines:
        response = post(route, ROUTES[route])
    assert response.status_code == 500 and TOKEN not in response.text
    text = "".join(lines) + caplog.text
    assert "KeyError" in text and TOKEN not in text


@pytest.mark.parametrize("route", ROUTES)
def test_fila_cheia_recusa_sem_chamar_o_google(world, monkeypatch, route):
    monkeypatch.setattr(runner, "_slots", type(runner._slots)(1))
    assert runner._slots.acquire()
    response = post(route, ROUTES[route])
    assert response.status_code == 503 and response.headers["retry-after"] == "2"
    assert response.headers["x-error-reason"] == "service_busy"
    assert not world.calls
