import numpy as np
import pytest

from scripts.s2_calibration import calibrate
from scripts.s2_parity import grid


def test_limits_transfer_only_valid_samples():
    values = np.arange(12).reshape(3, 2, 2)
    surface = 2 * values + 10
    surface[:, 0, 0] = 65000
    mask = np.array([[False, True], [True, True]])
    assert calibrate(surface, values, mask, [1, 2, 3], [7, 8, 9]) == [[12, 14, 16], [24, 26, 28]]


def test_flat_reference_is_rejected():
    tile = np.zeros((3, 2, 2))
    with pytest.raises(ValueError, match='Contraste'):
        calibrate(tile, tile, np.ones((2, 2), dtype=bool), [0] * 3, [1] * 3)


def test_grid_matches_xyz():
    from rasterio.warp import transform

    from app.modules.stac.catalog import tile_geometry
    from scripts.s2_parity import XYZ

    affine = grid()['affineTransform']
    x, y, z = XYZ
    tile = tile_geometry({'x': x, 'y': y, 'z': z})
    west, south, east, north = tile.bounds
    xs, ys = transform('EPSG:4326', 'EPSG:3857', [west, east], [north, south])
    for axis, bounds in [('X', xs), ('Y', ys)]:
        start = affine['translate' + axis]
        assert [start, start + 256 * affine['scale' + axis]] == pytest.approx(bounds, abs=1e-6)
