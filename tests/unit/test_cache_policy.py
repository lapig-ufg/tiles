import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

import fakeredis
import pytest
from fastapi import FastAPI, Response
from fastapi.testclient import TestClient

from app.core.tile_response import TILE_CACHE_CONTROL
from app.middleware.tile_cache_headers import TileCacheHeaders


@pytest.mark.parametrize("path, status, headers, expected", [
    ("/api/layers/landsat/1/1/1", 200, {}, TILE_CACHE_CONTROL),
    ("/api/imagery/landsat/1/1/1", 200, {}, TILE_CACHE_CONTROL),
    ("/api/aggregation/megatile/landsat/1/1/1", 200, {}, TILE_CACHE_CONTROL),
    ("/api/layers/stac/1/1/1", 200, {"Cache-Control": "private, no-store"}, "private, no-store"),
    ("/api/layers/landsat/1/1/1", 503, {}, None),
    ("/api/cache/stats", 200, {}, None),
    ("/internal/profiles", 200, {}, None),
])
def test_cache_publico_so_para_imagem_entregue(path, status, headers, expected):
    app = FastAPI()

    @app.get("/{rest:path}")
    def answer():
        return Response(b"x", status, headers, "image/png")

    app.add_middleware(TileCacheHeaders)
    assert TestClient(app).get(path).headers.get("cache-control") == expected


def test_proxy_nao_sobrepoe_a_politica_de_cache():
    for name in ("config/swarm/prod.compose.yml", "config/traefik/traefik-optimized.yml", "config/nginx/nginx.conf",
                 "docker/prod/haproxy.cfg", "docker/prod/app-container-traefik-optimized.json"):
        text = Path(name).read_text()
        assert "cache-headers-tiles" not in text and "immutable" not in text, name


def test_limpeza_preserva_o_controle_do_earth_engine(monkeypatch):
    from app.tasks import cleanup_tasks

    async def scenario():
        redis = fakeredis.FakeAsyncRedis()

        @asynccontextmanager
        async def connection():
            yield redis

        monkeypatch.setattr(cleanup_tasks.tile_cache, "_get_redis", connection)
        await redis.set("tile:vencendo", "1", ex=60)
        await redis.set("tile:vigente", "1", ex=5 * 86400)
        await redis.set("gee:admission:policy", "1")
        await redis.set("gee:sa:assignments:w1", "1", ex=60)
        stats = cleanup_tasks.CleanupStats()
        found = await cleanup_tasks._find_expired_redis_keys(stats)
        await cleanup_tasks._cleanup_redis_entries(stats, found)
        return sorted(await redis.keys("*"))

    assert asyncio.run(scenario()) == [b"gee:admission:policy", b"gee:sa:assignments:w1", b"tile:vencendo",
                                       b"tile:vigente"]


def test_objeto_ainda_valido_sem_indice_nao_e_orfao(monkeypatch):
    from datetime import datetime, timedelta, timezone

    from app.tasks import cleanup_tasks

    now = datetime.now(timezone.utc)
    valid, expired = str(now.timestamp() + 3600), str(now.timestamp() - 1)
    objects = {
        "tiles/aa/indexado": (now, {"expires_at": expired}),
        "tiles/aa/valido": (now, {"expires_at": valid}),
        "tiles/aa/vencido": (now, {"expires_at": expired}),
        "tiles/aa/sem-data-recente": (now - timedelta(days=364), {}),
        "tiles/aa/sem-data-antigo": (now - timedelta(days=401), {}),
        "tiles/aa/ilegivel": (now - timedelta(days=90), {"expires_at": "x"}),
        "bdc/outro": (now - timedelta(days=900), {}),
    }

    class S3:
        async def head_object(self, Bucket, Key):
            return {"Metadata": objects[Key][1]}

    async def scenario():
        redis = fakeredis.FakeAsyncRedis()

        @asynccontextmanager
        async def connection():
            yield redis

        monkeypatch.setattr(cleanup_tasks.tile_cache, "_get_redis", connection)
        await redis.set("tile:indexado", "1")
        return [key for key, (modified, _) in objects.items()
                if await cleanup_tasks._is_orphaned_object(S3(), {"Key": key, "LastModified": modified})]

    assert asyncio.run(scenario()) == ["tiles/aa/vencido", "tiles/aa/sem-data-antigo"]


def test_limpeza_de_pontos_so_alcanca_os_tiles_pedidos(monkeypatch):
    from unittest.mock import AsyncMock

    from app.cache.cache_hybrid import HybridTileCache

    wanted, neighbour = (f"landsat_WET_2020_0_x/6g/12/5_{y}.png" for y in (7, 70))

    async def scenario():
        cache = HybridTileCache()
        redis = fakeredis.FakeAsyncRedis()

        @asynccontextmanager
        async def connection():
            yield redis

        monkeypatch.setattr(cache, "_get_redis", connection)
        remove = AsyncMock()
        monkeypatch.setattr(cache, "_batch_delete_from_s3", remove)
        for key in (wanted, neighbour):
            await redis.hset("tile:" + key, "s3_key", "tiles/aa/" + key)
            cache._update_local_cache(key, b"x")
        assert await cache.clear_tiles({(12, 5, 7)}) == 1
        remove.assert_awaited_once_with(["tiles/aa/" + wanted])
        return list(cache.local_cache), await redis.keys("*")

    assert asyncio.run(scenario()) == ([neighbour], [("tile:" + neighbour).encode()])


def test_preparo_da_mesma_campanha_nao_comeca_duas_vezes(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.api import cache as routes

    campaign = {"_id": "c", "visParamsEnable": ["a"]}
    queued = []

    class Campaigns:
        find_one = AsyncMock(return_value=campaign)
        update_one = AsyncMock()

        async def find_one_and_update(self, query, change):
            assert query["_id"] == "c"
            if campaign.get("caching_status") == "in_progress":
                return None
            campaign.update(change["$set"])
            return campaign

    points = SimpleNamespace(count_documents=AsyncMock(return_value=3))
    monkeypatch.setattr(routes, "get_campaigns_collection", AsyncMock(return_value=Campaigns()))
    monkeypatch.setattr(routes, "get_points_collection", AsyncMock(return_value=points))
    monkeypatch.setattr(routes.cache_campaign, "delay",
                        lambda *args, **kwargs: queued.append(args) or SimpleNamespace(id="t"))
    request = routes.CacheCampaignRequest(campaign_id="c")

    async def scenario():
        return [(await routes.start_campaign_cache(request)).status for _ in range(2)]

    assert asyncio.run(scenario()) == ["started", "already_running"]
    assert len(queued) == 1
