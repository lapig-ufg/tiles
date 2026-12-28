import copy

import pytest

from app.campaign import maps
from tests.unit.test_landsat_image_equivalence import DATES, VIS, configure_expression_recorder

BBOX = {"w": -49.3, "s": -16.7, "e": -49.2, "n": -16.6}
S2 = {"select": (["B8", "B4"], ["NIR", "RED"]), "visparam": {"bands": ["NIR", "RED"], "min": "0.1,0.2"}}


@pytest.fixture
def recorder(monkeypatch):
    layers, _, captured = configure_expression_recorder(monkeypatch)
    monkeypatch.setattr(layers.ee.Geometry, "BBox", staticmethod(lambda *bounds: ["BBox", *bounds]), raising=False)
    monkeypatch.setattr(maps, "get_landsat_collection", layers.get_landsat_collection)
    return layers, captured


@pytest.mark.parametrize("mode", ["BEST_IMAGE", "MOSAIC"])
def test_mosaico_landsat_da_campanha_e_o_da_conta_de_servico(recorder, mode):
    layers, captured = recorder
    geom = ["BBox", -49.3, -16.7, -49.2, -16.6]
    layers._create_landsat_layer_with_params(geom, DATES, copy.deepcopy(VIS), mode)
    image, vis = maps.mosaic_image("landsat", BBOX, DATES, copy.deepcopy(VIS), mode)
    assert image.tree == captured[0]["image"]
    assert vis == VIS


def test_mosaico_sentinel_da_campanha_e_o_da_conta_de_servico(recorder):
    layers, captured = recorder
    geom = ["BBox", -49.3, -16.7, -49.2, -16.6]
    layers._create_s2_layer_sync(geom, DATES, copy.deepcopy(S2))
    image, vis = maps.mosaic_image("s2_harmonized", BBOX, DATES, copy.deepcopy(S2), None)
    assert image.tree == captured[0]["image"]
    assert vis == S2["visparam"]
