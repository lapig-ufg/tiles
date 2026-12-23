import io
import pytest
from PIL import Image
from poc.gee_cache.pixel_compare import compare_rgba


def png(color, level=6, size=(256, 256)):
    stream = io.BytesIO()
    Image.new('RGBA', size, color).save(stream, format='PNG', compress_level=level)
    return stream.getvalue()


def test_compression_does_not_change_pixel_identity():
    assert compare_rgba(png('red', 0), png('red', 9))['identical']


def test_alpha_difference_is_not_ignored():
    result = compare_rgba(png((0, 0, 0, 0)), png((0, 0, 0, 255)))
    assert not result['identical']
    assert result['different_pixels'] == 65536
    assert result['different_alpha'] == 65536
    assert result['max_error'] == 255


def test_dimension_mismatch_is_rejected():
    with pytest.raises(ValueError):
        compare_rgba(png('red'), png('red', size=(128, 128)))
