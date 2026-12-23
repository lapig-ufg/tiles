import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

import fakeredis
import pytest
from fastapi import FastAPI, Response
from fastapi.testclient import TestClient

from app.middleware.tile_cache_headers import PUBLIC_TILE, TileCacheHeaders


@pytest.mark.parametrize("path, status, headers, expected", [
    ("/api/layers/landsat/1/1/1", 200, {}, PUBLIC_TILE),
    ("/api/imagery/landsat/1/1/1", 200, {}, PUBLIC_TILE),
    ("/api/aggregation/megatile/landsat/1/1/1", 200, {}, PUBLIC_TILE),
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

    assert asyncio.run(scenario()) == [b"gee:admission:policy", b"gee:sa:assignments:w1", b"tile:vigente"]
