"""Chaves em que as rotas de imagem guardam o que respondem a um pedido."""
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from app.api import imagery, layers
from app.cache.keys import SeasonKeys
from app.modules.bdc.offline_tiles import tile_key
from app.modules.bdc.service import validate_render_request

_GRID = r"(landsat|s2_harmonized)/([0-9]{1,8})/([0-9]{1,8})/([0-9]{1,2})"
_MOSAIC = re.compile("layers/" + _GRID)
_SCENE = re.compile("imagery/" + _GRID)
_BDC = re.compile(r"bdc/tiles/([^/]+)/([^/]+)/([0-9]{1,2})/([0-9]{1,8})/([0-9]{1,8})\.png")


@dataclass(frozen=True, slots=True)
class CachedImage:
    store: Literal["hybrid", "bdc"]
    keys: tuple[str, ...]  # A canônica primeiro; depois as legadas, na ordem em que a rota as lê.
    season: SeasonKeys | None = None  # Onde a rota procura a imagem da estação antes de gerá-la.


# Os modelos repetem os parâmetros, padrões e limites das assinaturas das rotas.
class _PointQuery(BaseModel):
    model_config = ConfigDict(extra="ignore")
    lon: float | None = Field(None, ge=-180, le=180)
    lat: float | None = Field(None, gt=-90, lt=90)
    half_window: int | None = Field(None, ge=250, le=40_000)


class _LandsatQuery(_PointQuery):
    period: str = "MONTH"
    year: int = layers.DEFAULT_YEAR
    month: int = layers.DEFAULT_MONTH
    visparam: str = "landsat-tvi-false"
    compositeMode: Literal["MOSAIC", "BEST_IMAGE", "MEDIAN"] | None = None
    provider: Literal["stac", "inspace"] | None = None
    campaign_id: str | None = None


class _SentinelQuery(_PointQuery):
    period: Literal["WET", "DRY", "MONTH"] = "WET"
    year: int = layers.DEFAULT_YEAR
    month: int = layers.DEFAULT_MONTH
    visparam: str = "tvi-red"
    provider: Literal["stac", "inspace"] | None = None
    campaign_id: str | None = None


class _SceneQuery(_PointQuery):
    imageId: str
    visparam: str | None = None
    provider: Literal["inspace"] | None = None


class _BdcQuery(BaseModel):
    model_config = ConfigDict(extra="ignore")
    profile: str
    quality: int = Field(90, ge=50, le=100)
    background: Literal["white", "black"] = "white"


async def _point(layer, x, y, z, params, **subject) -> CachedImage | None:
    from app.modules.inspace.service import point_request

    point = await point_request(layer=layer, x=x, y=y, z=z, lon=params.lon, lat=params.lat,
                                half_window=params.half_window, visparam=params.visparam, **subject)
    return None if point.key is None else CachedImage("hybrid", (point.key,))


async def _mosaic(layer, x, y, z, query) -> CachedImage | None:
    landsat = layer == "landsat"
    params = (_LandsatQuery if landsat else _SentinelQuery).model_validate(query)
    composite = params.compositeMode if landsat else None
    if params.provider == "inspace":
        return await _point(layer, x, y, z, params, composite=composite, period=params.period,
                            year=params.year, month=params.month)
    if params.provider == "stac":
        return None
    if landsat:
        composite, refusal = layers.landsat_composite(params.year, params.visparam, composite)
        if refusal is not None:
            return None
    # Fora da grade, o cálculo do geohash pela longitude pode não terminar.
    if max(x, y) >= 2 ** z:
        return None
    mosaic = await layers.mosaic_request(layer, x, y, z, params.period, params.year, params.month,
                                         params.visparam, composite)
    return CachedImage("hybrid", (mosaic.keys.png, *mosaic.keys.legacy_pngs), mosaic.keys.season)


async def _sentinel_visualization(name: str) -> bool:
    # O catálogo reúne as duas famílias; a entrada Landsat tem uma configuração por coleção, sem bandas.
    entry = (await imagery.get_visparams()).get(name)
    return entry is not None and "bands" in entry["visparam"]


async def _scene(layer, x, y, z, query) -> CachedImage | None:
    params = _SceneQuery.model_validate(query)
    # As rotas de cena só descobrem a visualização de outra família ao gerar a imagem.
    if params.provider == "inspace":
        image = await _point(layer, x, y, z, params, image_id=params.imageId)
        if layer == "s2_harmonized" and not await _sentinel_visualization(params.visparam or "tvi-red"):
            return None
        return image
    visparam, key = imagery.scene_request(layer, params.imageId, params.visparam, x, y, z)
    if layer == "landsat":
        # Levanta ValueError quando a visualização não tem configuração Landsat.
        await imagery._vis_param_for_landsat(visparam, params.imageId)
    elif not await _sentinel_visualization(visparam):
        return None
    return CachedImage("hybrid", (key,))


def _bdc(collection, item, z, x, y, query) -> CachedImage:
    params = _BdcQuery.model_validate(query)
    validate_render_request(collection, item, params.profile, x, y, z, "png",
                            params.quality, params.background)
    return CachedImage("bdc", (tile_key(collection, item, params.profile, z, x, y),))


def composed_image(path: str, tile: Mapping[str, object]) -> CachedImage | None:
    """Onde fica a imagem composta a partir de arquivos, cujo pedido não cabe em endereço e consulta."""
    from app.modules.cog.tiles import ComposedTile
    from app.modules.cog.tiles import tile_key as composed_key

    if path != "cog/tile":
        return None
    try:
        return CachedImage("bdc", (composed_key(ComposedTile.model_validate(tile)),))
    except ValueError:
        return None


async def cached_image(path: str, query: Mapping[str, object]) -> CachedImage | None:
    """Onde a rota de ``path`` guarda a imagem; ``None`` quando ela não a guarda ou recusaria o pedido.

    ``path`` é relativo à porta V2 e não leva consulta. Valor nulo equivale a parâmetro omitido.
    """
    from app.modules.inspace.service import _Refused

    if "?" in path or ".." in path:
        return None
    query = {name: value for name, value in query.items() if value is not None}
    if not all(isinstance(value, (str, int, float)) for value in query.values()):
        return None
    try:
        if found := _MOSAIC.fullmatch(path):
            return await _mosaic(found[1], int(found[2]), int(found[3]), int(found[4]), query)
        if found := _SCENE.fullmatch(path):
            return await _scene(found[1], int(found[2]), int(found[3]), int(found[4]), query)
        if found := _BDC.fullmatch(path):
            return _bdc(found[1], found[2], int(found[3]), int(found[4]), int(found[5]), query)
    except (HTTPException, ValueError, _Refused):
        return None
    return None
