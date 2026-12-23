import time
from collections.abc import Callable, Sequence

from poc.gee_cache.benchmark import compare_block
from poc.gee_cache.grid import TileBlock


def run_experiment(
    tiles: Sequence[tuple[int, int]],
    zoom: int,
    fetch_tile: Callable[[int, int, int], bytes],
    fetch_block: Callable[[TileBlock], bytes],
) -> dict:
    if not 1 <= len(tiles) <= 9:
        raise ValueError('A amostra exige entre um e nove tiles')
    blocks = [TileBlock.for_tile(*tiles[0], zoom, size) for size in (4, 8)]
    normalized = set()
    for x, y in tiles:
        boxes = tuple(block.crop_box(x, y) for block in blocks)
        if boxes in normalized:
            raise ValueError('A amostra contém tiles duplicados')
        normalized.add(boxes)
    references = {}
    baseline_seconds = 0.0
    for x, y in tiles:
        start = time.perf_counter()
        references[x, y] = fetch_tile(x, y, zoom)
        baseline_seconds += time.perf_counter() - start
    results = []
    for block in blocks:
        start = time.perf_counter()
        candidate = fetch_block(block)
        fetch_seconds = time.perf_counter() - start
        start = time.perf_counter()
        comparison = compare_block(block, candidate, references)
        compare_seconds = time.perf_counter() - start
        results.append({
            'size': block.size,
            'fetch_seconds': fetch_seconds,
            'comparison_seconds': compare_seconds,
            'comparison': comparison,
        })
        if not comparison['sample_equivalent']:
            break
    return {
        'baseline': {'seconds': baseline_seconds, 'tiles': len(references)},
        'blocks': results,
        'eecu_hours': None,
    }
