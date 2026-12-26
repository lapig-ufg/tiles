"""Imagens de estação gravadas sob o mês do pedido continuam servindo no endereço da estação."""
import time
from contextlib import asynccontextmanager
from datetime import date

import fakeredis
import pytest
import pytest_asyncio

from app.api.layers import _build_periods
from app.cache import cache as facade
from app.cache.cache_hybrid import HybridTileCache
from app.cache.keys import build_tile_cache_keys
from tests.unit.test_cache_reliability import Storage

IMAGE = b'imagem antiga'


def keys(period='DRY', layer='landsat', composite_mode='BEST_IMAGE', year=2020, month=12):
    return build_tile_cache_keys(
        layer=layer, period=period, year=year, month=month, visparam='tvi', geohash='6vj',
        z=13, x=2974, y=4480, composite_mode=composite_mode)


def old_key(month, period='DRY', year=2020, suffix='_BEST_IMAGE', layer='landsat'):
    return f'{layer}_{period}_{year}_{month}_tvi{suffix}/6vj/13/2974_4480.png'


@pytest_asyncio.fixture
async def cache(monkeypatch):
    cache = HybridTileCache(redis_url='redis://fake:6379')
    cache.index = fakeredis.FakeAsyncRedis()

    @asynccontextmanager
    async def connection():
        yield cache.index

    monkeypatch.setattr(cache, '_get_redis', connection)
    monkeypatch.setattr(facade, 'tile_cache', cache)
    cache._s3_client = Storage()
    yield cache
    await cache.index.aclose()


async def store(cache, key, created='2026-05-20T10:00:00', ttl=3600, data=IMAGE, **fields):
    """Registro como o de produção: sem validade nem resumo do conteúdo, só com o prazo da chave."""
    name = 'tiles/aa/' + key
    cache._s3_client.objects[name] = {'Key': name, 'Body': data, 'Metadata': {}}
    await cache.index.hset('tile:' + key, mapping={
        's3_key': name, 'size': len(data), 'created': created, 'content_type': 'image/png',
        's3_synced': '1', **fields})
    if ttl:
        await cache.index.expire('tile:' + key, ttl)
    return name


@pytest.mark.parametrize('period', ['WET', 'DRY'])
def test_fim_da_estacao_e_o_do_periodo_consultado(period):
    assert keys(period).season.ended == date.fromisoformat(_build_periods(period, 2020, 1)['dtEnd'])


def test_produto_mensal_nao_procura_outros_meses():
    assert keys('MONTH', month=3).season is None


@pytest.mark.parametrize('layer, composite, suffix', [
    ('landsat', 'BEST_IMAGE', '_BEST_IMAGE'), ('landsat', None, ''), ('landsat', 'MOSAIC', '_MOSAIC'),
    ('s2_harmonized', None, ''),
])
@pytest.mark.asyncio
async def test_imagem_de_outro_mes_passa_a_atender_o_endereco_da_estacao(cache, layer, composite, suffix):
    wanted = keys(layer=layer, composite_mode=composite)
    name = await store(cache, old_key(5, suffix=suffix, layer=layer))
    assert await facade.aadopt_season(wanted)
    assert await cache.get_png(wanted.png) == IMAGE
    index = await cache.index.hgetall('tile:' + wanted.png)
    assert index[b's3_key'].decode() == name and index[b'created'] == b'2026-05-20T10:00:00'
    assert 3500 < float(index[b'expires_at']) - time.time() <= 3600
    assert 3500 < await cache.index.ttl('tile:' + wanted.png) <= 3600
    assert cache._s3_client.put_count == 0


@pytest.mark.asyncio
async def test_mosaico_e_melhor_imagem_nao_se_misturam(cache):
    await store(cache, old_key(5, suffix='_MOSAIC'))
    assert not await facade.aadopt_season(keys())


@pytest.mark.asyncio
async def test_prefere_a_gravacao_mais_recente(cache):
    await store(cache, old_key(9), created='2026-05-01T00:00:00')
    recente = await store(cache, old_key(5), created='2026-09-01T00:00:00')
    await facade.aadopt_season(keys())
    assert (await cache.index.hget('tile:' + keys().png, 's3_key')).decode() == recente


@pytest.mark.parametrize('created', ['2020-08-10T10:00:00', '2020-10-30T23:59:59', '', 'ontem'])
@pytest.mark.asyncio
async def test_imagem_anterior_ao_fim_da_estacao_nao_serve(cache, created):
    await store(cache, old_key(8), created=created)
    assert await cache.find_season(keys().season) is None
    assert not await facade.aadopt_season(keys())


@pytest.mark.parametrize('fields, ttl', [({}, None), ({'expires_at': '1'}, 3600), ({'expires_at': 'x'}, 3600),
                                         ({'s3_key': ''}, 3600)])
@pytest.mark.asyncio
async def test_registro_sem_validade_comprovada_nao_serve(cache, fields, ttl):
    await store(cache, old_key(8), ttl=ttl, **fields)
    assert not await facade.aadopt_season(keys())


@pytest.mark.asyncio
async def test_validade_registrada_prevalece_quando_menor(cache):
    limit = time.time() + 60
    await store(cache, old_key(8), expires_at=str(limit), content_sha256='abc')
    assert await facade.aadopt_season(keys())
    index = await cache.index.hgetall('tile:' + keys().png)
    assert float(index[b'expires_at']) == pytest.approx(limit) and index[b'content_sha256'] == b'abc'


@pytest.mark.asyncio
async def test_imagem_gravada_durante_a_procura_nao_e_substituida(cache, monkeypatch):
    await store(cache, old_key(8))
    find = cache.find_season

    async def gravada_no_intervalo(season):
        found = await find(season)
        await cache.index.hset('tile:' + keys().png, mapping={'s3_key': 'nova'})
        return found

    monkeypatch.setattr(cache, 'find_season', gravada_no_intervalo)
    assert await facade.aadopt_season(keys())
    assert await cache.index.hgetall('tile:' + keys().png) == {b's3_key': b'nova'}


@pytest.mark.asyncio
async def test_indice_fora_do_ar_equivale_a_nao_encontrar(cache, monkeypatch):
    async def fora(season):
        raise ConnectionError

    monkeypatch.setattr(cache, 'find_season', fora)
    assert not await facade.aadopt_season(keys())
