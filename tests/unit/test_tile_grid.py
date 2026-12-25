import pytest

from app.services.tile import tile2goehashBBOX
from tests.unit.test_cache_presence import DRY, USER, client, render, world

__all__ = ['client', 'world']

OUTSIDE = ['8192/4480/13', '2974/8192/13', '-1/4480/13', '2974/-1/13', '10000000000000000/4480/13']
QUERIES = {'landsat': DRY, 's2_harmonized': {'period': 'DRY', 'year': 2020}}


@pytest.mark.parametrize('x, y, z', [(8192, 0, 13), (0, 8192, 13), (-1, 0, 13), (0, -1, 13), (10**16, 0, 13)])
def test_conversao_recusa_bloco_fora_da_grade(x, y, z):
    with pytest.raises(ValueError):
        tile2goehashBBOX(x, y, z)


def test_conversao_aceita_os_cantos_da_grade():
    assert tile2goehashBBOX(0, 0, 13)[1]['w'] <= -180 + 1e-6
    assert tile2goehashBBOX(8191, 8191, 13)[1]['e'] >= 180 - 1.5


@pytest.mark.parametrize('block', OUTSIDE)
@pytest.mark.parametrize('layer', ['landsat', 's2_harmonized'])
def test_rota_de_mosaico_recusa_bloco_fora_da_grade(client, world, layer, block):
    response = render(client, f'layers/{layer}/{block}', QUERIES[layer], USER)
    assert response.status_code == 400
    assert not world.builds
