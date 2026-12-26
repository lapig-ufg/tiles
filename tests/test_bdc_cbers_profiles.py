import copy
import json
from pathlib import Path

import pytest

from app.modules.bdc.profiles import collection_summary, profiles


COLLECTIONS = json.loads(
    (Path(__file__).parent / "fixtures/bdc_cbers_profiles.json").read_text()
)["collections"]


@pytest.mark.parametrize("collection_id", ["landsat-2", "S2_L2A-1"])
def test_optical_selection_strategies(collection_id):
    assert collection_summary({"id": collection_id})["selectionStrategies"] == [
        "local_cloud", "local_unusable"
    ]


@pytest.mark.parametrize("collection", COLLECTIONS, ids=lambda c: c["id"])
@pytest.mark.parametrize("has_mask", [False, True])
def test_cbers_selection_strategies_depend_on_declared_cmask(collection, has_mask):
    collection = copy.deepcopy(collection)
    collection["item_assets"].pop("CMASK", None)
    if has_mask:
        collection["item_assets"]["CMASK"] = {"type": "image/tiff"}
    local_supported = collection['id'] in {
        'CB4-WFI-L4-SR-1', 'CB4-MUX-L4-SR-1', 'CB4A-WFI-L4-SR-1', 'CB4A-MUX-L4-SR-1'
    }
    expected = ["local_cloud", "catalog_cloud"] if local_supported else ["catalog_cloud"]
    summary = collection_summary(collection)
    assert summary["selectionStrategies"] == expected
    assert summary["family"] == (
        "Cubos" if collection.get("bdc:type") == "cube" else "Mosaicos" if collection.get("bdc:type") == "mosaic" else "CBERS e Amazonia"
    )


@pytest.mark.parametrize("collection_id", [
    "AMZ1-WFI-L4-SR-1", "CB", "CBERS", "CB-not-a-collection",
    "CB4-../bad", "CB4-", "prefix-CB4-WFI-L4-SR-1",
    "mosaic-cbers4A-invalid-1", "S2_L1C_BUNDLE-1", "LANDSAT-16D-1", "S2-16D-2", "unknown",
])
def test_other_collections_have_no_selection_strategies(collection_id):
    assert collection_summary({
        "id": collection_id, "item_assets": {"CMASK": {"type": "image/tiff"}}
    })["selectionStrategies"] == []


@pytest.mark.parametrize('collection_id', ['CB4-FUTURE-1', 'CB5-WFI-L4-SR-1'])
def test_future_cbers_profiles_and_capabilities_follow_catalog(collection_id):
    collection = copy.deepcopy(next(c for c in COLLECTIONS if c['id'] == 'CB2B-HRC-L2-DN-1'))
    collection['id'] = collection_id
    collection['item_assets']['CMASK'] = {'type': 'image/tiff'}
    summary = collection_summary(collection)
    assert summary['selectionStrategies'] == ['catalog_cloud']
    assert summary['profiles'][0]['bands'] == ['BAND1'] * 3


@pytest.mark.parametrize("collection", COLLECTIONS, ids=lambda c: c["id"])
def test_catalog_profiles_preserve_declared_channels_and_ranges(collection):
    original = copy.deepcopy(collection)
    result = profiles(collection)
    assert result
    assert collection_summary(collection)["profiles"] == result
    assert profiles(collection, {"assets": collection["item_assets"]}) == result
    if collection["id"] == "CB4A-WPM-PCA-FUSED-1":
        assert result[0]["bands"] == ["rgb"]
        assert result[0]["min"] == [0, 0, 0]
        assert result[0]["max"] == [255, 255, 255]
    elif collection['id'].startswith('mosaic-cbers'):
        assert result[0]['id'] == 'catalog-visual'
        assert result[0]['bands'] == ['visual']
        assert result[0]['min'] == [0, 0, 0]
        assert result[0]['max'] == [255, 255, 255]
    else:
        for name, render in collection["properties"]["renders"].items():
            profile = next(p for p in result if p["id"] == "catalog-" + name)
            channels = render["assets"]
            ranges = render["rescale"]
            if len(channels) == 1:
                channels = channels * 3
                ranges = ranges * 3
            assert profile["bands"] == channels
            assert profile["min"] == [r[0] for r in ranges]
            assert profile["max"] == [r[1] for r in ranges]
            assert profile["scale"] == 1
            assert profile["offset"] == 0
            assert profile["gamma"] == 1
            assert profile["ndvi"] is False
    assert collection == original


@pytest.mark.parametrize("alias", ["rgb", "RGB", "tci"])
def test_fused_rgb_alias_remains_a_single_multiband_asset(alias):
    result = profiles({"id": "CB4A-WPM-PCA-FUSED-1"}, {"assets": {alias: {}}})
    assert result[0]["id"] == "catalog-rgb"
    assert result[0]["bands"] == [alias]
    assert result[0]["min"] == [0, 0, 0]
    assert result[0]["max"] == [255, 255, 255]


@pytest.mark.parametrize("ranges", [None, [], [[0, 0]], [[255, 0]], [[0, 255]] * 2])
def test_monochrome_requires_explicit_matching_ranges(ranges):
    collection = copy.deepcopy(next(c for c in COLLECTIONS if c["id"] == "CB2B-HRC-L2-DN-1"))
    render = collection["properties"]["renders"]["rgb"]
    if ranges is None:
        render.pop("rescale")
    else:
        render["rescale"] = ranges
    assert profiles(collection) == []


def test_monochrome_requires_item_tiff_asset():
    collection = next(c for c in COLLECTIONS if c["id"] == "CB2B-HRC-L2-DN-1")
    assert profiles(collection, {"assets": {}}) == []
    assert profiles(collection, {"assets": {"BAND1": {"type": "image/png"}}}) == []


@pytest.mark.parametrize(
    "collection_id,alias,values,expected",
    [
        ("CB2B-HRC-L2-DN-1", None, {"BAND1": [128]}, [128, 128, 128, 255]),
        ("mosaic-cbers4a-paraiba-3m-1", None, {"visual": [32, 64, 128]}, [32, 64, 128, 255]),
        ("mosaic-cbers4-brazil-3m-1", None, {"visual": [64, 128, 32]}, [64, 128, 32, 255]),
        ("CB4-PAN5M-L2-DN-1", None, {"BAND1": [128]}, [128, 128, 128, 255]),
        ("CB4-PAN5M-L4-DN-1", None, {"BAND1": [1500]}, [128, 128, 128, 255]),
        ("CB2B-WFI-L2-DN-1", None, {"BAND1": [100], "BAND2": [200]}, [64, 128, 64, 255]),
        ("CB2-WFI-L2-DN-1", None, {"BAND1": [64], "BAND2": [128]}, [64, 128, 64, 255]),
        *[("CB4A-WPM-PCA-FUSED-1", alias, {alias: [32, 64, 128]}, [32, 64, 128, 255])
          for alias in ("rgb", "RGB", "tci")],
    ],
)
def test_profiles_render_real_rasters_with_channel_order_and_nodata(
    collection_id, alias, values, expected, tmp_path, monkeypatch
):
    import numpy as np
    import rasterio
    from rasterio.transform import from_bounds

    from app.modules.bdc import service

    collection = next(c for c in COLLECTIONS if c["id"] == collection_id)
    paths = {}
    assets = {}
    for name, channels in values.items():
        path = tmp_path / (name + ".tif")
        dtype = 'uint8' if collection_id.startswith('mosaic-cbers') else 'uint16'
        data = np.empty((len(channels), 256, 256), dtype=dtype)
        for index, value in enumerate(channels):
            data[index] = value
        data[:, :32, :32] = 0
        with rasterio.open(
            path, "w", driver="GTiff", width=256, height=256, count=len(channels),
            dtype=dtype, crs="EPSG:3857", nodata=0,
            transform=from_bounds(-20037508.342789244, -20037508.342789244,
                                  20037508.342789244, 20037508.342789244, 256, 256),
        ) as dataset:
            dataset.write(data)
        url = "https://data.inpe.br/" + name + ".tif"
        paths[url] = str(path)
        assets[name] = {"href": url, "type": "image/tiff"}

    class LocalBridge:
        def __init__(self, remote):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def url(self, url):
            return paths[url]

    monkeypatch.setattr(service, "RangeBridge", LocalBridge)
    item = {"assets": assets}
    profile = profiles(collection, item)[0]
    rgba = service.render_pixels(None, item, profile, 0, 0, 0)
    assert rgba.shape == (256, 256, 4)
    assert rgba.dtype == np.uint8
    assert rgba[128, 128].tolist() == expected
    assert rgba[10, 10].tolist() == [0, 0, 0, 0]


def test_live_fixture_covers_29_cbers_collections():
    assert len(COLLECTIONS) == 29
    assert {'mosaic-cbers4a-paraiba-3m-1', 'mosaic-cbers4-brazil-3m-1'} <= {c['id'] for c in COLLECTIONS}


def test_title_does_not_make_a_collection_cbers():
    collection = copy.deepcopy(next(c for c in COLLECTIONS if c['id'] == 'mosaic-cbers4-brazil-3m-1'))
    collection.update(id='other-1', title='CBERS mosaic')
    collection['properties'].pop('eo:bands')

    assert collection_summary(collection)['selectionStrategies'] == []
    assert [p['id'] for p in profiles(collection)] == ['catalog-visual']


@pytest.mark.parametrize('change', ['missing_asset', 'png_asset', 'missing_ranges'])
def test_mosaic_visual_requires_catalog_metadata(change):
    collection = copy.deepcopy(next(c for c in COLLECTIONS if c['id'] == 'mosaic-cbers4-brazil-3m-1'))
    if change == 'missing_asset':
        collection['item_assets'].pop('visual')
    elif change == 'png_asset':
        collection['item_assets']['visual']['type'] = 'image/png'
    else:
        collection['properties'].pop('eo:bands')
    assert profiles(collection) == []
