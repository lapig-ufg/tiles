"""
Endpoints de catálogo e preview por imagem individual.

- GET /{layer}/catalog  → lista imagens disponíveis (catálogo)
- GET /{layer}/{x}/{y}/{z} → tile XYZ de uma imagem individual (por imageId)
"""
from __future__ import annotations

import asyncio
import math
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Any, Dict, Literal, Optional

import ee
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from app.campaign import maps as campaign_maps
from app.cache.cache import (
    aget_meta as get_meta,
    aset_meta as set_meta,
    aget_png as get_png,
    aset_png as set_png,
    atile_lock as tile_lock,
)
from app.caller import submit
from app.core.config import logger, settings
from app.core.errors import tile_error_response
from app.core.tile_response import tile_png_response
from app.core.gee_admission import GoogleAdmissionError
from app.core.gee_auth import ensure_gee_initialized
from app.core.metrics import observe_cache_hit
from app.middleware.rate_limiter import limit_imagery
from app.core.gee_pool import gee_retry
from app.models.vis_params import VISPARAM_PATTERN
from app.modules.bdc.encoding import Encoding
from app.utils.ee_compute import compute_value
from app.utils.ee_tile_fetch import fetch_tile_with_rotation
from app.utils.http import EarthEngineRateLimitedError
from app.v2.gateway import REFRESHED_HEADERS, refresh_requested
from app.visualization.indices import resolve_visualization
from app.visualization.vis_params_db import get_landsat_vis_params_async
from app.visualization.vis_params_loader import get_visparams, generate_landsat_list

# --------------------------------------------------------------------------- #
# Constantes                                                                   #
# --------------------------------------------------------------------------- #

CATALOG_TTL = 12 * 3600          # 12 horas para cache de catálogo
# Coordenada, raio e datas livres dão chaves sem fim; cada resposta ocupa até cerca de 44 KB.
CATALOG_MAX_ENTRIES = 5_000
LAYERS = {"s2_harmonized", "landsat"}
MAX_DATE_RANGE_DAYS = 540        # 18 meses
# O imageId vai para ee.Image com a credencial do serviço, que também lê assets privados: só o catálogo
# público de cada camada é aceito.
IMAGE_ID_PATTERNS = {
    "s2_harmonized": re.compile(r"COPERNICUS/S2(?:_[A-Z_]+)?/[A-Za-z0-9_\-]+"),
    "landsat": re.compile(r"LANDSAT/L[A-Z]0[1-9]/C02/T[12](?:_[A-Z0-9]+)?/[A-Za-z0-9_\-]+"),
}
MIN_ZOOM, MAX_ZOOM = 3, 18

# Propriedades por coleção
S2_CLOUD_PROP = "CLOUDY_PIXEL_PERCENTAGE"
S2_EXTRA_PROPS = ["SPACECRAFT_NAME", "MGRS_TILE"]

LANDSAT_CLOUD_PROP = "CLOUD_COVER_LAND"
LANDSAT_EXTRA_PROPS = ["SPACECRAFT_ID", "WRS_PATH", "WRS_ROW", "CLOUD_COVER", "CLOUD_COVER_LAND"]
# Em operação ao mesmo tempo desde 2021; a tabela de anos fica com um só, como convém ao mosaico.
CONCURRENT_LANDSAT = {"LANDSAT/LC08/C02/T1_L2", "LANDSAT/LC09/C02/T1_L2"}

router = APIRouter()
ee_executor = ThreadPoolExecutor(max_workers=settings.MAX_WORKERS_EE)

# --------------------------------------------------------------------------- #
# Validação / utilidades                                                       #
# --------------------------------------------------------------------------- #

def _validate_layer(layer: str) -> None:
    if layer not in LAYERS:
        raise HTTPException(400, f"Layer inválida. Use: {sorted(LAYERS)}")


def _validate_coord(lat: float, lon: float) -> None:
    if not (-90 <= lat <= 90):
        raise HTTPException(400, f"lat fora do intervalo [-90, 90]: {lat}")
    if not (-180 <= lon <= 180):
        raise HTTPException(400, f"lon fora do intervalo [-180, 180]: {lon}")


def _validate_date_range(start: str, end: str) -> tuple[datetime, datetime]:
    try:
        dt_start = datetime.strptime(start, "%Y-%m-%d")
        dt_end = datetime.strptime(end, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(400, "Formato de data inválido. Use YYYY-MM-DD")
    if dt_start >= dt_end:
        raise HTTPException(400, "start deve ser anterior a end")
    delta = (dt_end - dt_start).days
    if delta > MAX_DATE_RANGE_DAYS:
        raise HTTPException(400, f"Intervalo máximo é {MAX_DATE_RANGE_DAYS} dias ({delta} fornecido)")
    return dt_start, dt_end


def _validate_image_id(layer: str, image_id: str) -> str:
    if not IMAGE_ID_PATTERNS[layer].fullmatch(image_id):
        raise HTTPException(400, "imageId não pertence ao catálogo desta camada")
    return image_id


def _normalize_coord(val: float) -> float:
    return round(val, 5)


def _sanitize_image_id(image_id: str) -> str:
    """Substitui / por __ para usar como parte de chave de cache."""
    return image_id.replace("/", "__")


def _point_to_region(lat: float, lon: float, buffer_meters: int) -> ee.Geometry:
    return ee.Geometry.Point([lon, lat]).buffer(buffer_meters)


def _check_zoom(z: int) -> None:
    if not (MIN_ZOOM <= z <= MAX_ZOOM):
        raise HTTPException(400, f"Zoom deve estar entre {MIN_ZOOM}-{MAX_ZOOM}")


# --------------------------------------------------------------------------- #
# Cache keys                                                                   #
# --------------------------------------------------------------------------- #

def _catalog_cache_key(
    layer: str, lat: float, lon: float, buffer_meters: int,
    start: str, end: str, sort: str, max_cloud: int,
    limit: int, offset: int,
) -> str:
    return (
        f"catalog:{layer}:{lat:.5f}_{lon:.5f}:"
        f"buf{buffer_meters}:{start}_{end}:"
        f"sort{sort}:mc{max_cloud}:l{limit}:o{offset}"
    )


def _tile_cache_key(layer: str, image_id: str, visparam: str, x: int, y: int, z: int) -> str:
    safe_id = _sanitize_image_id(image_id)
    return f"img_tile:{layer}:{safe_id}:{visparam}/{z}/{x}_{y}.png"


def _tile_meta_key(layer: str, image_id: str, visparam: str) -> str:
    safe_id = _sanitize_image_id(image_id)
    return f"img_meta:{layer}:{safe_id}:{visparam}"


def scene_request(layer: str, image_id: str, visparam: str | None,
                  x: int, y: int, z: int) -> tuple[str, str]:
    """Valida o pedido de cena e resolve a visualização efetiva e a chave da imagem."""
    _validate_layer(layer)
    _check_zoom(z)
    _validate_image_id(layer, image_id)

    # Default visparam por layer
    if visparam is None:
        visparam = "tvi-red" if layer == "s2_harmonized" else "landsat-tvi-false"
    elif not VISPARAM_PATTERN.fullmatch(visparam):
        raise HTTPException(400, "visparam inválido")

    return visparam, _tile_cache_key(layer, image_id, visparam, x, y, z)


# --------------------------------------------------------------------------- #
# EE builders — catálogo (async via REST API)                                  #
# --------------------------------------------------------------------------- #

async def _list_s2_catalog(
    region: ee.Geometry, start: str, end: str,
    sort: str, max_cloud: int, limit: int, offset: int,
) -> dict:
    """Lista imagens S2 via REST API assíncrona (substitui .getInfo())."""
    return await compute_value(s2_catalog_expression(region, start, end, sort, max_cloud, limit, offset))


def s2_catalog_expression(
    region: ee.Geometry, start: str, end: str,
    sort: str, max_cloud: int, limit: int, offset: int,
) -> ee.Dictionary:
    col = (
        ee.ImageCollection("COPERNICUS/S2_HARMONIZED")
        .filterDate(start, end)
        .filterBounds(region)
        .filter(ee.Filter.lte(S2_CLOUD_PROP, max_cloud))
    )
    total = col.size()

    if sort == "cloud_asc":
        col = col.sort(S2_CLOUD_PROP)
    else:
        col = col.sort("system:time_start", True)

    page = col.toList(limit, offset)

    def extract(img):
        img = ee.Image(img)
        props = {
            "id": img.get("system:id"),
            "time_start": img.get("system:time_start"),
            "cloud": img.get(S2_CLOUD_PROP),
        }
        for p in S2_EXTRA_PROPS:
            props[p] = img.get(p)
        return ee.Dictionary(props)

    items = page.map(extract)
    return ee.Dictionary({"total": total, "items": items})


async def _list_landsat_catalog(
    region: ee.Geometry, start: str, end: str,
    sort: str, max_cloud: int, limit: int, offset: int,
) -> dict:
    """Lista imagens Landsat via REST API assíncrona (substitui .getInfo())."""
    expr = landsat_catalog_expression(region, start, end, sort, max_cloud, limit, offset)
    if expr is None:
        return {"total": 0, "items": []}
    return await compute_value(expr)


def landsat_catalog_expression(
    region: ee.Geometry, start: str, end: str,
    sort: str, max_cloud: int, limit: int, offset: int,
    concurrent: bool = False,
) -> ee.Dictionary | None:
    """Cenas das coleções que a tabela de anos escolhe.

    `concurrent` é a busca de Explorar imagens: soma o Landsat 8 e o 9 quando a tabela traz um deles e recebe o
    fim já somado de um dia, que em 1º de janeiro não pode escolher as coleções do ano seguinte.
    """
    dt_start = datetime.strptime(start, "%Y-%m-%d")
    dt_end = datetime.strptime(end, "%Y-%m-%d") - timedelta(days=1 if concurrent else 0)
    collections = generate_landsat_list(dt_start.year, dt_end.year)
    unique_cols = {c for _, c in collections}
    if concurrent and unique_cols & CONCURRENT_LANDSAT:
        unique_cols |= CONCURRENT_LANDSAT

    merged = None
    for col_id in sorted(unique_cols):
        c = (
            ee.ImageCollection(col_id)
            .filterDate(start, end)
            .filterBounds(region)
        )
        merged = c if merged is None else merged.merge(c)

    if merged is None:
        return None

    merged = merged.filter(ee.Filter.lte(LANDSAT_CLOUD_PROP, max_cloud))
    total = merged.size()

    if sort == "cloud_asc":
        merged = merged.sort(LANDSAT_CLOUD_PROP)
    else:
        merged = merged.sort("system:time_start", True)

    page = merged.toList(limit, offset)

    def extract(img):
        img = ee.Image(img)
        props = {
            "id": img.get("system:id"),
            "time_start": img.get("system:time_start"),
            "cloud": img.get(LANDSAT_CLOUD_PROP),
        }
        for p in LANDSAT_EXTRA_PROPS:
            props[p] = img.get(p)
        return ee.Dictionary(props)

    items = page.map(extract)
    return ee.Dictionary({"total": total, "items": items})


# --------------------------------------------------------------------------- #
# EE builders — tile por imagem individual (sync, rodam no executor)           #
# --------------------------------------------------------------------------- #

@gee_retry()
def _create_s2_image_layer_sync(image_id: str, vis: dict) -> str:
    """Gera URL de tiles para uma imagem S2 individual."""
    image, vis_ee = resolve_visualization(s2_scene_image(image_id, vis), vis["visparam"])
    map_id = ee.data.getMapId({"image": image, **vis_ee})
    return map_id["tile_fetcher"].url_format


@gee_retry()
def _create_landsat_image_layer_sync(image_id: str, vis: dict) -> str:
    """Gera URL de tiles para uma imagem Landsat individual."""
    image, vis_ee = resolve_visualization(landsat_scene_image(image_id, vis), vis)
    map_id = ee.data.getMapId({"image": image, **vis_ee})
    return map_id["tile_fetcher"].url_format


def s2_scene_image(image_id: str, vis: dict) -> ee.Image:
    image = ee.Image(image_id)
    if "select" in vis:
        image = image.select(*vis["select"])
    return image


def landsat_scene_image(image_id: str, vis: dict) -> ee.Image:
    image = ee.Image(image_id)
    # Scaling das bandas SR
    image = image.addBands(
        image.select("SR_B.").multiply(0.0000275).add(-0.2), None, True
    )
    if "bands" in vis:
        band_names = image.bandNames()
        available = band_names.filter(ee.Filter.inList("item", vis["bands"]))
        image = image.select(available)
    return image


# --------------------------------------------------------------------------- #
# Formatação de resposta do catálogo                                           #
# --------------------------------------------------------------------------- #

def _format_catalog_response(
    layer: str, raw: dict, query: dict, limit: int, offset: int,
) -> dict:
    total = raw.get("total", 0)
    raw_items = raw.get("items", [])

    items = []
    for props in raw_items:
        image_id = props.get("id", "")
        time_start = props.get("time_start")
        cloud_val = props.get("cloud")

        dt_str = None
        if time_start:
            dt_str = datetime.utcfromtimestamp(time_start / 1000).strftime("%Y-%m-%dT%H:%M:%SZ")

        item: Dict[str, Any] = {
            "id": image_id,
            "datetime": dt_str,
            "cloud": round(cloud_val, 2) if cloud_val is not None else None,
        }

        if layer == "s2_harmonized":
            item["cloudSource"] = S2_CLOUD_PROP
            item["platform"] = props.get("SPACECRAFT_NAME")
            item["additional"] = {"mgrs_tile": props.get("MGRS_TILE")}
        else:
            cloud_land = props.get("CLOUD_COVER_LAND")
            cloud_cover = props.get("CLOUD_COVER")
            item["cloudSource"] = "CLOUD_COVER_LAND" if cloud_land is not None else "CLOUD_COVER"
            item["platform"] = props.get("SPACECRAFT_ID")
            item["additional"] = {
                "wrs_path": props.get("WRS_PATH"),
                "wrs_row": props.get("WRS_ROW"),
                "spacecraft_id": props.get("SPACECRAFT_ID"),
            }

        items.append(item)

    next_offset = offset + limit if (offset + limit) < total else None
    return {
        "layer": layer,
        "query": query,
        "total": total,
        "limit": limit,
        "offset": offset,
        "nextOffset": next_offset,
        "items": items,
    }


# --------------------------------------------------------------------------- #
# Endpoint: Catálogo                                                           #
# --------------------------------------------------------------------------- #

@router.get("/{layer}/catalog")
@limit_imagery()
async def catalog(
    layer: str,
    request: Request,
    lat: float = Query(..., ge=-90, le=90),
    lon: float = Query(..., ge=-180, le=180),
    start: str = Query(..., description="YYYY-MM-DD"),
    end: str = Query(..., description="YYYY-MM-DD"),
    visparam: Optional[str] = Query(None),
    bufferMeters: int = Query(1000, ge=100, le=50000),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    sort: Literal["date_asc", "cloud_asc"] = Query("date_asc"),
    maxCloud: int = Query(100, ge=0, le=100),
):
    return await catalog_response(layer, lat, lon, start, end, visparam, bufferMeters, limit, offset, sort, maxCloud)


async def _owner_catalog(owner, layer, lat, lon, buffer_meters, start, end, sort, max_cloud, limit, offset) -> dict:
    build = s2_catalog_expression if layer == "s2_harmonized" else landsat_catalog_expression
    try:
        expression = build(_point_to_region(lat, lon, buffer_meters), start, end, sort, max_cloud, limit, offset)
    except ValueError:
        raise HTTPException(400, "Intervalo sem coleção disponível") from None
    if expression is None:
        return {"total": 0, "items": []}
    return await campaign_maps.compute(owner, expression)


async def catalog_response(layer: str, lat: float, lon: float, start: str, end: str, visparam: Optional[str],
                           bufferMeters: int, limit: int, offset: int, sort: str, maxCloud: int, *,
                           owner: campaign_maps.OwnerContext | None = None) -> JSONResponse:
    """Lista de cenas do ponto, guardada ou consultada agora.

    Com ``owner``, a consulta é calculada na conta do responsável pela campanha e a recusa do Google
    sobe como exceção. A lista guardada não depende de conta e serve aos dois caminhos.
    """
    _validate_layer(layer)
    _validate_date_range(start, end)

    lat = _normalize_coord(lat)
    lon = _normalize_coord(lon)

    # Default visparam por layer
    if visparam is None:
        visparam = "tvi-red" if layer == "s2_harmonized" else "landsat-tvi-false"

    # Validar visparam
    visparams = await get_visparams()
    if visparam not in visparams:
        raise HTTPException(400, f"visparam inválido: {visparam}. Disponíveis: {sorted(visparams.keys())}")

    logger.info(
        f"Catalog request: layer={layer} lat={lat} lon={lon} "
        f"start={start} end={end} buffer={bufferMeters} "
        f"sort={sort} maxCloud={maxCloud} limit={limit} offset={offset}"
    )

    # Cache
    cache_key = _catalog_cache_key(layer, lat, lon, bufferMeters, start, end, sort, maxCloud, limit, offset)
    cached = await get_meta(cache_key)
    if cached:
        logger.info(f"Catalog cache HIT: {cache_key}")
        observe_cache_hit(layer="imagery", type_="catalog_hit")
        return JSONResponse(cached, headers={"X-Cache": "HIT"})

    observe_cache_hit(layer="imagery", type_="catalog_miss")

    if owner:
        campaign_maps.generated.set(True)
        raw = await _owner_catalog(owner, layer, lat, lon, bufferMeters, start, end, sort, maxCloud, limit, offset)
    else:
        try:
            await ensure_gee_initialized()
            region = _point_to_region(lat, lon, bufferMeters)
            if layer == "s2_harmonized":
                raw = await _list_s2_catalog(
                    region, start, end, sort, maxCloud, limit, offset,
                )
            else:
                raw = await _list_landsat_catalog(
                    region, start, end, sort, maxCloud, limit, offset,
                )
        except GoogleAdmissionError as exc:
            raise HTTPException(
                503, "Earth Engine temporariamente indisponível",
                headers={
                    "Retry-After": str(math.ceil(exc.retry_after)),
                    "Cache-Control": "no-store, must-revalidate",
                },
            ) from exc
        except Exception:
            logger.exception("Erro ao consultar catálogo EE")
            raise HTTPException(502, "Erro ao consultar Earth Engine")

    logger.debug(f"Catalog raw EE result: total={raw.get('total')}, items_count={len(raw.get('items', []))}, keys={list(raw.keys())}")

    query_info = {
        "lat": lat, "lon": lon, "start": start, "end": end,
        "bufferMeters": bufferMeters, "sort": sort, "maxCloud": maxCloud,
    }
    response_data = _format_catalog_response(layer, raw, query_info, limit, offset)

    # Cache resultado
    await set_meta(cache_key, response_data, ttl=CATALOG_TTL, group="catalog", limit=CATALOG_MAX_ENTRIES)
    logger.info(f"Catalog cache MISS (stored): {cache_key}")

    return JSONResponse(response_data, headers={"X-Cache": "MISS"})


# --------------------------------------------------------------------------- #
# Endpoint: Tile XYZ por imagem individual                                     #
# --------------------------------------------------------------------------- #

@router.get("/{layer}/{x}/{y}/{z}")
@limit_imagery()
async def image_tile(
    layer: str,
    x: int, y: int, z: int,
    request: Request,
    imageId: str = Query(..., description="ID completo da imagem (ex: COPERNICUS/S2_HARMONIZED/...)"),
    visparam: Optional[str] = Query(None),
    provider: Literal["inspace"] | None = None,
    lon: float | None = Query(None, ge=-180, le=180),
    lat: float | None = Query(None, gt=-90, lt=90),
    half_window: int | None = Query(None, ge=250, le=40_000),
    encoding: Encoding = "png",
):
    if provider == "inspace":
        from app.modules.inspace.service import tile_response
        return await tile_response(request, layer=layer, x=x, y=y, z=z, lon=lon, lat=lat,
                                   half_window=half_window, visparam=visparam, image_id=imageId,
                                   encoding=encoding)
    return await scene_tile_response(layer, x, y, z, imageId, visparam, refresh=refresh_requested(request))


def scene_image(layer: str, image_id: str, vis: dict) -> tuple:
    """Imagem e visualização da cena, iguais às que a conta de serviço registra."""
    if layer == "s2_harmonized":
        return s2_scene_image(image_id, vis), vis["visparam"]
    return landsat_scene_image(image_id, vis), vis


async def scene_tile_response(layer: str, x: int, y: int, z: int, imageId: str, visparam: Optional[str], *,
                              refresh: bool = False, owner: campaign_maps.OwnerContext | None = None):
    """Entrega a peça da cena, do cache ou gerada agora.

    Com ``owner``, o mapa é registrado e a peça é baixada na conta do responsável pela campanha: o
    endereço fica em chave própria e a recusa do Google sobe como exceção. A imagem pronta usa a
    mesma chave nos dois casos.
    """
    visparam, tile_key = scene_request(layer, imageId, visparam, x, y, z)
    meta_key = _tile_meta_key(layer, imageId, visparam)
    if owner:
        meta_key = campaign_maps.owner_meta_key(meta_key, owner)

    async def owner_url() -> str:
        vis = await (_vis_param_for_s2(visparam) if layer == "s2_harmonized"
                     else _vis_param_for_landsat(visparam, imageId))
        url = await campaign_maps.register(owner, scene_image, layer, imageId, vis)
        await set_meta(meta_key, {"url": url, "date": datetime.now().isoformat()})
        return url

    logger.info(f"Image tile request: layer={layer} imageId={imageId} visparam={visparam} x={x} y={y} z={z}")

    # 1 ▸ PNG já cacheado?
    png_bytes = None if refresh else await get_png(tile_key)
    if png_bytes:
        observe_cache_hit(layer="imagery", type_="png_hit")
        return tile_png_response(png_bytes, headers={"X-Cache": "HIT", "X-Image-Id": imageId})

    observe_cache_hit(layer="imagery", type_="png_refresh" if refresh else "png_miss")
    if owner:
        campaign_maps.generated.set(True)

    # 2 ▸ Lock distribuído: evita que dois workers gerem o mesmo tile
    async with tile_lock(tile_key) as should_generate:
        if not should_generate:
            png_bytes = await get_png(tile_key)
            if png_bytes:
                observe_cache_hit(layer="imagery", type_="png_hit")
                return tile_png_response(png_bytes, headers={"X-Cache": "HIT", "X-Image-Id": imageId})

        # 3 ▸ URL EE: meta cache + TTL
        meta = None if refresh else await get_meta(meta_key)
        expired = (
            meta is None
            or (datetime.now() - datetime.fromisoformat(meta["date"])).total_seconds() / 3600
            > settings.LIFESPAN_URL
        )
        observe_cache_hit(layer="imagery", type_="meta_miss" if expired else "meta_hit")

        if expired and owner:
            layer_url = await owner_url()
        elif expired:
            try:
                await ensure_gee_initialized()
                if layer == "s2_harmonized":
                    vis = await _vis_param_for_s2(visparam)
                    layer_url = await asyncio.wrap_future(submit(ee_executor, _create_s2_image_layer_sync, imageId, vis))
                else:
                    vis = await _vis_param_for_landsat(visparam, imageId)
                    layer_url = await asyncio.wrap_future(submit(ee_executor, _create_landsat_image_layer_sync, imageId, vis))
                await set_meta(meta_key, {"url": layer_url, "date": datetime.now().isoformat()})
            except Exception as e:
                logger.exception(f"Erro ao criar layer EE para imagem {imageId}")
                resp = tile_error_response.from_exception(e)
                resp.headers["X-Image-Id"] = imageId
                return resp
        else:
            layer_url = meta["url"]

        # 4 ▸ Download do tile remoto via helper com rotação reativa.
        async def _regenerate_url() -> str:
            if layer == "s2_harmonized":
                vis = await _vis_param_for_s2(visparam)
                return await asyncio.wrap_future(submit(ee_executor, _create_s2_image_layer_sync, imageId, vis))
            vis = await _vis_param_for_landsat(visparam, imageId)
            return await asyncio.wrap_future(submit(ee_executor, _create_landsat_image_layer_sync, imageId, vis))

        async def download(url: str) -> bytes:
            return await fetch_tile_with_rotation(
                cache_key=meta_key,
                cached_url=url,
                url_factory=_regenerate_url,
                x=x, y=y, z=z,
                layer="imagery",
                own_quota=owner is not None,
            )

        try:
            try:
                png_bytes = await download(layer_url)
            except HTTPException as exc:
                # O Google esquece o mapa antes do prazo guardado: o endereço vencido é trocado uma vez.
                if owner is None or expired or exc.status_code not in (400, 404):
                    raise
                png_bytes = await download(await owner_url())
            # O refazer só se declara feito depois de a gravação ser confirmada.
            outcome = await set_png(tile_key, png_bytes, background=not refresh)
            headers = {"X-Cache": "MISS", "X-Image-Id": imageId}
            if refresh:
                logger.info(f"Tile refresh: {tile_key} outcome={outcome}")
                if outcome == "persisted":
                    headers.update(REFRESHED_HEADERS)
            return tile_png_response(png_bytes, headers=headers)
        except EarthEngineRateLimitedError as exc:
            if owner:
                raise
            logger.warning(
                f"tile_imagery_429_persistent layer={layer} imageId={imageId} "
                f"sa_name={exc.sa_name} action=return_503"
            )
            resp = tile_error_response(status_code=503, reason="ee_unavailable")
            resp.headers["X-Image-Id"] = imageId
            return resp
        except (GoogleAdmissionError, HTTPException) as exc:
            if owner and isinstance(exc, GoogleAdmissionError):
                raise
            logger.exception(f"Erro ao baixar tile da imagem {imageId}")
            resp = tile_error_response.from_exception(exc)
            resp.headers["X-Image-Id"] = imageId
            return resp


# --------------------------------------------------------------------------- #
# Helpers de vis params para tiles de imagem individual                        #
# --------------------------------------------------------------------------- #

async def _vis_param_for_s2(visparam: str) -> dict:
    """Carrega vis params para Sentinel-2."""
    visparams = await get_visparams()
    vis = visparams.get(visparam)
    if vis is None:
        raise HTTPException(404, f"visparam não encontrado: {visparam}")
    return vis


async def _vis_param_for_landsat(visparam: str, image_id: str) -> dict:
    """Carrega vis params para Landsat, determinando a coleção a partir do imageId."""
    # Extrair coleção do imageId (ex: LANDSAT/LC08/C02/T1_L2/LC08_223071_20240703)
    # A coleção é tudo antes do último segmento
    parts = image_id.split("/")
    if len(parts) >= 5:
        collection = "/".join(parts[:-1])
    else:
        # Fallback: determinar pelo ano da imagem
        collection = None

    if collection:
        try:
            vis = await get_landsat_vis_params_async(visparam, collection)
        except ValueError:
            # Fallback se a coleção não for encontrada nos vis params
            logger.warning(f"Vis params não encontrado para coleção {collection}, tentando fallback")
            vis = await get_landsat_vis_params_async(visparam, "LANDSAT/LC08/C02/T1_L2")
    else:
        vis = await get_landsat_vis_params_async(visparam, "LANDSAT/LC08/C02/T1_L2")

    # Converter listas para string (formato EE)
    for key in ("min", "max", "gamma"):
        if isinstance(vis.get(key), list):
            vis[key] = ",".join(map(str, vis[key]))

    return vis
