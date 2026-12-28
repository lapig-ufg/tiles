import asyncio

import ee
import pytest
from ee.apitestcase import GetAlgorithms

from app.explore import images
from app.models.vis_params import VisParamDocument
from app.visualization import vis_params_db
from app.visualization.landsat_image import scale_landsat, with_band_check
from app.visualization.vis_params_db import vis_params_manager

WET = {"dtStart": "2023-01-01", "dtEnd": "2023-04-30"}
CELL = (93, 139)
BANDS = ["SR_B5", "SR_B6", "SR_B4"]


def documents():
    sentinel = VisParamDocument(
        _id="tvi-green", name="tvi-green", display_name="Verde", category="sentinel",
        band_config={"original_bands": ["B4", "B8A", "B11"], "mapped_bands": ["RED", "REDEDGE4", "SWIR1"]},
        vis_params={"bands": ["SWIR1", "REDEDGE4", "RED"], "min": [600, 700, 400], "max": [4300, 5400, 2800],
                    "gamma": 1.1})
    ndvi = {"bands": ["NIR", "RED"], "min": [-0.2], "max": [0.9], "palette": ["#000000", "#ffffff"],
            "index": {"type": "normalized_difference", "bands": ["NIR", "RED"]}}
    index = VisParamDocument(
        _id="tvi-ndvi", name="tvi-ndvi", display_name="NDVI", category="sentinel",
        band_config={"original_bands": ["B8", "B4"], "mapped_bands": ["NIR", "RED"]}, vis_params=ndvi)
    landsat = VisParamDocument(
        _id="landsat-tvi-false", name="landsat-tvi-false", display_name="Falsa cor", category="landsat",
        satellite_configs=[{"collection_id": collection, "vis_params": {
            "bands": BANDS, "min": [0.05, 0.05, 0.03], "max": [0.6, 0.55, 0.3], "gamma": [1.2]}}
            for collection in ("LANDSAT/LC08/C02/T1_L2", "LANDSAT/LC09/C02/T1_L2")])
    landsat_index = VisParamDocument(
        _id="landsat-tvi-ndvi", name="landsat-tvi-ndvi", display_name="NDVI", category="landsat",
        satellite_configs=[{"collection_id": "LANDSAT/LC08/C02/T1_L2", "vis_params": {
            **ndvi, "bands": ["SR_B5", "SR_B4"],
            "index": {"type": "normalized_difference", "bands": ["SR_B5", "SR_B4"]}}}])
    return {document.name: document for document in (sentinel, index, landsat, landsat_index)}


@pytest.fixture(autouse=True)
def sdk(monkeypatch):
    ee.Reset()
    monkeypatch.setattr(ee.data, "_install_cloud_api_resource", lambda: None)
    monkeypatch.setattr(ee.data, "getAlgorithms", GetAlgorithms)
    monkeypatch.setattr(ee.deprecation, "_FetchDataCatalogStac", lambda *args, **kw: {})
    ee.Initialize(None, "")
    monkeypatch.setattr(vis_params_manager, "_cache", documents())
    monkeypatch.setattr(vis_params_manager, "_landsat_mappings", None)
    monkeypatch.setattr(vis_params_manager, "_initialized", True)
    yield
    ee.Reset()


def mosaic(collection="s2_harmonized", vis="tvi-green", dates=WET, cell=CELL):
    return asyncio.run(images.mosaic(collection, vis, dates, cell))


def text(image):
    return image.serialize()


def test_celula_e_o_bloco_do_zoom_8():
    west, south, east, north = images.cell_bounds(0, 0)
    assert (west, east) == (-180, -178.59375) and 84.9 < south < north < 85.06
    west, south, east, north = images.cell_bounds(*CELL)
    assert west < -48.6 < east and south < north
    assert images.cell_bounds(CELL[0] + 1, CELL[1])[0] == east
    assert images.cell_bounds(CELL[0], CELL[1] + 1)[3] == south


def test_mosaico_s2_filtra_o_bloco_e_poe_a_menos_nublada_por_cima():
    image, vis = mosaic()
    geom = ee.Geometry.BBox(*images.cell_bounds(*CELL))
    scenes = (ee.ImageCollection("COPERNICUS/S2_HARMONIZED")
              .filterDate("2023-01-01", "2023-05-01")
              .filterBounds(geom)
              .sort("CLOUDY_PIXEL_PERCENTAGE", False)
              .select(["B4", "B8A", "B11"], ["RED", "REDEDGE4", "SWIR1"]))
    empty = ee.Image.constant([0, 0, 0]).rename(["SWIR1", "REDEDGE4", "RED"]).updateMask(0)
    expected = ee.Image(ee.Algorithms.If(scenes.size().gt(0), scenes.mosaic(), empty))
    assert text(image) == text(expected)
    assert vis == {"bands": ["SWIR1", "REDEDGE4", "RED"], "min": [600.0, 700.0, 400.0],
                   "max": [4300.0, 5400.0, 2800.0], "gamma": [1.1]}


def test_mosaico_landsat_compoe_as_cenas_com_todas_as_bandas_e_sem_teto_de_nuvem():
    image, vis = mosaic("landsat", "landsat-tvi-false")
    geom = ee.Geometry.BBox(*images.cell_bounds(*CELL))
    scenes = (ee.ImageCollection("LANDSAT/LC08/C02/T1_L2")
              .filterDate("2023-01-01", "2023-05-01")
              .filterBounds(geom)
              .map(with_band_check(BANDS))
              .filter(ee.Filter.eq("has_required_bands", True))
              .sort("CLOUD_COVER", False))
    empty = ee.Image.constant([0, 0, 0]).rename(BANDS).updateMask(0)
    expected = ee.Image(ee.Algorithms.If(
        scenes.size().gt(0), scenes.map(scale_landsat).select(BANDS).mosaic(), empty))
    assert text(image) == text(expected)
    assert vis == {"bands": BANDS, "min": [0.05, 0.05, 0.03], "max": [0.6, 0.55, 0.3], "gamma": [1.2]}


def test_mosaico_com_indice_entrega_a_banda_derivada():
    image, vis = mosaic(vis="tvi-ndvi")
    assert "Image.normalizedDifference" in text(image)
    assert vis == {"bands": ["NDVI"], "min": [-0.2], "max": [0.9], "palette": ["#000000", "#ffffff"]}


def test_mesma_celula_gera_a_mesma_expressao():
    base = text(mosaic()[0])
    for z in range(8, 19):
        x, y = (CELL[0] << (z - 8)) + (1 << (z - 8)) - 1, CELL[1] << (z - 8)
        assert text(mosaic(cell=(x >> (z - 8), y >> (z - 8)))[0]) == base
    assert text(mosaic(cell=(CELL[0] + 1, CELL[1]))[0]) != base


@pytest.mark.parametrize("collection, vis_name, image_id", [
    ("s2_harmonized", "tvi-green", "COPERNICUS/S2_HARMONIZED/20230105T1_T22KGF"),
    ("s2_harmonized", "tvi-ndvi", "COPERNICUS/S2_HARMONIZED/20230105T1_T22KGF"),
    ("landsat", "landsat-tvi-false", "LANDSAT/LC08/C02/T1_L2/LC08_223071_20240703"),
    ("landsat", "landsat-tvi-ndvi", "LANDSAT/LC08/C02/T1_L2/LC08_223071_20240703"),
])
def test_cena_usa_a_mesma_montagem_da_rota_publica(monkeypatch, collection, vis_name, image_id):
    from app.api import imagery

    captured = []

    def mapid(parameters):
        captured.append(parameters)
        return {"tile_fetcher": type("Fetcher", (), {"url_format": ""})()}

    monkeypatch.setattr(ee.data, "getMapId", mapid)
    image, vis = asyncio.run(images.scene(collection, vis_name, image_id))
    if collection == "landsat":
        public = asyncio.run(imagery._vis_param_for_landsat(vis_name, image_id))
        imagery._create_landsat_image_layer_sync.__wrapped__(image_id, public)
    else:
        public = asyncio.run(imagery._vis_param_for_s2(vis_name))
        imagery._create_s2_image_layer_sync.__wrapped__(image_id, public)
    assert text(image) == text(captured[0]["image"])
    assert [captured[0].get(key) for key in ("bands", "palette")] == [vis.get(key) for key in ("bands", "palette")]
    assert all(isinstance(value, float) for value in vis["min"])


def test_serie_e_catalogo_usam_as_expressoes_das_rotas_publicas(monkeypatch):
    from app.api import explore, imagery, timeseries, timeseries_ndwi

    period = ("2019-01-01", "2020-01-01")
    for index, module, prefix in (("ndvi", timeseries, "timeseries_"), ("ndwi", timeseries_ndwi, "timeseries_ndwi_")):
        for sensor in ("landsat", "modis", "sentinel2"):
            seen = []

            async def capture(*expressions):
                seen.extend(map(text, expressions))
                return [[], []]

            monkeypatch.setattr(module, "compute_parallel", capture)
            asyncio.run(getattr(module, prefix + sensor)(-16.5, -49.5, *period, None))
            assert [text(e) for e in explore.series_expressions(sensor, index, -49.5, -16.5, *period)] == seen

    queried = []

    async def value(expression):
        queried.append(text(expression))
        return {}

    monkeypatch.setattr(imagery, "compute_value", value)
    region = imagery._point_to_region(-16.5, -49.5, 1000)
    args = (region, "2012-01-01", "2014-05-01", "cloud_asc", 60, 50, 0)
    asyncio.run(imagery._list_s2_catalog(*args))
    asyncio.run(imagery._list_landsat_catalog(*args))
    assert queried == [text(imagery.s2_catalog_expression(*args)), text(imagery.landsat_catalog_expression(*args))]


@pytest.mark.parametrize("start, end, by_year, with_both", [
    ("2023-01-01", "2024-01-01", {"LC08"}, {"LC08", "LC09"}),
    ("2025-01-01", "2026-01-01", {"LC09"}, {"LC08", "LC09"}),
    ("2012-01-01", "2013-01-01", {"LE07"}, {"LE07"}),
])
def test_landsat_8_e_9_saem_juntos_na_lista_de_quem_explora(start, end, by_year, with_both):
    from app.api import imagery

    region = imagery._point_to_region(-16.5, -49.5, 1000)
    args = (region, start, end, "date_asc", 100, 50, 0)

    def satellites(expression):
        return {name for name in ("LT05", "LE07", "LC08", "LC09") if f"LANDSAT/{name}/" in text(expression)}

    assert satellites(imagery.landsat_catalog_expression(*args)) == by_year
    assert satellites(imagery.landsat_catalog_expression(*args, concurrent=True)) == with_both


@pytest.fixture
def catalogo_por_carregar(monkeypatch):
    """Processo novo, com faixas de ano gravadas pela administração diferentes da tabela fixa."""
    stored = [{"_id": name, **document.model_dump(exclude={"id"})} for name, document in documents().items()]
    mapping = {"_id": "landsat_collections", "mappings": [
        {"start_year": 1985, "end_year": 2021, "collection": "LANDSAT/LC08/C02/T1_L2"},
        {"start_year": 2022, "end_year": 2100, "collection": "LANDSAT/LC09/C02/T1_L2"}]}

    class Collection:
        def find(self, query):
            async def rows():
                for document in stored:
                    yield document

            return rows()

        async def find_one(self, query):
            return mapping

    database = type("Database", (), {"vis_params": Collection()})()
    monkeypatch.setattr(vis_params_db, "get_database", lambda: database)
    monkeypatch.setattr(vis_params_manager, "_cache", {})
    monkeypatch.setattr(vis_params_manager, "_initialized", False)


def test_primeiro_mosaico_landsat_usa_as_faixas_da_administracao(catalogo_por_carregar):
    first = text(mosaic("landsat", "landsat-tvi-false")[0])
    assert "LANDSAT/LC09" in first and "LANDSAT/LC08" not in first
    assert text(mosaic("landsat", "landsat-tvi-false")[0]) == first


def test_cenas_landsat_usam_as_faixas_da_administracao(catalogo_por_carregar, monkeypatch):
    from app.api import explore

    queried = []

    async def capture(function, expression, credential):
        queried.append(text(expression))
        return {"total": 0, "items": []}

    monkeypatch.setattr(explore.runner, "run", capture)
    body = explore.ScenesRequest(
        credential={"accessToken": "token", "projectId": "projeto"}, collection="landsat",
        lat=-16.5, lon=-49.5, start="2005-01-01", end="2005-12-31")
    asyncio.run(explore.scenes(body))
    assert "LANDSAT/LC08" in queried[0] and "LANDSAT/LT05" not in queried[0]


def test_miniatura_equivale_a_do_sdk(monkeypatch):
    from app.modules.inspace import render
    from app.modules.inspace.window import Window

    window = Window.around(-49.27, -16.68, 4000, 30)
    image = ee.Image("LANDSAT/LC08/C02/T1_L2/LC08_222071_20200704").select(["SR_B4"]).visualize(min=0, max=1)
    sent = {}

    def get_thumb_id(parameters, thumbType=None):
        sent.update(parameters)
        return {"thumbid": "projects/p/thumbnails/abc", "token": ""}

    monkeypatch.setattr(ee.data, "getThumbId", get_thumb_id)
    render.thumbnail_url(image, window)
    assert text(render.thumbnail_expression(image, window)) == text(sent["image"])
    assert text(sent["image"]) != text(image)
    # O que sobra do pedido não muda a imagem: só o formato segue para o registro.
    assert ee._cloud_api_utils.convert_to_image_file_format(sent["format"]) == "PNG"
    assert not ee._cloud_api_utils.convert_to_visualization_options(dict(sent))
