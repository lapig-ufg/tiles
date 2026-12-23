import numpy as np
import pytest

from scripts.compare_bdc_archive import Archive, compare


def test_comparison_distinguishes_empty_masks_and_rgb_errors():
    a = np.array([[[0, 0, 0, 255], [1, 2, 3, 0]]], dtype=np.uint8)
    b = a[:, ::-1].copy()
    result = compare(a, b)
    assert (result['valid'], result['mask'], result['empty'], result['exact']) == (0, 2, 1, 0)
    b[0, 0] = [255, 2, 1, 255]
    result = compare(a, b)
    assert (result['valid'], result['mask'], result['abs'], result['squared']) == (1, 1, 258, 65030)
    assert compare(a, a)['exact'] == 1
    with pytest.raises(ValueError):
        compare(a, b[:, :1])


def test_archive_requires_continuous_ranges_from_one_version(tmp_path):
    archive = Archive(tmp_path)
    left, right = tmp_path / 'left.json', tmp_path / 'right.json'
    left.with_suffix('.body').write_bytes(b'abc')
    right.with_suffix('.body').write_bytes(b'cdef')
    archive.ranges['scene'] = [(0, 2, 6, 'a', left), (2, 5, 6, 'a', right)]
    assert archive.request('scene', byte_range='bytes=1-4')[1] == b'bcde'
    for span in [(2, 5, 6, 'b', right), (4, 5, 6, 'a', right)]:
        archive.ranges['scene'][1] = span
        with pytest.raises(FileNotFoundError):
            archive.request('scene', byte_range='bytes=1-4')
