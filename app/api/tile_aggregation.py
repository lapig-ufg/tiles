"""Agregação de recortes públicos já disponíveis no cache de camadas."""
import asyncio
import hashlib
import io
import json
import math
import time
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, HTTPException, Path, Query, Response
from PIL import Image
from pydantic import BaseModel, Field, StrictInt

from app.cache.cache_hybrid import tile_cache
from app.cache.errors import TileLockUnavailable
from app.cache.keys import build_tile_cache_keys
from app.cache.sync_cache import InvalidTileError, validate_offline_image
from app.core.config import logger
from app.services.tile import latlon_to_tile, tile2goehashBBOX

router = APIRouter(prefix="/aggregation", tags=["Agregação de Tiles"])
Layer = Literal["landsat", "s2_harmonized"]
Period = Literal['WET', 'DRY', 'MONTH']
Composition = Literal['MOSAIC', 'BEST_IMAGE']
PROFILES = {
    'landsat': ('landsat-tvi-false', 'landsat-tvi-true', 'landsat-tvi-agri', 'landsat-tvi-ndvi'),
    's2_harmonized': ('tvi-red', 'tvi-green', 'tvi-rgb', 'tvi-ndvi'),
}
PAGE = 16
TTL = 900
CAPACITY = asyncio.Semaphore(2)


class RegionBounds(BaseModel):
    north: float = Field(ge=-85.051128, le=85.051128)
    south: float = Field(ge=-85.051128, le=85.051128)
    east: float = Field(ge=-180, le=180)
    west: float = Field(ge=-180, le=180)


class SpriteSheetRequest(BaseModel):
    layer: Layer
    provider: None = None
    period: Period | None = None
    month: int | None = Field(default=None, ge=1, le=12)
    visparam: str | None = None
    composite_mode: Composition | None = Field(default=None, alias='compositeMode')
    region: RegionBounds
    years: list[StrictInt] = Field(min_length=1, max_length=64)
    zoom: int = Field(ge=6, le=18)


class SpriteSheetResponse(BaseModel):
    sprite_id: str
    status: str
    tiles_count: int
    estimated_size_mb: float


def _years(years):
    if (not years or len(years) != len(set(years))
            or any(not 1972 <= year <= datetime.now(timezone.utc).year for year in years)):
        raise HTTPException(400, "Anos repetidos ou fora da faixa de aquisição")


def _plan(layer, x, y, z, width, height, years, limit, period, month, visparam, mode):
    _years(years)
    if (min(x, y) < 0 or x + width > 2 ** z or y + height > 2 ** z
            or width * height * len(years) > limit):
        raise HTTPException(400, "Região ou quantidade de recortes inválida")
    landsat = layer == 'landsat'
    if visparam is not None and visparam not in PROFILES[layer]:
        raise HTTPException(400, 'Perfil incompatível com a camada')
    if mode and not landsat:
        raise HTTPException(400, 'Composição exclusiva do Landsat')
    period = period or ('MONTH' if landsat else 'WET')
    month = month or datetime.now(timezone.utc).month
    visparam = visparam or PROFILES[layer][0]
    mode = (mode or 'BEST_IMAGE') if landsat else None
    return [[layer, col, row, z, year, month, period, visparam, mode] for year in years
            for row in range(y, y + height) for col in range(x, x + width)]


async def _fetch_tile(layer, x, y, z, year, month, period, visparam, mode):
    keys = build_tile_cache_keys(
        layer=layer, period=period, year=year, month=month, visparam=visparam,
        geohash=tile2goehashBBOX(x, y, z)[0], z=z, x=x, y=y,
        composite_mode=mode,
    )
    for key in (keys.png, *keys.legacy_pngs):
        data = await tile_cache.get_png(key)
        if not data and key == keys.png and keys.season and await tile_cache.adopt_season(key, keys.season):
            data = await tile_cache.get_png(key)
        if data:
            return data
    raise HTTPException(409, "Recorte indisponível. Prepare a camada antes de agregar.")


def _compose(tiles, columns):
    image = Image.new('RGBA', (256 * columns, 256 * math.ceil(len(tiles) / columns)))
    for i, data in enumerate(tiles):
        try:
            validate_offline_image(data)
            with Image.open(io.BytesIO(data)) as tile:
                if tile.size != (256, 256):
                    raise ValueError()
                image.paste(tile.convert('RGBA'), (i % columns * 256, i // columns * 256))
        except (InvalidTileError, ValueError, OSError) as exc:
            raise HTTPException(409, "Recorte sem pixels válidos ou corrompido") from exc
    output = io.BytesIO()
    image.save(output, 'PNG')
    return output.getvalue()


async def _sheet(plan, columns):
    async with CAPACITY:
        tiles = []
        for start in range(0, len(plan), 4):
            tiles.extend(await asyncio.gather(*(_fetch_tile(*cell) for cell in plan[start:start + 4])))
        # A composição perde a validade se qualquer imagem de origem mudar.
        fingerprint = hashlib.sha256(bytes([columns]) + b''.join(hashlib.sha256(t).digest() for t in tiles)).hexdigest()
        key = 'aggregates/v2/' + fingerprint + '.png'
        data = await tile_cache.get_png(key)
        if data:
            return data, 'HIT'
        data = await asyncio.to_thread(_compose, tiles, columns)
        if len(data) <= tile_cache.MAX_TILE_BYTES:
            await tile_cache.set_png(key, data, ttl=TTL)
        return data, 'MISS'


@router.get('/megatile/{layer}/{x}/{y}/{z}', response_class=Response)
async def get_megatile(layer: Layer, x: int, y: int, z: int = Path(ge=6, le=18),
                       years: str = Query(max_length=319, pattern=r'^\d{4}(,\d{4})*$'),
                       size: int = Query(2, ge=1, le=8),
                       period: Period | None = None, month: int | None = Query(None, ge=1, le=12),
                       visparam: str | None = None, provider: None = Query(None),
                       composite_mode: Composition | None = Query(None, alias='compositeMode')):
    plan = _plan(layer, x, y, z, size, size, list(map(int, years.split(','))), 64,
                 period, month, visparam, composite_mode)
    data, hit = await _sheet(plan, size)
    return Response(data, media_type='image/png', headers={'X-Cache': hit, 'X-Megatile': 'true'})


def _key(sprite_id):
    return 'sprite/v3/' + sprite_id


async def _generate_sprite_sheet(sprite_id, plan):
    key = _key(sprite_id)
    try:
        async with tile_cache.tile_lock(key):
            current = await tile_cache.get_meta(key)
            if current and current['status'] == 'completed' and current['expires'] > time.time():
                return
            try:
                pages = []
                for start in range(0, len(plan), PAGE):
                    cells = plan[start:start + PAGE]
                    data, _ = await _sheet(cells, min(4, len(cells)))
                    pages.append({'url': f'/api/aggregation/sprites/{sprite_id}/{len(pages)}.png',
                                  'columns': min(4, len(cells)), 'cells': cells,
                                  'sha256': hashlib.sha256(data).hexdigest()})
                await tile_cache.set_meta(key, dict(status='completed', pages=pages, url=pages[0]['url'],
                                                    expires=time.time() + TTL), ttl=TTL)
            except Exception:
                logger.warning('Agregação de recortes indisponível')
                await tile_cache.set_meta(key, dict(status='failed', expires=time.time() + TTL), ttl=TTL)
    except TileLockUnavailable:
        return


async def _invalidate(sprite_id, entry):
    key = _key(sprite_id)
    try:
        async with tile_cache.tile_lock(key):
            if await tile_cache.get_meta(key) == entry:
                await tile_cache.set_meta(key, dict(status='failed', expires=time.time() + TTL), ttl=TTL)
    except TileLockUnavailable as exc:
        raise HTTPException(503, 'Composição ocupada') from exc


@router.post('/sprites/generate', status_code=202, response_model=SpriteSheetResponse)
async def generate_sprite_sheet(body: SpriteSheetRequest, background_tasks: BackgroundTasks):
    region = body.region
    if region.south >= region.north or region.west >= region.east:
        raise HTTPException(400, 'Extensão geográfica inválida')
    x, bottom = latlon_to_tile(region.south, region.west, body.zoom)
    right, y = latlon_to_tile(region.north, region.east, body.zoom)
    right = min(right, 2 ** body.zoom - 1)
    plan = _plan(body.layer, x, y, body.zoom, right - x + 1, bottom - y + 1, body.years, 1000,
                 body.period, body.month, body.visparam, body.composite_mode)
    sprite_id = hashlib.sha256(json.dumps(plan).encode()).hexdigest()
    key = _key(sprite_id)
    try:
        async with tile_cache.tile_lock(key):
            current = await tile_cache.get_meta(key)
            if not current or current['expires'] <= time.time() or current['status'] == 'failed':
                current = dict(status='generating', expires=time.time() + 120)
                await tile_cache.set_meta(key, current, ttl=120)
                background_tasks.add_task(_generate_sprite_sheet, sprite_id, plan)
    except TileLockUnavailable as exc:
        raise HTTPException(503, 'Composição ocupada') from exc
    return SpriteSheetResponse(sprite_id=sprite_id, status=current['status'],
                               tiles_count=len(plan), estimated_size_mb=len(plan) * 0.1)


@router.get('/sprites/{sprite_id}/status')
async def sprite_status(sprite_id: str = Path(pattern='^[0-9a-f]{64}$')):
    entry = await tile_cache.get_meta(_key(sprite_id))
    if not entry or entry['expires'] <= time.time():
        raise HTTPException(404, 'Composição expirada ou inexistente')
    return entry


@router.get('/sprites/{sprite_id}/{page}.png', response_class=Response)
async def sprite_page(sprite_id: str = Path(pattern='^[0-9a-f]{64}$'), page: int = Path(ge=0)):
    entry = await sprite_status(sprite_id)
    if page >= len(entry.get('pages', [])):
        raise HTTPException(404, 'Página indisponível')
    item = entry['pages'][page]
    try:
        data, hit = await _sheet(item['cells'], item['columns'])
        if hashlib.sha256(data).hexdigest() != item['sha256']:
            raise HTTPException(409, 'As imagens de origem mudaram')
    except HTTPException as exc:
        if exc.status_code == 409:
            await _invalidate(sprite_id, entry)
        raise
    return Response(data, media_type='image/png', headers={'X-Cache': hit})
