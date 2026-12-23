from poc.gee_cache.grid import TileBlock
from poc.gee_cache.pixel_compare import compare_rgba


def compare_block(block: TileBlock, candidate: bytes, references: dict) -> dict:
    if not references:
        raise ValueError('A comparação exige pelo menos um tile de referência')
    normalized = set()
    for x, y in references:
        box = block.crop_box(x, y)
        if box in normalized:
            raise ValueError("Referências duplicadas após normalização horizontal")
        normalized.add(box)
    results = []
    for (x, y), reference in sorted(references.items()):
        result = compare_rgba(reference, block.extract_tile(candidate, x, y))
        results.append({'x': x, 'y': y, 'z': block.z, **result})
    sample_equivalent = all(result['identical'] for result in results)
    coverage = len(normalized) / (block.size * block.size)
    return {
        'sample_equivalent': sample_equivalent,
        'block_equivalent': sample_equivalent and coverage == 1,
        'coverage_fraction': coverage,
        'compared_tiles': len(results),
        'different_pixels': sum(result['different_pixels'] for result in results),
        'reference_bytes': sum(len(reference) for reference in references.values()),
        'candidate_bytes': len(candidate),
        'tiles': results,
    }
