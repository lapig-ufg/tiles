import numpy as np
import pytest

from scripts.s2_biome_metrics import ndvi, rgb_training, score
from scripts.s2_biomes import SITES, cases, get, same_pass


def test_site_matrix():
    rows = list(cases())
    assert len(rows) == 12
    assert {(r['biome'], r['period']) for r in rows} == {(b, p) for b in SITES for p in ('DRY', 'WET')}
    assert {r['year'] for r in rows} == {2024, 2025}
    for biome in SITES:
        assert {r['z'] for r in rows if r['biome'] == biome} == {14, 15}


def test_match_requires_same_baseline_and_orbit():
    p = 'S2A_MSIL2A_20240809T133151_N0511_R081_T22KFG_20240809T182258'
    toa = p.replace('L2A', 'L1C').replace('182258', '165129')
    assert same_pass(p, toa)
    for field in ('S2A', '0511', '081', '22KFG', '133151'):
        assert not same_pass(p, toa.replace(field, 'XXX'))


def test_ndvi_handles_unsigned_input_and_missing_signal():
    out = ndvi(np.array([[1, 0, 3], [3, 0, 1]], dtype='uint16'))
    np.testing.assert_allclose(out, [-0.5, np.nan, 0.5])


def test_cloudy_scene_excluded():
    assert score(({}, None, None, None, np.zeros((2, 2), bool)), None) == {'pixels': 0}


def test_rgb_excludes_entire_holdout_biome():
    values = np.arange(6 * 1024).reshape(6, 32, 32)
    mask = np.ones((32, 32), bool)
    sample = ({'biome': 'Cerrado'}, values, None, values, mask)
    other = ({'biome': 'Pampa'}, values * 2, None, values, mask)
    assert rgb_training([sample, other], 'Pampa') == [[200, 300, 700], [3000, 2500, 2300]]
    with pytest.raises(ValueError):
        rgb_training([sample], 'Cerrado')


def test_no_s3():
    with pytest.raises(ValueError):
        get(None, 'https://sentinel-s2-l1c.s3.eu-central-1.amazonaws.com/tiles/abc', {}, 1024)
