"""Gera o contrato entre a API de tiles e o tiles-edge (tiles-edge/testdata/contract.json).

O tiles-edge monta em Go as mesmas chaves de cache que a API de tiles monta em Python. Este arquivo é
a referência comum: tests/unit/test_tiles_edge_contract.py falha se a API mudar, e os testes
em Go falham se o tiles-edge não acompanhar.

Uso: python scripts/tiles_edge_contract.py
"""
import json
import random
import sys
from pathlib import Path
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parents[1]
CONTRACT = ROOT / 'tiles-edge' / 'testdata' / 'contract.json'


def _case(layer, x, y, z, **query):
    from app.cache.keys import build_tile_cache_keys
    from app.services.tile import tile2goehashBBOX

    geohash, _ = tile2goehashBBOX(x, y, z)
    keys = build_tile_cache_keys(
        layer=layer, period=query['period'], year=query['year'], month=query.get('month', 1),
        visparam=query['visparam'], geohash=geohash, z=z, x=x, y=y,
        composite_mode=query.get('compositeMode', 'BEST_IMAGE') if layer == 'landsat' else None,
    )
    return {'layer': layer, 'path': f'{z}/{x}/{y}?{urlencode(query)}', 'key': keys.png}


def build() -> dict:
    rng = random.Random(20261226)
    cases = [
        _case('landsat', 2900, 4400, 13, period='MONTH', year=2020, month=7,
              visparam='landsat-tvi-false', compositeMode='BEST_IMAGE'),
        _case('landsat', 2900, 4400, 13, period='WET', year=2020, visparam='landsat-tvi-true'),
        _case('landsat', 2900, 4400, 13, period='DRY', year=1985, month=9,
              visparam='landsat-tvi-ndvi', compositeMode='MOSAIC'),
        _case('s2_harmonized', 2900, 4400, 13, period='WET', year=2024, month=2, visparam='tvi-red'),
        _case('s2_harmonized', 2900, 4400, 13, period='MONTH', year=2024, month=12, visparam='tvi-ndvi'),
    ]
    # Cantos do mundo, linha do equador, Greenwich e limites exatos de célula do geohash.
    for z in (6, 8, 13, 18):
        n = 2 ** z
        for x in (0, 1, n // 2 - 1, n // 2, n // 4, n - 1):
            for y in (0, 1, n // 2 - 1, n // 2, n - 1):
                cases.append(_case('s2_harmonized', x, y, z, period='DRY', year=2022, visparam='tvi-rgb'))
    for _ in range(400):
        z = rng.randint(6, 18)
        cases.append(_case('landsat', rng.randrange(2 ** z), rng.randrange(2 ** z), z,
                           period=rng.choice(['WET', 'DRY', 'MONTH']), year=rng.randint(1985, 2026),
                           month=rng.randint(1, 12), visparam='landsat-tvi-agri',
                           compositeMode=rng.choice(['BEST_IMAGE', 'MOSAIC'])))
    return {'tiles': cases}


def dump(contract) -> str:
    return json.dumps(contract, ensure_ascii=False, indent=1) + '\n'


if __name__ == '__main__':
    sys.path.insert(0, str(ROOT))
    CONTRACT.write_text(dump(build()), encoding='utf-8')
    print(f'{CONTRACT.relative_to(ROOT)} atualizado')
