import io
import math

import pytest
from PIL import Image

from poc.gee_cache.grid import TileBlock


def test_world_grid_uses_pixel_corners_and_north_to_south_rows():
    block = TileBlock.for_tile(0, 0, 0, 1)
    grid = block.pixel_grid()
    assert grid['dimensions'] == {'width': 256, 'height': 256}
    assert grid['crsCode'] == 'EPSG:3857'
    transform = grid['affineTransform']
    assert transform['translateX'] == pytest.approx(-math.pi * 6378137)
    assert transform['translateY'] == pytest.approx(math.pi * 6378137)
    assert transform['scaleX'] == pytest.approx(2 * math.pi * 6378137 / 256)
    assert transform['scaleY'] == -transform['scaleX']


@pytest.mark.parametrize('size', [4, 8])
def test_block_alignment_and_tile_crop_preserve_every_pixel(size):
    block = TileBlock.for_tile(19, 27, 5, size)
    image = Image.new('RGBA', (size * 256, size * 256), (1, 2, 3, 0))
    for row in range(size):
        for col in range(size):
            tile = Image.new('RGBA', (256, 256), (col, row, 99, 255))
            image.paste(tile, (col * 256, row * 256))
    stream = io.BytesIO()
    image.save(stream, format='PNG')
    for row in range(size):
        for col in range(size):
            with Image.open(io.BytesIO(block.extract_tile(stream.getvalue(), block.x + col, block.y + row))) as tile:
                assert tile.size == (256, 256)
                assert tile.getpixel((0, 0)) == (col, row, 99, 255)
                assert tile.getpixel((255, 255)) == (col, row, 99, 255)


def test_horizontal_wrap_does_not_cross_world_boundary():
    block = TileBlock.for_tile(-1, 31, 5, 8)
    assert (block.x, block.y) == (24, 24)
    assert block.crop_box(-1, 31) == (1792, 1792, 2048, 2048)
    with pytest.raises(ValueError):
        block.crop_box(32, 31)


@pytest.mark.parametrize('args', [(0, -1, 5, 4), (0, 32, 5, 4), (0, 0, -1, 4), (0, 0, 2, 8), (0, 0, 5, 3), (True, 0, 5, 4), (1.5, 0, 5, 4)])
def test_invalid_grid_is_rejected(args):
    with pytest.raises(ValueError):
        TileBlock.for_tile(*args)


def test_wrong_block_dimensions_are_not_silently_padded():
    block = TileBlock.for_tile(0, 0, 5, 4)
    stream = io.BytesIO()
    Image.new('RGBA', (256, 256)).save(stream, format='PNG')
    with pytest.raises(ValueError):
        block.extract_tile(stream.getvalue(), 0, 0)


def test_crop_preserves_intra_tile_gradient_and_transparency():
    import numpy as np
    rows, columns = np.indices((1024, 1024))
    pixels = np.stack((columns % 256, rows % 256, (columns + rows) % 256,
                       (columns * 7 + rows * 3) % 256), axis=-1).astype('uint8')
    stream = io.BytesIO()
    Image.fromarray(pixels).save(stream, format='PNG')
    block = TileBlock.for_tile(0, 0, 4, 4)
    for x, y in ((0, 0), (1, 2), (3, 3)):
        with Image.open(io.BytesIO(block.extract_tile(stream.getvalue(), x, y))) as tile:
            assert np.array_equal(np.asarray(tile), pixels[y*256:(y+1)*256, x*256:(x+1)*256])
