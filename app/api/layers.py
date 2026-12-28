"""
Endpoints refatorados para usar DiskCache (FanoutCache)

✓ remove todas as chamadas a request.app.state.valkey
✓ usa helpers get_png / set_png / get_meta / set_meta definidos em app.cache
✓ mantém mesma interface pública dos endpoints
"""
from __future__ import annotations

import asyncio
import calendar
import json
import io
import math
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from functools import lru_cache
from typing import Dict, Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

import ee
from fastapi import APIRouter, HTTPException, Query, Request
from app.modules.stac.access import TileContext
from app.modules.stac.regional import GridSelection, InspectionHint
from fastapi.responses import Response
from PIL import Image

from app.cache.cache import (
    aadopt_season as adopt_season, aget_png as get_png, aset_png as set_png,  # bytes (tile)
    aget_meta as get_meta, aset_meta as set_meta,  # {"url": str, "date": iso}
    atile_lock as tile_lock,
    PNG_TTL, PNG_TTL_HISTORICAL,
)
from app.cache.errors import TileLockUnavailable
from app.cache.keys import TileCacheKeys, build_tile_cache_keys
from app.campaign import maps as campaign_maps
from app.explore.owner import OwnerFailure, admission_failure
from app.cache.offline_absence import aget_absence
from app.cache.sync_cache import InvalidTileError, validate_offline_image
from app.caller import FairSlots, current_caller, submit
from app.core.circuit_breaker import get_ee_circuit_breaker
from app.core.config import logger, settings
from app.core.gee_admission import GoogleAdmissionError, call_gee, configured_share
from app.core.gee_auth import ensure_gee_initialized
from app.core.errors import generate_error_image, tile_error_response
from app.core.tile_response import tile_png_response
from app.core.metrics import observe_cache_hit
from app.middleware.rate_limiter import limit_sentinel, limit_landsat
from app.modules.bdc.encoding import Encoding
from app.services.tile import tile2goehashBBOX
from app.visualization.landsat_image import build_landsat_image
from app.utils.capabilities import get_capabilities_provider
from app.core.gee_pool import gee_retry
from app.utils.ee_tile_fetch import fetch_tile_with_rotation
from app.utils.http import EarthEngineRateLimitedError
from app.v2.gateway import REFRESHED_HEADERS, refresh_requested
from app.visualization.validation import validate_landsat_request
from app.visualization.indices import resolve_visualization
from app.visualization.s2_image import build_s2_image
from app.visualization.vis_params_db import get_landsat_vis_params_async
from app.visualization.vis_params_loader import get_visparams, get_landsat_vis_params, get_landsat_collection


# --------------------------------------------------------------------------- #
# Constantes e tipos                                                          #
# --------------------------------------------------------------------------- #

class Period(str, Enum):
    WET   = "WET"
    DRY   = "DRY"
    MONTH = "MONTH"

MIN_ZOOM, MAX_ZOOM = 6, 18                     # Permitir zoom de 6 a 18
# Padrões das rotas quando o pedido omite o ano ou o mês; a conferência de presença usa os mesmos.
DEFAULT_YEAR, DEFAULT_MONTH = datetime.now().year, datetime.now().month

router = APIRouter()

# Thread pool para operações do Earth Engine (síncronas)
ee_executor = ThreadPoolExecutor(max_workers=settings.MAX_WORKERS_EE)
ee_pending = FairSlots(int(settings.get("MAX_PENDING_EE", 32)), configured_share())


async def _run_ee_builder(builder, *args):
    caller = current_caller()
    if not ee_pending.acquire(caller):
        raise GoogleAdmissionError(retry_after=1, reason="local_capacity")
    try:
        submitted = submit(ee_executor, builder, *args)
    except BaseException:
        ee_pending.release(caller)
        raise
    submitted.add_done_callback(lambda _: ee_pending.release(caller))
    future = asyncio.wrap_future(submitted)
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        if submitted.cancel():
            raise
        # A thread continua executando; os locks externos devem durar até seu término.
        while not future.done():
            try:
                await asyncio.shield(future)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not future.cancelled():
            future.exception()
        raise


# --------------------------------------------------------------------------- #
# Utils comuns                                                                #
# --------------------------------------------------------------------------- #


def _empty_image_with_bands(bands: list[str]):
    """Imagem server-side totalmente transparente com as bandas solicitadas.

    Usada quando a coleção Landsat filtrada está vazia (area+date sem passagens
    ou filtros eliminaram tudo). Evita `no band named SR_B4` ao alimentar
    `getMapId`, que exige que as bandas pedidas em `vis["bands"]` existam no
    `ee.Image` passado.

    Sem round-trip ao EE (expressão lazy, avaliada apenas no `getMapId` final).
    O tile PNG resultante é totalmente transparente — o cliente (OpenLayers)
    renderiza como "sem dados" visualmente.
    """
    if not bands:
        raise ValueError("bands must not be empty")
    return ee.Image.constant([0] * len(bands)).rename(list(bands)).updateMask(0)


def _retry_with_mosaic_if_band_missing(func, exc, composite_mode, call_args, collection, bands):
    """Fallback automático BEST_IMAGE → MOSAIC quando o EE retorna
    `Image has no band named ...`.

    Cenas Landsat reprocessadas às vezes chegam à coleção sem todas as bandas.
    Em BEST_IMAGE a seleção pode cair numa dessas cenas; MOSAIC compõe várias
    e o problema some. Tentamos uma única vez — em MOSAIC não há para onde
    recuar, então erro propaga como 500.
    """
    error_msg = str(exc)
    logger.error(f"Earth Engine error in {composite_mode} mode: {error_msg}")

    if "no band named" in error_msg.lower():
        logger.error(f"Band mismatch error. Collection: {collection}, Required bands: {bands}")
        if composite_mode == "BEST_IMAGE":
            logger.warning(
                f"Retrying with MOSAIC (retry_reason=band_missing_best_image, "
                f"collection={collection}, bands={bands})"
            )
            return func(*call_args, composite_mode="MOSAIC")
        raise HTTPException(
            status_code=500,
            detail=f"Band compatibility error in {composite_mode} mode. Some images do not have the required bands: {bands}.",
        )
    raise exc

def _build_periods(period: str | Period, year: int, month: int) -> Dict[str, str]:
    periods = {
        "WET":  {"dtStart": f"{year}-01-01", "dtEnd": f"{year}-04-30"},
        "DRY":  {"dtStart": f"{year}-06-01", "dtEnd": f"{year}-10-30"},
    }
    if period == "MONTH":
        if not 1 <= month <= 12:
            raise HTTPException(400, "month deve estar entre 1-12")
        _, last_day = calendar.monthrange(year, month)
        periods["MONTH"] = {
            "dtStart": f"{year}-{month:02}-01",
            "dtEnd":   f"{year}-{month:02}-{last_day:02}",
        }
    if period not in periods:
        raise HTTPException(404, f"Período inválido. Use {list(periods)}")
    return periods[period]


def _check_zoom(z: int):
    if not (MIN_ZOOM <= z <= MAX_ZOOM):
        logger.debug(f"zoom {z} fora do intervalo [{MIN_ZOOM}, {MAX_ZOOM}]")
        raise HTTPException(400, f"Zoom deve estar entre {MIN_ZOOM}-{MAX_ZOOM}")


def _check_grid(x: int, y: int, z: int):
    if not (0 <= x < 2 ** z and 0 <= y < 2 ** z):
        raise HTTPException(400, "Bloco fora da grade do zoom")


async def _collection_capability(name: str) -> dict[str, Any]:
    provider = get_capabilities_provider()
    capabilities = await provider.get_capabilities()
    
    meta = next(filter(lambda c: c["name"] == name,
                       capabilities["collections"]), None)
    if not meta:
        raise HTTPException(404, f"Camada {name} não registrada")
    return meta


def _check_visparam(meta: dict[str, Any], visparam: str):
    if visparam not in meta["visparam"]:
        raise HTTPException(404, f"Visparam inválido {visparam}")


async def _check_capability(name: str, year: int, period: str, visparam: str):
    meta = await _collection_capability(name)
    if year not in meta["year"]:
        raise HTTPException(404, f"Ano inválido {year}")
    if period not in meta["period"]:
        raise HTTPException(404, f"Período inválido {period}")
    _check_visparam(meta, visparam)

# --------------------------------------------------------------------------- #
# Builders específicos                                                        #
# --------------------------------------------------------------------------- #

async def _vis_param(visparam: str) -> dict[str, Any]:
    visparams = await get_visparams()
    vis = visparams.get(visparam)
    if vis is None:
        raise HTTPException(404, f"visparam não encontrado {visparam}")
    return vis


@gee_retry()
def _create_s2_layer_sync(geom: ee.Geometry, dates: Dict[str, str], vis: dict) -> str:
    image, vis_ee = resolve_visualization(build_s2_image(geom, dates, vis), vis["visparam"])
    map_id = call_gee(ee.data.getMapId, {"image": image, **vis_ee})
    return map_id["tile_fetcher"].url_format


def add_cloud_score_fast(image, tile_geometry):
    """Versão otimizada para scoring de nuvens usando propriedades nativas
    
    Usa uma combinação de:
    1. CLOUD_COVER_LAND (propriedade nativa, sem cálculo)
    2. Análise simplificada de QA_PIXEL apenas na área do tile
    """
    # Usar propriedade CLOUD_COVER_LAND existente como base
    # Se não existir, usar CLOUD_COVER
    cloud_cover_land = image.get('CLOUD_COVER_LAND')
    cloud_cover = image.get('CLOUD_COVER')
    
    # Use CLOUD_COVER_LAND se disponível, senão use CLOUD_COVER
    scene_cloud_score = ee.Algorithms.If(
        ee.Number(cloud_cover_land).neq(-1),
        cloud_cover_land,
        cloud_cover
    )
    
    # Análise rápida apenas na área do tile (sem buffer)
    qa = image.select('QA_PIXEL')
    
    # Máscara simplificada: apenas nuvens de alta confiança
    # Bit 3: Cloud com alta confiança (bits 8-9 = 3)
    cloud_bit = qa.bitwiseAnd(1 << 3)
    cloud_confidence = qa.rightShift(8).bitwiseAnd(3)
    high_confidence_clouds = cloud_bit.And(cloud_confidence.eq(3))
    
    # Amostragem rápida: usar scale maior para performance
    cloud_stats = high_confidence_clouds.reduceRegion(
        reducer=ee.Reducer.mean(),
        geometry=tile_geometry,
        scale=300,  # 10x maior que 30m para performance
        maxPixels=1e5  # Limite menor para cálculo rápido
    )
    
    # Porcentagem de pixels com nuvem de alta confiança no tile
    tile_cloud_fraction = ee.Number(cloud_stats.get('QA_PIXEL', 0)).multiply(100)
    
    # Score combinado: 70% peso para cena inteira, 30% para tile
    # Isso balanceia performance com precisão local
    combined_score = ee.Number(scene_cloud_score).multiply(0.7).add(
        tile_cloud_fraction.multiply(0.3)
    )
    
    return image.set({
        'cloudScore': combined_score,
        'sceneCloudCover': scene_cloud_score,
        'tileCloudFraction': tile_cloud_fraction
    })


@gee_retry()
def _create_landsat_layer_sync(geom: ee.Geometry,
                               dates: Dict[str, str],
                               visparam_name: str,
                               composite_mode: str = "BEST_IMAGE") -> str:
    year = datetime.fromisoformat(dates["dtStart"]).year
    collection = get_landsat_collection(year)
    vis = get_landsat_vis_params(visparam_name, collection)

    for key in ("min", "max", "gamma"):
        if isinstance(vis.get(key), list):
            vis[key] = ",".join(map(str, vis[key]))

    def scale(img):
        return img.addBands(img.select("SR_B.").multiply(0.0000275).add(-0.2),
                            None, True)

    logger.info(f'Landsat layer creation - composite_mode: {composite_mode}, dates: {dates}')
    # Process based on composite mode
    if composite_mode == "BEST_IMAGE":
        # Best image selection mode - use native CLOUD_COVER_LAND property for performance
        # This avoids expensive pixel-level calculations
        landsat_collection = (ee.ImageCollection(collection)
                            .filterDate(dates["dtStart"], dates["dtEnd"])
                            .filterBounds(geom)
                            .filter(ee.Filter.lt('CLOUD_COVER', 40))  # Pre-filter more aggressive
                            .sort('CLOUD_COVER_LAND')  # Use native property, no calculation needed
                            .sort('CLOUD_COVER', False))  # Secondary sort by CLOUD_COVER if CLOUD_COVER_LAND is -1
        
        # Get the best image (least clouds)
        size = landsat_collection.size()
        
        def process_best_image():
            # Get the image with least clouds
            best = landsat_collection.first()
            
            # Apply cloud masking and scaling
            processed = scale(best)
            
            # Get available bands
            band_names = processed.bandNames()
            available_bands = band_names.filter(ee.Filter.inList('item', vis["bands"]))
            
            # Select bands
            return processed.select(available_bands)
        
        landsat = ee.Algorithms.If(
            size.gt(0),
            process_best_image(),
            _empty_image_with_bands(vis["bands"])
        )
        
    else:
        # Default MOSAIC mode - original behavior
        landsat_collection = ee.ImageCollection(collection).filterDate(dates["dtStart"], dates["dtEnd"]).filterBounds(geom)
        
        # Check if collection has images
        size = landsat_collection.size()
        
        # Only process if there are images in the collection
        def process_with_bands():
            # Get first image to check available bands
            first = landsat_collection.first()
            band_names = first.bandNames()
            
            # Check if requested bands exist
            requested_bands = vis["bands"]
            
            # Filter to only available bands
            available_bands = band_names.filter(ee.Filter.inList('item', requested_bands))
            num_available = available_bands.size()
            
            # If no requested bands are available, use default bands based on satellite
            processed = ee.Algorithms.If(
                num_available.eq(0),
                # No bands available - return empty image
                _empty_image_with_bands(vis["bands"]),
                # Process normally with available bands
                landsat_collection.map(scale).select(available_bands).mosaic()
            )
            
            return processed
        
        # Only process if collection has images
        landsat = ee.Algorithms.If(
            size.gt(0),
            process_with_bands(),
            _empty_image_with_bands(vis["bands"])
        )

    try:
        image, vis_ee = resolve_visualization(landsat, vis)
        map_id = call_gee(ee.data.getMapId, {"image": image, **vis_ee})
        return map_id["tile_fetcher"].url_format
    except ee.EEException as e:
        return _retry_with_mosaic_if_band_missing(
            _create_landsat_layer_sync, e, composite_mode,
            (geom, dates, visparam_name), collection, vis.get("bands", []),
        )


@gee_retry()
def _create_landsat_layer_with_params(geom: ee.Geometry, dates: Dict[str, str], vis: dict, composite_mode: str = "BEST_IMAGE") -> str:
    year = datetime.fromisoformat(dates["dtStart"]).year
    collection = get_landsat_collection(year)
    landsat = build_landsat_image(geom, dates, vis, collection, composite_mode)

    try:
        image, vis_ee = resolve_visualization(landsat, vis)
        map_id = call_gee(ee.data.getMapId, {"image": image, **vis_ee})
        return map_id["tile_fetcher"].url_format
    except ee.EEException as e:
        return _retry_with_mosaic_if_band_missing(
            _create_landsat_layer_with_params, e, composite_mode,
            (geom, dates, vis), collection, vis.get("bands", []),
        )

# --------------------------------------------------------------------------- #
# Fluxo genérico de tile                                                      #
# --------------------------------------------------------------------------- #

@lru_cache(maxsize=1)
def _absence_png():
    output = io.BytesIO()
    Image.new("RGBA", (256, 256), (0, 0, 0, 0)).save(output, format="PNG")
    return output.getvalue()


def _absence_response():
    return Response(_absence_png(), media_type="image/png", headers={
        "X-Tile-Status": "no_data", "Cache-Control": "no-store",
    })


def landsat_composite(year: int, visparam: str, composite_mode: str | None):
    """Composição que o mosaico Landsat usa e a recusa do pedido, quando houver."""
    # A mediana só existe na miniatura por ponto; nos demais métodos a recusa vem da validação.
    composite_mode = composite_mode or "BEST_IMAGE"
    return composite_mode, validate_landsat_request(year, visparam, composite_mode)


@dataclass(frozen=True)
class MosaicRequest:
    dates: Dict[str, str]
    vis: Dict[str, Any]
    bbox: Dict[str, float]
    keys: TileCacheKeys


async def mosaic_request(layer: str, x: int, y: int, z: int, period: str | Period, year: int,
                         month: int, visparam: str, composite_mode: str = None) -> MosaicRequest:
    """Valida o pedido de mosaico e resolve as chaves em que a imagem dele é guardada."""
    _check_zoom(z)
    _check_grid(x, y, z)
    await _check_capability(layer, year, period, visparam)

    dates   = _build_periods(period, year, month)
    vis     = await _vis_param(visparam)

    geohash, bbox = tile2goehashBBOX(x, y, z)
    return MosaicRequest(dates, vis, bbox, build_tile_cache_keys(
        layer=layer, period=period, year=year, month=month,
        visparam=visparam, geohash=geohash, z=z, x=x, y=y,
        composite_mode=composite_mode,
    ))


async def _serve_tile(layer: str,
                      x: int, y: int, z: int,
                      period: str | Period,
                      year: int,
                      month: int,
                      visparam: str,
                      builder_sync,
                      composite_mode: str = None,
                      *, refresh: bool = False,
                      owner: campaign_maps.OwnerContext | None = None):
    """Entrega a peça do mosaico, do cache ou gerada agora.

    Com ``owner``, o mapa é registrado e a peça é baixada na conta do responsável pela campanha: o
    endereço fica em chave própria, o disjuntor da conta de serviço não participa e a recusa do
    Google sobe como ``OwnerFailure``. A imagem pronta usa as mesmas chaves nos dois casos.
    """
    mosaic = await mosaic_request(layer, x, y, z, period, year, month, visparam, composite_mode)
    dates, vis, bbox, cache_keys = mosaic.dates, mosaic.vis, mosaic.bbox, mosaic.keys
    path_cache, file_cache = cache_keys.path, cache_keys.png

    async def cached_png(*, validate=False):
        for key in (file_cache, *cache_keys.legacy_pngs):
            data = await get_png(key)
            if not data and key == file_cache and await adopt_season(cache_keys):
                data = await get_png(key)
            if data:
                if validate:
                    try:
                        validate_offline_image(data)
                    except InvalidTileError:
                        continue
                return data
        return None

    async def cached_absence():
        try:
            return await aget_absence(file_cache)
        except TileLockUnavailable as exc:
            return exc

    async def cached_tile():
        png_bytes, absence = await asyncio.gather(cached_png(), cached_absence())
        if png_bytes and absence:
            try:
                validate_offline_image(png_bytes)
            except InvalidTileError:
                png_bytes = await cached_png(validate=True)
        if isinstance(absence, TileLockUnavailable):
            if not png_bytes:
                raise absence
            absence = None
        return png_bytes, absence

    # 1 ▸ PNG já cacheado?
    if not refresh:
        png_bytes, absence = await cached_tile()
        if png_bytes:
            observe_cache_hit(layer=layer, type_="png_hit")
            return tile_png_response(png_bytes)

        if absence:
            return _absence_response()

    observe_cache_hit(layer=layer, type_="png_refresh" if refresh else "png_miss")
    meta_key = campaign_maps.owner_meta_key(path_cache, owner) if owner else path_cache
    meta_keys = (meta_key,) if owner else (path_cache, *cache_keys.legacy_paths)
    if owner:
        campaign_maps.generated.set(True)

    async def owner_url() -> str:
        if layer == "landsat":
            landsat_vis = await get_landsat_vis_params_async(visparam, get_landsat_collection(year))
            url = await campaign_maps.mosaic_url(owner, layer, bbox, dates, landsat_vis,
                                                 composite_mode or "BEST_IMAGE")
        else:
            url = await campaign_maps.mosaic_url(owner, layer, bbox, dates, vis)
        await set_meta(meta_key, {"url": url, "date": datetime.now().isoformat()})
        return url

    # 2 ▸ Lock distribuído: evita que dois workers gerem o mesmo tile
    async with tile_lock(file_cache) as should_generate:
        if not refresh:
            png_bytes, absence = await cached_tile()
            if png_bytes:
                observe_cache_hit(layer=layer, type_="png_hit")
                return tile_png_response(png_bytes)
            if absence:
                return _absence_response()
        if not should_generate:
            return tile_error_response(status_code=503, reason="cache_busy", retry_after=1)

        async def cached_url():
            if refresh:
                return None
            for key in meta_keys:
                meta = await get_meta(key)
                if not isinstance(meta, dict) or not isinstance(meta.get("url"), str) or not meta["url"]:
                    continue
                try:
                    created = datetime.fromisoformat(meta["date"])
                    age = (datetime.now(created.tzinfo) - created).total_seconds()
                except (KeyError, TypeError, ValueError):
                    continue
                if 0 <= age < float(settings.LIFESPAN_URL) * 3600:
                    return meta["url"]
            return None

        breaker = None if owner else get_ee_circuit_breaker()
        layer_url = await cached_url()
        registered_now = False
        observe_cache_hit(layer=layer, type_="meta_hit" if layer_url else "meta_miss")
        if not layer_url:
            async with tile_lock(f"url:{meta_key}") as should_generate_url:
                layer_url = await cached_url()
                if not layer_url and not should_generate_url:
                    return tile_error_response(status_code=503, reason="cache_busy", retry_after=1)
                if not layer_url and owner:
                    layer_url, registered_now = await owner_url(), True
                if not layer_url:
                    if await breaker.is_open():
                        return tile_error_response(
                            status_code=503, reason="ee_unavailable",
                            retry_after=await breaker.seconds_until_retry(),
                        )
                    try:
                        await ensure_gee_initialized()
                        geom = ee.Geometry.BBox(bbox["w"], bbox["s"], bbox["e"], bbox["n"])
                        if layer == "landsat":
                            collection = get_landsat_collection(year)
                            landsat_vis = await get_landsat_vis_params_async(visparam, collection)
                            layer_url = await _run_ee_builder(
                                _create_landsat_layer_with_params,
                                geom, dates, landsat_vis, composite_mode or "BEST_IMAGE",
                            )
                        else:
                            layer_url = await _run_ee_builder(builder_sync, geom, dates, vis)
                        await set_meta(path_cache, {"url": layer_url, "date": datetime.now().isoformat()})
                        await breaker.record_success()
                    except GoogleAdmissionError as exc:
                        return tile_error_response.from_exception(exc)
                    except Exception as exc:
                        logger.exception("Erro criar layer EE")
                        try:
                            await breaker.record_failure()
                        except Exception:
                            logger.exception("Falha ao registrar evento no CB")
                        return tile_error_response.from_exception(exc)

        async def _regenerate_url() -> str:
            geom = ee.Geometry.BBox(bbox["w"], bbox["s"], bbox["e"], bbox["n"])
            if layer == "landsat":
                _year = datetime.fromisoformat(dates["dtStart"]).year
                collection = get_landsat_collection(_year)
                landsat_vis = await get_landsat_vis_params_async(visparam, collection)
                return await _run_ee_builder(
                    _create_landsat_layer_with_params,
                    geom, dates, landsat_vis, composite_mode or "BEST_IMAGE",
                )
            return await _run_ee_builder(builder_sync, geom, dates, vis)

        async def download(url: str) -> bytes:
            return await fetch_tile_with_rotation(
                cache_key=meta_key,
                cached_url=url,
                url_factory=_regenerate_url,
                x=x, y=y, z=z,
                layer=layer,
                own_quota=owner is not None,
            )

        try:
            try:
                png_bytes = await download(layer_url)
            except HTTPException as exc:
                # O Google esquece o mapa antes do prazo guardado: o endereço vencido é trocado uma vez.
                if owner is None or registered_now or exc.status_code not in (400, 404):
                    raise
                png_bytes = await download(await owner_url())
            logger.info(f"Tile downloaded: {file_cache} ({len(png_bytes)} bytes), saving to cache...")
            # Anos passados são imutáveis (mosaico/best image já consolidado) —
            # cacheia por 1 ano. Ano corrente pode ainda receber novas passagens
            # de satélite, então mantém TTL curto de 30 dias.
            tile_ttl = PNG_TTL_HISTORICAL if year < datetime.utcnow().year else PNG_TTL
            outcome = await set_png(file_cache, png_bytes, ttl=tile_ttl, background=False)
            logger.info(f"Tile cache persistence finished: {file_cache} (ttl={tile_ttl}s)")
            if refresh:
                logger.info(f"Tile refresh: {file_cache} outcome={outcome}")
            return tile_png_response(png_bytes, headers=REFRESHED_HEADERS if refresh and outcome == "persisted" else None)
        except EarthEngineRateLimitedError as exc:
            retry_after = math.ceil(getattr(exc, "retry_after", 5))
            if owner:
                raise OwnerFailure(429, "quota_exceeded", retry_after) from None
            logger.warning(
                f"tile_google_rate_limited layer={layer} action=return_503"
            )
            try:
                await breaker.record_failure()
            except Exception:
                logger.exception("Falha ao registrar evento no CB")
            return tile_error_response(
                status_code=503, reason="ee_unavailable",
                retry_after=retry_after,
            )
        except GoogleAdmissionError as exc:
            if owner:
                raise admission_failure(exc) from None
            return tile_error_response.from_exception(exc)
        except HTTPException as exc:
            logger.exception("Erro ao baixar tile")
            return tile_error_response.from_exception(exc)

# --------------------------------------------------------------------------- #
# Endpoints                                                                   #
# --------------------------------------------------------------------------- #

@router.get("/s2_harmonized/{x}/{y}/{z}")
@limit_sentinel()
async def s2_harmonized(x: int, y: int, z: int,
                        request: Request,
                        period: Literal["WET", "DRY", "MONTH"] = "WET",
                        year: int = DEFAULT_YEAR,
                        month: int = DEFAULT_MONTH,
                        visparam: str = "tvi-red",
                        provider: Literal["stac", "inspace"] | None = None, campaign_id: str | None = None,
                        lon: float | None = Query(None, ge=-180, le=180),
                        lat: float | None = Query(None, gt=-90, lt=90),
                        half_window: int | None = Query(None, ge=250, le=40_000),
                        encoding: Encoding = "png"):
    if provider == "inspace":
        from app.modules.inspace.service import tile_response
        return await tile_response(request, layer="s2_harmonized", x=x, y=y, z=z, lon=lon, lat=lat,
                                   half_window=half_window, period=period, year=year, month=month,
                                   visparam=visparam, encoding=encoding)
    if provider == "stac":
        from app.modules.stac.access import tile_response
        return await tile_response(request, campaign_id, layer='s2_harmonized', x=x, y=y, z=z,
                                   period=period, year=year, month=month, visparam=visparam)
    try:
        return await _serve_tile("s2_harmonized", x, y, z,
                                 period, year, month,
                                 visparam, _create_s2_layer_sync,
                                 refresh=refresh_requested(request))
    except HTTPException as exc:
        logger.error(f"Erro no tile s2_harmonized/{x}/{y}/{z}: {exc.detail}")
        return tile_error_response.from_exception(exc)
    except Exception as exc:
        logger.exception(f"Erro inesperado no tile s2_harmonized/{x}/{y}/{z}")
        return tile_error_response.from_exception(exc)


@router.get("/landsat/{x}/{y}/{z}")
@limit_landsat()
async def landsat(x: int, y: int, z: int,
                  request: Request,
                  period: str = "MONTH",
                  year: int = DEFAULT_YEAR,
                  month: int = DEFAULT_MONTH,
                  visparam: str = "landsat-tvi-false",
                  compositeMode: Literal["MOSAIC", "BEST_IMAGE", "MEDIAN"] | None = None,
                  provider: Literal["stac", "inspace"] | None = None, campaign_id: str | None = None,
                  lon: float | None = Query(None, ge=-180, le=180),
                  lat: float | None = Query(None, gt=-90, lt=90),
                  half_window: int | None = Query(None, ge=250, le=40_000),
                  encoding: Encoding = "png"):
    if provider == "inspace":
        from app.modules.inspace.service import tile_response
        return await tile_response(request, layer="landsat", x=x, y=y, z=z, lon=lon, lat=lat,
                                   half_window=half_window, period=period, year=year, month=month,
                                   visparam=visparam, composite=compositeMode, encoding=encoding)
    compositeMode, err = landsat_composite(year, visparam, compositeMode)
    if provider == "stac" and compositeMode != "MEDIAN":
        from app.modules.stac.access import tile_response
        return await tile_response(request, campaign_id, layer='landsat', x=x, y=y, z=z, period=period,
                                   year=year, month=month, visparam=visparam, composite_mode=compositeMode)
    if err is not None:
        logger.info(
            f"Rejected landsat/{x}/{y}/{z} reason={err.reason} "
            f"year={year} visparam={visparam} composite={compositeMode}"
        )
        return tile_error_response(status_code=err.status_code, reason=err.reason)

    try:
        # Create a lambda to pass composite mode to the sync function
        builder = lambda geom, dates, visparam_name: _create_landsat_layer_sync(geom, dates, visparam_name, compositeMode)
        return await _serve_tile("landsat", x, y, z,
                                 period, year, month,
                                 visparam, builder,
                                 compositeMode,
                                 refresh=refresh_requested(request))
    except HTTPException as exc:
        logger.error(f"Erro no tile landsat/{x}/{y}/{z}: {exc.detail}")
        return tile_error_response.from_exception(exc)
    except Exception as exc:
        logger.exception(f"Erro inesperado no tile landsat/{x}/{y}/{z}")
        return tile_error_response.from_exception(exc)



@router.post('/stac/inspection', status_code=202)
async def prepare_inspection(request: Request, hint: InspectionHint):
    from starlette.concurrency import run_in_threadpool
    from app.modules.stac import access, regional

    access.require_principal(request, hint.campaign_id)
    config = regional.eligible(await access.fetch_campaign(hint.campaign_id))
    try:
        queued = await run_in_threadpool(regional.enqueue, hint, config)
    except access.SERVICE_ERRORS:
        raise HTTPException(503, 'Fila regional indisponível') from None
    return {'queued': queued}


@router.post('/stac/grid')
async def grid_selection(request: Request, selection: GridSelection):
    from starlette.concurrency import run_in_threadpool
    from app.core.mongodb import get_points_collection
    from app.modules.stac import access, regional

    config = await access.authorize(request, selection.campaign_id)
    if 'stac_mode' not in config or config['layer'] != selection.layer:
        raise HTTPException(409, 'Campanha incompatível com a grade STAC')
    profile = config['visualizations'][0]
    if profile not in config['profiles']:
        raise HTTPException(403, 'Perfil padrão indisponível')
    result = dict(campaign=selection.campaign_id, mode=config['stac_mode'], years=config['years'],
                  profiles=config['profiles'], profile=profile, zoom=config['zooms'][0])
    if selection.point_id:
        points = await get_points_collection()
        point = await points.find_one({'_id': selection.point_id, 'campaign': selection.campaign_id,
                                       'pointMutationLock': {'$exists': False}}, {'lat': 1, 'lon': 1})
        if not point:
            raise HTTPException(404, 'Ponto indisponível na campanha')
        try:
            next(regional.stac_viewport(point, config))
        except (ValueError, KeyError, StopIteration):
            raise HTTPException(422, 'Coordenadas inválidas') from None
        result['point'] = {'lat': point['lat'], 'lon': point['lon']}
        hint = InspectionHint(campaign_id=selection.campaign_id, point_ids=[selection.point_id])
        try:
            queued = await run_in_threadpool(regional.enqueue, hint, config)
            result['preparation'] = 'queued' if queued else 'recent'
        except access.SERVICE_ERRORS:
            result['preparation'] = 'unavailable'
    return result


class SeriesContext(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)
    campaign_id: UUID
    layer: Literal['landsat', 's2_harmonized']
    lon: float = Field(strict=True, ge=-180, lt=180)
    lat: float = Field(strict=True, gt=-90, lt=90)
    first: int = Field(strict=True, ge=1985)
    last: int = Field(strict=True, ge=1985)


@router.post('/stac/tile/context', response_class=Response)
async def stac_tile_context(request: Request, context: TileContext):
    from app.modules.stac.access import context_tile_response
    return await context_tile_response(request, context)


@router.post('/stac/series/context')
async def stac_series_context(request: Request, context: SeriesContext):
    from kombu.exceptions import OperationalError
    from starlette.concurrency import run_in_threadpool
    from app.modules.stac import access, series

    try:
        access.require_context_principal(request, str(context.campaign_id))
        if context.first > context.last or context.last > datetime.now(timezone.utc).year:
            raise HTTPException(422, 'Período inválido')
        data = await run_in_threadpool(
            series.snapshot, context.layer, (context.lon, context.lat), context.first, context.last
        )
    except access.SERVICE_ERRORS + (OperationalError,) as exc:
        raise HTTPException(503, 'Série STAC indisponível', headers={'Retry-After': '60'}) from exc
    return Response(content=json.dumps(data, allow_nan=False), media_type='application/json',
                    headers={'Cache-Control': 'private, no-store'})


@router.get('/stac/series')
async def stac_series(request: Request, campaign_id: str, point_id: str, first: int, last: int):
    from kombu.exceptions import OperationalError
    from starlette.concurrency import run_in_threadpool
    from app.core.mongodb import get_points_collection
    from app.modules.stac import access, series

    access.require_principal(request, campaign_id)
    try:
        campaign = await access.fetch_campaign(campaign_id)
        config = access.configuration(campaign)
        if campaign.get('showTimeseries') is False:
            raise HTTPException(403, 'Séries desabilitadas')
        if 'stac_mode' not in config:
            raise HTTPException(409, 'A campanha não utiliza o STAC')
        if first > last or first not in config['years'] or last not in config['years']:
            raise HTTPException(422, 'Período fora da campanha')
        points = await get_points_collection()
        point = await points.find_one(
            {'_id': point_id, 'campaign': campaign_id, 'pointMutationLock': {'$exists': False}},
            {'lon': 1, 'lat': 1},
        )
        if not point:
            raise HTTPException(404, 'Ponto indisponível')
        data = await run_in_threadpool(series.snapshot, config['layer'], series.coordinates(point), first, last)
    except access.SERVICE_ERRORS + (OperationalError,) as exc:
        raise HTTPException(503, 'Série STAC indisponível', headers={'Retry-After': '60'}) from exc
    return Response(content=json.dumps(data, allow_nan=False), media_type='application/json',
                    headers={'Cache-Control': 'private, no-store'})
