import io

from PIL import Image

from poc.gee_cache.benchmark import compare_block
from poc.gee_cache.grid import TileBlock


def encoded(image):
    output = io.BytesIO()
    image.save(output, format='PNG')
    return output.getvalue()


def test_block_comparison_reports_mismatch_without_approving_candidate():
    block = TileBlock.for_tile(0, 0, 3, 4)
    candidate = encoded(Image.new('RGBA', (1024, 1024), (1, 2, 3, 255)))
    references = {(0, 0): encoded(Image.new('RGBA', (256, 256), (1, 2, 3, 255))),
                  (1, 1): encoded(Image.new('RGBA', (256, 256), (1, 2, 4, 255)))}
    result = compare_block(block, candidate, references)
    assert result['sample_equivalent'] is False
    assert result['different_pixels'] == 65536
    assert result['compared_tiles'] == 2
    assert result['reference_bytes'] == sum(map(len, references.values()))
    assert result['candidate_bytes'] == len(candidate)


def test_empty_sample_cannot_pass_equivalence():
    import pytest
    with pytest.raises(ValueError):
        compare_block(TileBlock.for_tile(0, 0, 3, 4), b'', {})


def test_matching_sample_does_not_claim_full_block_equivalence():
    block = TileBlock.for_tile(0, 0, 3, 4)
    candidate = encoded(Image.new('RGBA', (1024, 1024), 'red'))
    result = compare_block(block, candidate, {(0, 0): encoded(Image.new('RGBA', (256, 256), 'red'))})
    assert result['sample_equivalent'] is True
    assert result['block_equivalent'] is False
    assert result['coverage_fraction'] == 1 / 16


def test_full_reference_coverage_can_establish_block_equivalence():
    block = TileBlock.for_tile(0, 0, 3, 4)
    tile = encoded(Image.new('RGBA', (256, 256), 'red'))
    result = compare_block(block, encoded(Image.new('RGBA', (1024, 1024), 'red')),
                           {(x, y): tile for x in range(4) for y in range(4)})
    assert result['block_equivalent'] is True


def test_wrapped_duplicate_references_are_rejected():
    import pytest
    block = TileBlock.for_tile(0, 0, 3, 4)
    tile = encoded(Image.new('RGBA', (256, 256), 'red'))
    with pytest.raises(ValueError):
        compare_block(block, encoded(Image.new('RGBA', (1024, 1024), 'red')),
                      {(0, 0): tile, (8, 0): tile})
