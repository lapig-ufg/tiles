import io

import pytest
from PIL import Image

from poc.gee_cache.experiment import run_experiment


def png(size):
    result = io.BytesIO()
    Image.new('RGBA', (size, size), (17, 24, 31, 255)).save(result, format='PNG')
    return result.getvalue()


def test_experiment_compares_same_tiles_and_records_separate_timings():
    calls = []
    def baseline(x, y, z):
        calls.append(('tile', x, y, z))
        return png(256)
    def block(grid):
        calls.append(('block', grid.size))
        return png(grid.size * 256)
    result = run_experiment([(x, y) for x in range(3) for y in range(3)], 15, baseline, block)
    assert len(calls) == 11
    assert [r['size'] for r in result['blocks']] == [4, 8]
    assert all(r['comparison']['sample_equivalent'] for r in result['blocks'])
    assert all(not r['comparison']['block_equivalent'] for r in result['blocks'])
    assert result['baseline']['seconds'] >= 0
    assert result['eecu_hours'] is None


def test_failure_stops_without_retry_or_next_strategy():
    calls = []
    def fail(*args):
        calls.append(args)
        raise RuntimeError('quota')
    with pytest.raises(RuntimeError, match='quota'):
        run_experiment([(0, 0)], 15, fail, fail)
    assert len(calls) == 1


@pytest.mark.parametrize('tiles', [[], [(0, 0)] * 2, [(0, 0), (4, 0)], [(x, 0) for x in range(10)]])
def test_invalid_sample_is_rejected_before_any_request(tiles):
    def forbidden(*args):
        pytest.fail('request before validation')
    with pytest.raises(ValueError):
        run_experiment(tiles, 15, forbidden, forbidden)


def test_pixel_divergence_prevents_larger_block_request():
    calls = []
    def different(block):
        calls.append(block.size)
        result = io.BytesIO()
        Image.new('RGBA', (block.size * 256, block.size * 256), (1, 2, 3, 255)).save(result, format='PNG')
        return result.getvalue()
    result = run_experiment([(0, 0)], 15, lambda *args: png(256), different)
    assert calls == [4]
    assert not result['blocks'][0]['comparison']['sample_equivalent']
