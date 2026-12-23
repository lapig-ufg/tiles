import io

import numpy as np
import pytest
from PIL import Image
from rasterio.io import MemoryFile
from rasterio.transform import from_bounds
from rio_tiler.constants import WEB_MERCATOR_TMS

from scripts.check_live_bdc import compare_encoding, l1c_rgb, metrics, sample_centers


def test_native_grid_preserves_centers_and_rejects_another_tile():
    bounds = WEB_MERCATOR_TMS.xy_bounds(5943, 8963, 14)
    values = np.arange(128 * 128, dtype='uint16').reshape(128, 128)
    with MemoryFile() as mem, mem.open(
        driver='GTiff', width=128, height=128, count=1, dtype='uint16',
        crs='EPSG:3857', transform=from_bounds(*bounds, 128, 128)
    ) as src:
        src.write(values, 1)
        expected = values.repeat(2, 0).repeat(2, 1)
        np.testing.assert_array_equal(sample_centers(src, 5943, 8963), expected)
        assert sample_centers(src, 5944, 8963).mask.all()
        assert sample_centers(src, 5943, 8963, nodata=0).mask.sum() == 4


def test_jpeg_equivalence_does_not_hide_raw_difference():
    pixels = np.random.default_rng(4).integers(0, 256, size=(256, 256, 4), dtype='uint8')
    pixels[..., 3] = 255
    image = io.BytesIO()
    Image.fromarray(pixels[..., :3]).save(image, format='JPEG', quality=95, subsampling=2)
    result = compare_encoding(image.getvalue(), pixels)
    assert not result['same_rgb']
    assert result['jpeg']['same_rgb']
    pixels[0, 0, 3] = 0
    result = compare_encoding(image.getvalue(), pixels)
    assert result['mask'] == 1 and 'jpeg' not in result


def test_no_common_pixels_cannot_validate_scene():
    empty = np.zeros((256, 256, 4), dtype='uint8')
    with pytest.raises(ValueError, match='Nenhum pixel'):
        metrics(empty, empty)


def test_rejects_band_from_another_acquisition(tmp_path):
    (tmp_path / 'T21MYS_20240331T135701_B04.jp2').write_bytes(b'other')
    with pytest.raises(ValueError, match='Banda incompatível'):
        l1c_rgb(tmp_path, 5693, 8333)
