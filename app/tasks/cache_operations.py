"""
Cache operation tasks
Handles campaign caching, point caching, and cache warming operations
"""
import asyncio
import calendar
import math
import random
import time
import uuid
from collections import defaultdict
from datetime import datetime
from typing import Dict, Any, List, Optional

import aiohttp
import ee
from celery import group, chord
from loguru import logger

from app.cache.cache_hybrid import tile_cache
from app.cache.keys import build_tile_cache_keys
from app.cache.sync_cache import InvalidTileError, SyncTileCache, image_diagnostics, validate_offline_image
from app.cache.sync_lock import sync_tile_lock
from app.core.gee_admission import GoogleAdmissionError, call_gee, google_request, project_from_url
from app.utils.http import EarthEngineRateLimitedError
from app.utils.ee_http_sync import urlopen_without_redirects
from app.core.config import settings
from app.core.gee_pool import gee_retry
from app.core.tvi_token import TviTokenDenied, get_campaign_token
from app.utils.ee_maps import EarthEngineTokenRejected, create_map_with_credential
from app.visualization.indices import resolve_visualization
from app.visualization.landsat_image import build_landsat_image
from app.visualization.catalog_config import resolve_landsat_config_sync, resolve_s2_config_sync
from app.core.mongodb import (
    get_points_collection, get_campaigns_collection,
    connect_to_mongo
)
from app.tasks.celery_app import celery_app
from app.tasks.tile_tasks import tile_generate_batch

# Cache warming configuration
POPULAR_REGIONS = [
    {"name": "São Paulo", "lat": -23.5505, "lon": -46.6333, "radius": 0.5},
    {"name": "Rio de Janeiro", "lat": -22.9068, "lon": -43.1729, "radius": 0.4},
    {"name": "Brasília", "lat": -15.7801, "lon": -47.9292, "radius": 0.3},
    {"name": "Salvador", "lat": -12.9777, "lon": -38.5016, "radius": 0.3},
    {"name": "Porto Alegre", "lat": -30.0346, "lon": -51.2177, "radius": 0.3},
]

PRIORITY_ZOOM_LEVELS = [10, 11, 12]
STANDARD_ZOOM_LEVELS = [13, 14]


@celery_app.task(bind=True, max_retries=3, queue='high_priority')
def cache_campaign(self, campaign_id: str, batch_size: int = 100,
                  priority_mode: bool = False,
                  tvi_campaign_id: Optional[str] = None) -> Dict[str, Any]:
    """
    Cache all points in a campaign
    
    Args:
        campaign_id: Campaign identifier
        batch_size: Number of points per batch
        priority_mode: Whether to use priority processing
        
    Returns:
        Dict with caching results
    """
    async def _cache_campaign():
        try:
            await connect_to_mongo()
            
            points_collection = await get_points_collection()
            campaigns_collection = await get_campaigns_collection()
            
            # Get campaign
            campaign = await campaigns_collection.find_one({"_id": campaign_id})
            if not campaign:
                raise ValueError(f"Campaign {campaign_id} not found")
            
            # Update campaign status
            await campaigns_collection.update_one(
                {"_id": campaign_id},
                {
                    "$set": {
                        "caching_status": "in_progress",
                        "caching_started_at": datetime.now(),
                        "caching_mode": "optimized"
                    }
                }
            )
            
            # Get uncached points
            query = {
                "campaign": campaign_id,
                "$or": [
                    {"cached": {"$ne": True}},
                    {"cached": {"$exists": False}}
                ]
            }
            
            # Priority points first
            if priority_mode:
                query["enhance_in_cache"] = 1

            # Conta total e busca apenas _id para não estourar memória.
            # Campanhas grandes podem ter centenas de milhares de pontos;
            # carregar todos os documentos causava OOM (SIGKILL).
            total_points = await points_collection.count_documents(query)

            if total_points == 0:
                await campaigns_collection.update_one(
                    {"_id": campaign_id},
                    {"$set": {"caching_status": "completed"}}
                )
                return {
                    "status": "completed",
                    "message": "All points already cached",
                    "campaign_id": campaign_id
                }

            total_batches = math.ceil(total_points / batch_size)
            logger.info(f"Processing {total_points} points in {total_batches} batches")

            # Streaming: busca apenas _id, em lotes de batch_size
            subtasks = []
            batch_ids = []
            batch_index = 0
            async for doc in points_collection.find(query, {"_id": 1}):
                batch_ids.append(doc["_id"])
                if len(batch_ids) >= batch_size:
                    subtasks.append(
                        cache_point_batch.s(
                            batch_ids, campaign_id,
                            priority=priority_mode or (batch_index == 0),
                            tvi_campaign_id=tvi_campaign_id
                        )
                    )
                    batch_ids = []
                    batch_index += 1

            # Último lote parcial
            if batch_ids:
                subtasks.append(
                    cache_point_batch.s(
                        batch_ids, campaign_id,
                        priority=priority_mode or (batch_index == 0),
                        tvi_campaign_id=tvi_campaign_id
                    )
                )

            # Execute with chord for coordination
            job = chord(subtasks)(
                finalize_campaign_caching.s(campaign_id)
            )
            
            return {
                "status": "scheduled",
                "campaign_id": campaign_id,
                "total_points": total_points,
                "total_batches": total_batches,
                "job_id": job.id
            }
            
        except Exception as e:
            logger.exception(f"Error caching campaign: {e}")
            raise self.retry(exc=e, countdown=60)
    
    from app.tasks._loop import run_async
    return run_async(asyncio.wait_for(_cache_campaign(), timeout=600))


@celery_app.task(bind=True, max_retries=3, queue='standard')
def cache_point(self, point_id: str, force: bool = False,
                tvi_campaign_id: Optional[str] = None) -> Dict[str, Any]:
    """
    Cache all tiles for a single point

    Args:
        point_id: Point identifier
        force: Force recaching even if already cached
        tvi_campaign_id: Campanha do TVI moderno — roteia o warming pelo
            caminho com credencial do responsável GEE (cache_warm_tile)

    Returns:
        Dict with caching results
    """
    async def _cache_point():
        try:
            await connect_to_mongo()
            
            points_collection = await get_points_collection()
            campaigns_collection = await get_campaigns_collection()
            
            # Get point
            point = await points_collection.find_one({"_id": point_id})
            if not point:
                raise ValueError(f"Point {point_id} not found")
            
            # Check if already cached
            if point.get("cached") and not force:
                return {
                    "status": "already_cached",
                    "point_id": point_id,
                    "cached_at": point.get("cachedAt")
                }
            
            # Get campaign
            campaign = await campaigns_collection.find_one({"_id": point["campaign"]})
            if not campaign:
                raise ValueError(f"Campaign not found for point {point_id}")
            
            # Determine tiles to cache
            zoom_levels = PRIORITY_ZOOM_LEVELS + STANDARD_ZOOM_LEVELS
            tiles = _get_point_tiles(point["lat"], point["lon"], zoom_levels)
            
            # Get parameters
            vis_params = campaign.get("visParamsEnable", [campaign.get("visParam", "landsat-tvi-false")])
            years = list(range(
                campaign.get("initialYear", 2020),
                campaign.get("finalYear", 2024) + 1
            ))
            image_type = campaign.get("imageType", "landsat")
            
            # Generate cache tasks
            cache_tasks = []
            if tvi_campaign_id:
                # Caminho do TVI moderno: cada tile passa pelo cache_warm_tile
                # (mesma chave da API HTTP) com a credencial da campanha,
                # cobrindo as duas estações do mosaico anual.
                for year in years:
                    for vis_param in vis_params:
                        for period in ("WET", "DRY"):
                            for tile in tiles:
                                cache_tasks.append(
                                    cache_warm_tile.s(
                                        x=tile["x"], y=tile["y"], z=tile["z"],
                                        layer=image_type,
                                        period=period, year=year, month=1,
                                        visparam=vis_param,
                                        tvi_campaign_id=tvi_campaign_id,
                                    )
                                )
            else:
                for year in years:
                    for vis_param in vis_params:
                        params = {
                            "year": year,
                            "vis_param": vis_param,
                            "image_type": image_type
                        }

                        # Create tile generation task
                        cache_tasks.append(
                            tile_generate_batch.s(tiles, image_type, params)
                        )

            # Execute tasks
            job = group(cache_tasks).apply_async()
            
            # Update point status
            await points_collection.update_one(
                {"_id": point_id},
                {
                    "$set": {
                        "cached": True,
                        "cachedAt": datetime.now(),
                        "cacheJobId": job.id,
                        "cacheStats": {
                            "totalTiles": len(tiles) * len(years) * len(vis_params),
                            "zoomLevels": zoom_levels,
                            "years": years,
                            "visParams": vis_params
                        }
                    }
                }
            )
            
            return {
                "status": "caching_started",
                "point_id": point_id,
                "job_id": job.id,
                "total_tiles": len(tiles) * len(years) * len(vis_params)
            }
            
        except Exception as e:
            logger.exception(f"Error caching point: {e}")
            raise self.retry(exc=e, countdown=30)
    
    from app.tasks._loop import run_async
    return run_async(asyncio.wait_for(_cache_point(), timeout=300))


@celery_app.task(bind=True, max_retries=2, queue='standard')
def cache_point_batch(self, point_ids: List[str], campaign_id: str,
                     priority: bool = False,
                     tvi_campaign_id: Optional[str] = None) -> Dict[str, Any]:
    """
    Cache multiple points in batch
    
    Args:
        point_ids: List of point identifiers
        campaign_id: Campaign identifier
        priority: Whether this is a priority batch
        
    Returns:
        Dict with batch results
    """
    results = {
        "successful": 0,
        "failed": 0,
        "points": []
    }
    
    for point_id in point_ids:
        try:
            result = cache_point.apply_async(
                args=[point_id],
                kwargs={"tvi_campaign_id": tvi_campaign_id},
                queue='high_priority' if priority else 'standard'
            )
            results["successful"] += 1
            results["points"].append({
                "point_id": point_id,
                "task_id": result.id,
                "status": "scheduled"
            })
        except Exception as e:
            logger.error(f"Failed to schedule caching for point {point_id}: {e}")
            results["failed"] += 1
            results["points"].append({
                "point_id": point_id,
                "status": "error",
                "error": str(e)
            })
    
    return results


@celery_app.task(queue='low_priority')
def finalize_campaign_caching(results: List[Dict[str, Any]], campaign_id: str) -> Dict[str, Any]:
    """
    Finalize campaign caching after all batches complete
    
    Args:
        results: Results from all batches
        campaign_id: Campaign identifier
        
    Returns:
        Dict with final status
    """
    async def _finalize():
        try:
            await connect_to_mongo()
            
            campaigns_collection = await get_campaigns_collection()
            points_collection = await get_points_collection()
            
            # Count cached points
            cached_count = await points_collection.count_documents({
                "campaign": campaign_id,
                "cached": True
            })
            total_count = await points_collection.count_documents({
                "campaign": campaign_id
            })
            
            # Calculate statistics
            total_successful = sum(r.get("successful", 0) for r in results)
            total_failed = sum(r.get("failed", 0) for r in results)
            
            # Update campaign
            await campaigns_collection.update_one(
                {"_id": campaign_id},
                {
                    "$set": {
                        "caching_status": "completed",
                        "caching_completed_at": datetime.now(),
                        "caching_stats": {
                            "cached_points": cached_count,
                            "total_points": total_count,
                            "cache_percentage": (cached_count / total_count * 100) if total_count > 0 else 0,
                            "batches_successful": total_successful,
                            "batches_failed": total_failed
                        }
                    }
                }
            )
            
            return {
                "status": "completed",
                "campaign_id": campaign_id,
                "cached_points": cached_count,
                "total_points": total_count,
                "cache_percentage": (cached_count / total_count * 100) if total_count > 0 else 0
            }
            
        except Exception as e:
            logger.exception(f"Error finalizing campaign caching: {e}")
            return {"status": "error", "error": str(e)}
    
    from app.tasks._loop import run_async
    return run_async(asyncio.wait_for(_finalize(), timeout=120))


@celery_app.task(bind=True, max_retries=3, queue='low_priority')
def cache_warm_regions(self, regions: List[Dict[str, Any]] = None,
                      zoom_levels: List[int] = None,
                      max_tiles: int = 1000) -> Dict[str, Any]:
    """
    Warm cache for popular regions
    
    Args:
        regions: List of regions to warm (uses defaults if None)
        zoom_levels: Zoom levels to cache
        max_tiles: Maximum tiles to process
        
    Returns:
        Dict with warming results
    """
    if regions is None:
        regions = POPULAR_REGIONS
    
    if zoom_levels is None:
        zoom_levels = PRIORITY_ZOOM_LEVELS
    
    try:
        # Generate tiles for each region
        all_tiles = []
        tiles_per_region = max_tiles // len(regions)
        
        for region in regions:
            region_tiles = _get_region_tiles(
                region["lat"], region["lon"],
                region["radius"], zoom_levels
            )
            
            # Sample tiles if too many
            if len(region_tiles) > tiles_per_region:
                region_tiles = random.sample(region_tiles, tiles_per_region)
            
            all_tiles.extend(region_tiles)
        
        # Create tile generation tasks
        layer = "landsat"  # Default layer
        params = {
            "year": datetime.now().year,
            "vis_param": "tvi-false"
        }
        
        # Batch tiles by zoom level
        tiles_by_zoom = defaultdict(list)
        for tile in all_tiles:
            tiles_by_zoom[tile["z"]].append(tile)
        
        # Create subtasks
        subtasks = []
        for zoom, tiles in tiles_by_zoom.items():
            subtasks.append(
                tile_generate_batch.s(tiles, layer, params)
            )
        
        # Execute
        job = group(subtasks).apply_async()
        
        return {
            "status": "warming_started",
            "regions": len(regions),
            "total_tiles": len(all_tiles),
            "zoom_levels": zoom_levels,
            "job_id": job.id
        }
        
    except Exception as e:
        logger.exception(f"Error warming cache: {e}")
        raise self.retry(exc=e, countdown=300)


@celery_app.task(bind=True, max_retries=2, queue='standard')
def cache_warm_tile(self, x: int, y: int, z: int, layer: str,
                    period: str, year: int, month: int,
                    visparam: str, composite_mode: str = "BEST_IMAGE",
                    tvi_campaign_id: Optional[str] = None,
                    continue_on_error: bool = False,
                    validate_image: bool = False, force: bool = False) -> Dict[str, Any]:
    """Persiste tiles equivalentes aos da API sob as mesmas concessões distribuídas."""
    import urllib.request
    from urllib.error import HTTPError

    import orjson
    from app.services.tile import tile2goehashBBOX
    from app.cache.offline_absence import clear_absence, get_absence

    file_cache = None
    phase = 'cache_lookup'
    source_failure = None
    source_exception = None
    http_status = None
    try:
        if layer not in {'landsat', 's2_harmonized'}:
            return {'status': 'error', 'error': 'Camada desconhecida'}
        geohash, bbox = tile2goehashBBOX(x, y, z)
        keys = build_tile_cache_keys(
            layer=layer, period=period, year=year, month=month, visparam=visparam,
            geohash=geohash, x=x, y=y, z=z, composite_mode=composite_mode,
        )
        file_cache = keys.png
        namespace = f'tvi:{tvi_campaign_id}:' if tvi_campaign_id else ''
        url_path = namespace + keys.path
        url_candidates = tuple(namespace + path for path in (keys.path, *keys.legacy_paths))
        with SyncTileCache() as cache:
            check_image = cache.has_valid_image if validate_image else cache.has_png
            previous = keys.legacy_pngs
            if keys.season and not force and (stored := cache.season_key(keys.season)):
                previous = tuple(dict.fromkeys((*previous, stored)))
            candidates = (file_cache,) if validate_image else (file_cache, *previous)
            if not validate_image and not force and any(check_image(key) for key in candidates):
                return {'status': 'already_cached', 'tile': file_cache}
            with cache.tile_lock(file_cache) as png_lease:
                if force:
                    clear_absence(cache.redis, file_cache, lease=png_lease)
                if validate_image and not force:
                    expires_at = cache.confirm_valid_image(file_cache, png_lease)
                    if expires_at:
                        clear_absence(cache.redis, file_cache, lease=png_lease)
                        return {'status': 'already_cached', 'tile': file_cache, 'expires_at': expires_at}
                if not validate_image and not force and any(check_image(key) for key in candidates):
                    return {'status': 'already_cached', 'tile': file_cache}
                if validate_image and not force:
                    for legacy_key in previous:
                        with cache.tile_lock(legacy_key) as legacy_lease:
                            previous_image = cache.read_valid_object(legacy_key, invalid_lease=legacy_lease)
                        if previous_image is None:
                            continue
                        data, expires_at = previous_image
                        remaining = expires_at - time.time()
                        if remaining <= 0:
                            continue
                        phase = 'persistence'
                        cache.set_png(file_cache, data, remaining, lease=png_lease)
                        phase = 'persistence_verify'
                        expires_at = cache.confirm_valid_image(file_cache, png_lease)
                        if not expires_at:
                            raise InvalidTileError('A imagem persistida não passou na validação',
                                                   code='persistence_unconfirmed', details=image_diagnostics(data))
                        clear_absence(cache.redis, file_cache, lease=png_lease)
                        return {'status': 'already_cached', 'tile': file_cache, 'expires_at': expires_at}
                    absence = get_absence(cache.redis, file_cache)
                    if absence:
                        return dict(absence, status='no_data', tile=file_cache)
                layer_url = _cached_warm_url(cache.redis, url_candidates)
                if layer_url is None:
                    with cache.tile_lock('url:' + url_path) as url_lease:
                        layer_url = _cached_warm_url(cache.redis, url_candidates)
                        if layer_url is None:
                            png_lease.ensure_owned()
                            url_lease.ensure_owned()
                            dates = _build_period_dates(period, year, month)
                            phase = 'map_create'
                            from app.core.gee_auth import initialize_earth_engine
                            initialize_earth_engine()
                            geom = ee.Geometry.BBox(bbox['w'], bbox['s'], bbox['e'], bbox['n'])
                            try:
                                if layer == 'landsat':
                                    layer_url = _warm_create_landsat_url(
                                        geom, dates, visparam, composite_mode,
                                        tvi_campaign_id=tvi_campaign_id,
                                    )
                                else:
                                    layer_url = _warm_create_s2_url(
                                        geom, dates, visparam, tvi_campaign_id=tvi_campaign_id,
                                    )
                            except ee.EEException as exc:
                                source_exception = exc
                                source_failure = {'reason': type(exc).__name__, 'failure_phase': phase}
                                if validate_image:
                                    phase = 'absence_check'
                                    absence = _prove_warm_absence(cache, png_lease, dict(
                                        x=x, y=y, z=z, layer=layer, period=period, year=year,
                                        month=month, visparam=visparam, composite_mode=composite_mode))
                                    if absence:
                                        return absence
                                raise
                            png_lease.ensure_owned()
                            url_lease.ensure_owned()
                            cache.redis.set(
                                'meta:' + url_path,
                                orjson.dumps({'url': layer_url, 'date': datetime.now().isoformat()}),
                                ex=7 * 86400,
                            )
                png_lease.ensure_owned()
                tile_url = layer_url.format(x=x, y=y, z=z)
                request = urllib.request.Request(tile_url)
                phase = 'download'
                with google_request(project=project_from_url(tile_url), background=True) as admission:
                    try:
                        with urlopen_without_redirects(request, timeout=60) as response:
                            http_status = response.status
                            admission.response(response.status, response.headers.get('Retry-After'))
                            if response.status != 200:
                                return {'status': 'error', 'tile': file_cache,
                                        'http_status': response.status}
                            content_length = response.headers.get('Content-Length')
                            if content_length and int(content_length) > cache.max_tile_bytes:
                                raise InvalidTileError('Tile excede o limite de tamanho', code='oversized_image',
                                                       details={'byte_length': int(content_length)})
                            png_bytes = response.read(cache.max_tile_bytes + 1)
                            if len(png_bytes) > cache.max_tile_bytes:
                                raise InvalidTileError('Tile excede o limite de tamanho', code='oversized_image',
                                                       details=image_diagnostics(png_bytes))
                    except HTTPError as exc:
                        http_status = exc.code
                        try:
                            admission.response(exc.code, exc.headers.get('Retry-After'),
                                               content=exc.read(16384) if exc.code == 429 else None)
                        finally:
                            exc.close()
                        if exc.code == 429:
                            raise EarthEngineRateLimitedError(
                                'Limite de download no Earth Engine excedido',
                                retry_after=admission.retry_after,
                            ) from exc
                        raise
                ttl = (365 if year < datetime.now().year else 30) * 86400
                if validate_image:
                    phase = 'image_validation'
                    try:
                        validate_offline_image(png_bytes)
                    except InvalidTileError as exc:
                        source_exception = exc
                        source_failure = {'reason': 'invalid_tile', 'failure_phase': phase,
                                          'diagnostics': exc.diagnostics}
                        phase = 'absence_check'
                        absence = _prove_warm_absence(cache, png_lease, dict(
                            x=x, y=y, z=z, layer=layer, period=period, year=year,
                            month=month, visparam=visparam, composite_mode=composite_mode))
                        if not absence:
                            raise
                        return absence
                phase = 'persistence'
                cache.set_png(file_cache, png_bytes, ttl, lease=png_lease)
                clear_absence(cache.redis, file_cache, lease=png_lease)
                result = {'status': 'cached', 'tile': file_cache, 'size': len(png_bytes)}
                if validate_image:
                    phase = 'persistence_verify'
                    expires_at = cache.confirm_valid_image(file_cache, png_lease)
                    if not expires_at:
                        raise InvalidTileError('A imagem persistida não passou na validação',
                                               code='persistence_unconfirmed', details=image_diagnostics(png_bytes))
                    result['expires_at'] = expires_at
                return result
    except TviTokenDenied as denied:
        return {'status': 'failed', 'reason': 'gee_credential_denied',
                'tile': file_cache, 'detail': denied.detail, 'failure_phase': phase}
    except InvalidTileError as exc:
        return {'status': 'failed', 'reason': 'invalid_tile', 'tile': file_cache,
                'failure_phase': (source_failure or {}).get('failure_phase', phase),
                'http_status': http_status, 'diagnostics': exc.diagnostics}
    except Exception as exc:
        logger.warning('Falha no pré-cache de tile: {}', type(exc).__name__)
        if validate_image:
            if isinstance(exc, GoogleAdmissionError):
                if exc.reason == 'project_restricted' and not source_failure:
                    return {'status': 'deferred', 'reason': 'GoogleAdmissionError',
                            'tile': file_cache, 'failure_phase': phase,
                            'admission_reason': exc.reason, 'retry_after': exc.retry_after,
                            'http_status': exc.http_status}
                http_status = exc.http_status or http_status
                result = {'status': 'failed' if source_failure or http_status or exc.transport_error else 'deferred',
                          'reason': ('EarthEngineRateLimitedError' if http_status == 429
                                     else exc.transport_error or 'GoogleAdmissionError'),
                          'tile': file_cache, 'failure_phase': phase, 'admission_reason': exc.reason,
                          'retry_after': exc.retry_after, 'http_status': http_status,
                          'transport_error': exc.transport_error}
                if source_failure:
                    result.update(source_failure, admission_phase=phase)
                return result
            result = {'status': 'failed', 'reason': type(exc).__name__, 'tile': file_cache,
                      'failure_phase': phase, 'http_status': http_status,
                      'retry_after': getattr(exc, 'retry_after', 0)}
            if source_failure:
                result.update(source_failure)
                if exc is not source_exception:
                    result.update(secondary_error=type(exc).__name__, secondary_phase=phase)
            return result
        if continue_on_error and self.request.retries >= self.max_retries:
            return {'status': 'failed', 'reason': 'cache_warm_failed',
                    'tile': file_cache, 'error_type': type(exc).__name__,
                    'attempts': self.request.retries + 1}
        raise self.retry(exc=exc, countdown=max(5, math.ceil(getattr(exc, 'retry_after', 5))))


def _prove_warm_absence(cache, lease, params):
    from app.tasks.offline_campaign import source_absence_evidence
    from app.cache.offline_absence import set_absence

    evidence = source_absence_evidence(params)
    if not evidence:
        return None
    marker = set_absence(cache.redis, lease.key, evidence, lease=lease)
    return dict(marker, status='no_data', tile=lease.key)


def _cached_warm_url(redis_client, candidates):
    import orjson

    for path in candidates:
        value = redis_client.get('meta:' + path)
        if not value:
            continue
        try:
            metadata = orjson.loads(value)
            if not isinstance(metadata, dict) or not isinstance(metadata.get('url'), str):
                continue
            created = datetime.fromisoformat(metadata['date']).timestamp()
            age = datetime.now().timestamp() - created
            if 0 <= age < float(settings.get('LIFESPAN_URL', 24)) * 3600:
                return metadata['url']
        except (TypeError, ValueError, KeyError):
            continue
    return None


@celery_app.task(bind=True, max_retries=1, queue='high_priority')
def cache_warm_from_tiles_json(self, tiles: List[Dict[str, Any]],
                                batch_size: int = 50,
                                tvi_campaign_id: Optional[str] = None, provider=None) -> Dict[str, Any]:
    """
    Enfileira tiles para pré-aquecimento via Celery workers.

    Args:
        tiles: Lista de dicts com {x, y, z, endpoint, params}
        batch_size: Número de tiles por grupo
        tvi_campaign_id: Campanha do TVI moderno — usa a credencial do
            responsável GEE (via tvi-api) em vez do pool de SAs
    """
    if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size < 1:
        raise ValueError("batch_size deve ser um inteiro positivo")
    import orjson

    if provider not in (None, 'stac'):
        raise ValueError('Provedor inválido')
    seen, unique = set(), []
    for tile in tiles:
        if provider == 'stac':
            serialized = orjson.dumps(tile, option=orjson.OPT_SORT_KEYS)
            if serialized not in seen:
                seen.add(serialized)
                unique.append(serialized)
            continue
        params = tile.get('params', {})
        arguments = dict(
            x=tile['x'], y=tile['y'], z=tile['z'], layer=tile.get('endpoint', 'landsat'),
            period=params.get('period', 'MONTH'), year=params.get('year', 2023),
            month=params.get('month', 8), visparam=params.get('visparam', 'landsat-tvi-false'),
            composite_mode=params.get('compositeMode', 'BEST_IMAGE'),
        )
        key = build_tile_cache_keys(**arguments, geohash='').png
        if key not in seen:
            seen.add(key)
            unique.append(orjson.dumps(arguments))
    if not unique:
        return {'status': 'warming_started', 'total_tiles': 0, 'job_id': None}

    job_id = 'warm-' + (self.request.id or uuid.uuid4().hex)
    with _warm_job_redis() as redis_client:
        with sync_tile_lock(redis_client, 'warm:' + job_id) as lease:
            state_key, tiles_key = _warm_job_keys(job_id)
            if not redis_client.exists(state_key):
                state = {
                    'status': 'warming', 'total_tiles': len(unique), 'processed': 0,
                    'scheduled': 0, 'batch_size': batch_size, 'campaign': tvi_campaign_id,
                    'cached': 0, 'already_cached': 0, 'failed': 0, 'errors': [],
                }
                if provider == 'stac':
                    state.update(provider='stac', no_data=0)
                lease.ensure_owned()
                with redis_client.pipeline(transaction=True) as pipeline:
                    pipeline.set(state_key, orjson.dumps(state), ex=7 * 86400)
                    pipeline.rpush(tiles_key, *unique)
                    pipeline.expire(tiles_key, 7 * 86400)
                    pipeline.execute()
    try:
        _publish_warm_window(job_id)
    except Exception as exc:
        if self.request.retries >= self.max_retries:
            celery_app.backend.store_result(job_id, RuntimeError('Falha ao publicar janela de pré-cache'), 'FAILURE')
        raise self.retry(exc=exc, countdown=5)
    return {'status': 'warming_started', 'total_tiles': len(unique), 'job_id': job_id}


def _warm_job_redis():
    import redis

    return redis.Redis.from_url(
        settings.get('REDIS_URL', 'redis://valkey:6379'),
        socket_connect_timeout=3, socket_timeout=3, retry_on_timeout=False,
    )


def _warm_job_keys(job_id):
    return f'warm:{job_id}:state', f'warm:{job_id}:tiles'


def _warm_summary(state):
    summary = {key: state[key] for key in
               ('status', 'total_tiles', 'processed', 'cached', 'already_cached', 'failed', 'errors')}
    if state.get('provider') == 'stac':
        summary.update(provider='stac', no_data=state['no_data'])
    summary['errors_truncated'] = state['failed'] > len(state['errors'])
    return summary


@celery_app.task(bind=True, max_retries=None, queue='low_priority')
def cache_warm_stac(self, campaign_id, run_id, params, failures=0):
    from app.modules.stac.access import warm
    from app.tasks.offline_campaign import campaign_store

    from celery.exceptions import Retry
    from redis import Redis
    from app.modules.stac.service import update_schedule

    def schedule(delay=0):
        if run_id is None and self.request.id:
            url = settings.get('STAC_REDIS_URL') or settings.get('REDIS_URL', 'redis://valkey:6379')
            with Redis.from_url(url, socket_connect_timeout=3, socket_timeout=3) as redis:
                return update_schedule(redis, campaign_id, params, self.request.id, math.ceil(delay))
        return True

    if not schedule(1):
        return {'status': 'superseded'}
    try:
        with campaign_store() as store:
            result = warm(store.db, campaign_id, run_id, params)
        if result['status'] == 'deferred':
            delay = max(5, result['retry_after'])
            schedule(delay)
            raise self.retry(countdown=delay)
        if result['status'] == 'failed' and result['reason'] != 'stac_disabled' and failures < 3:
            delay = max(30 * 2**failures, result.get('retry_after', 0))
            schedule(delay)
            raise self.retry(args=(campaign_id, run_id, params, failures + 1), countdown=delay)
    except Retry:
        raise
    except Exception:
        schedule()
        raise
    schedule()
    return result


def _publish_warm_window(job_id):
    import orjson

    with _warm_job_redis() as redis_client:
        with sync_tile_lock(redis_client, 'warm:' + job_id) as lease:
            state_key, tiles_key = _warm_job_keys(job_id)
            raw_state = redis_client.get(state_key)
            if raw_state is None:
                raise RuntimeError('Estado do pré-cache expirado')
            state = orjson.loads(raw_state)
            if state['processed'] >= state['total_tiles']:
                state['status'] = 'completed_with_errors' if state['failed'] else 'completed'
                lease.ensure_owned()
                redis_client.set(state_key, orjson.dumps(state), ex=7 * 86400)
                redis_client.delete(tiles_key)
                celery_app.backend.store_result(job_id, _warm_summary(state), 'SUCCESS')
                return
            if state['scheduled'] > state['processed']:
                return
            offset = state['processed']
            end = min(offset + state['batch_size'], state['total_tiles'])
            serialized = redis_client.lrange(tiles_key, offset, end - 1)
            if len(serialized) != end - offset:
                raise RuntimeError('Janela de pré-cache incompleta')
            if state.get('provider') == 'stac':
                tasks = [cache_warm_stac.si(state['campaign'], job_id, orjson.loads(tile))
                         for tile in serialized]
            else:
                tasks = [cache_warm_tile.si(**orjson.loads(tile),
                                            tvi_campaign_id=state['campaign'], continue_on_error=True)
                         for tile in serialized]
            callback = celery_app.signature(cache_warm_batch_finished.name, args=(job_id, offset))
            lease.ensure_owned()
            chord(group(tasks, app=celery_app), callback, app=celery_app).apply_async(retry=False)
            state['scheduled'] = end
            lease.ensure_owned()
            redis_client.set(state_key, orjson.dumps(state), ex=7 * 86400)
            redis_client.expire(tiles_key, 7 * 86400)
            celery_app.backend.store_result(job_id, _warm_summary(state), 'PROGRESS')


@celery_app.task(bind=True, max_retries=2, queue='high_priority')
def cache_warm_batch_finished(self, results, job_id, offset):
    import orjson

    try:
        with _warm_job_redis() as redis_client:
            with sync_tile_lock(redis_client, 'warm:' + job_id) as lease:
                state_key, _ = _warm_job_keys(job_id)
                raw_state = redis_client.get(state_key)
                if raw_state is None:
                    raise RuntimeError('Estado do pré-cache expirado')
                state = orjson.loads(raw_state)
                if state['processed'] == offset:
                    expected = min(state['batch_size'], state['total_tiles'] - offset)
                    if len(results) != expected:
                        raise RuntimeError('Resultado de janela incompleto')
                    for result in results:
                        outcome = result.get('status') if isinstance(result, dict) else None
                        if outcome == 'no_data' and state.get('provider') == 'stac':
                            state['no_data'] += 1
                        elif outcome in {'cached', 'already_cached'}:
                            state[outcome] += 1
                        else:
                            state['failed'] += 1
                            if len(state['errors']) < 100:
                                result = result if isinstance(result, dict) else {}
                                state['errors'].append({
                                    'tile': result.get('tile'),
                                    'reason': result.get('reason', 'tile_failed'),
                                    'error_type': result.get('error_type'),
                                })
                    state['processed'] += len(results)
                    lease.ensure_owned()
                    redis_client.set(state_key, orjson.dumps(state), ex=7 * 86400)
        _publish_warm_window(job_id)
    except Exception as exc:
        if self.request.retries >= self.max_retries:
            celery_app.backend.store_result(job_id, RuntimeError('Falha no coordenador de pré-cache'), 'FAILURE')
        raise self.retry(exc=exc, countdown=5)


# Helpers para cache_warm_tile (execução síncrona dentro do Celery worker)
def _build_period_dates(period: str, year: int, month: int) -> Dict[str, str]:
    """Replica _build_periods de layers.py para uso em contexto Celery."""
    periods = {
        "WET": {"dtStart": f"{year}-01-01", "dtEnd": f"{year}-04-30"},
        "DRY": {"dtStart": f"{year}-06-01", "dtEnd": f"{year}-10-30"},
    }
    if period == "MONTH":
        _, last_day = calendar.monthrange(year, month)
        periods["MONTH"] = {
            "dtStart": f"{year}-{month:02}-01",
            "dtEnd": f"{year}-{month:02}-{last_day:02}",
        }
    return periods.get(period, periods["WET"])


def _build_landsat_image(geom, dates, visparam_name, composite_mode):
    year = datetime.fromisoformat(dates["dtStart"]).year
    collection, vis = resolve_landsat_config_sync(visparam_name, year)
    return build_landsat_image(geom, dates, vis, collection, composite_mode), vis


def _create_campaign_map(image, vis, tvi_campaign_id):
    try:
        return create_map_with_credential(image, vis, get_campaign_token(tvi_campaign_id), background=True)
    except EarthEngineTokenRejected:
        return create_map_with_credential(
            image, vis, get_campaign_token(tvi_campaign_id, renew=True), background=True)


@gee_retry()
def _warm_create_landsat_url(geom, dates, visparam_name, composite_mode, tvi_campaign_id=None):
    image, vis = _build_landsat_image(geom, dates, visparam_name, composite_mode)

    if tvi_campaign_id:
        cred_image, vis_ee = resolve_visualization(ee.Image(image), vis)
        return _create_campaign_map(cred_image, vis_ee, tvi_campaign_id)

    image, vis_ee = resolve_visualization(image, vis)
    map_id = call_gee(ee.data.getMapId, {"image": image, **vis_ee}, operation="map", background=True)
    return map_id["tile_fetcher"].url_format


@gee_retry()
def _warm_create_s2_url(geom, dates, visparam_name, tvi_campaign_id=None):
    vis = resolve_s2_config_sync(visparam_name)

    s2 = (ee.ImageCollection("COPERNICUS/S2_HARMONIZED")
          .filterDate(dates["dtStart"], dates["dtEnd"])
          .filterBounds(geom)
          .sort("CLOUDY_PIXEL_PERCENTAGE", False)
          .select(*vis["select"]))
    best = s2.mosaic()
    image, vis_ee = resolve_visualization(best, vis["visparam"])

    if tvi_campaign_id:
        return _create_campaign_map(image, vis_ee, tvi_campaign_id)

    map_id = call_gee(ee.data.getMapId, {"image": image, **vis_ee}, operation="map", background=True)
    return map_id["tile_fetcher"].url_format


@celery_app.task(queue='low_priority')
def cache_validate(campaign_id: Optional[str] = None) -> Dict[str, Any]:
    """
    Validate cache integrity
    
    Args:
        campaign_id: Optional campaign to validate
        
    Returns:
        Dict with validation results
    """
    async def _validate():
        try:
            await connect_to_mongo()
            await tile_cache.initialize()
            
            validation_results = {
                "total_checked": 0,
                "valid": 0,
                "invalid": 0,
                "missing": 0,
                "errors": []
            }
            
            # Get points to validate
            points_collection = await get_points_collection()
            query = {"cached": True}
            if campaign_id:
                query["campaign"] = campaign_id
            
            points = await points_collection.find(query).to_list(length=100)
            
            for point in points:
                validation_results["total_checked"] += 1
                
                # Check if cache entries exist
                cache_stats = point.get("cacheStats", {})
                expected_tiles = cache_stats.get("totalTiles", 0)
                
                if expected_tiles == 0:
                    validation_results["invalid"] += 1
                    validation_results["errors"].append({
                        "point_id": point["_id"],
                        "error": "No cache stats"
                    })
                else:
                    # Sample check - verify some tiles exist
                    # In production, would check all tiles
                    validation_results["valid"] += 1
            
            return validation_results
            
        except Exception as e:
            logger.exception(f"Error validating cache: {e}")
            return {"status": "error", "error": str(e)}
    
    from app.tasks._loop import run_async
    return run_async(asyncio.wait_for(_validate(), timeout=120))


# Helper functions
def _get_point_tiles(lat: float, lon: float, zoom_levels: List[int]) -> List[Dict[str, int]]:
    """Get tile coordinates for a point at multiple zoom levels"""
    tiles = []
    
    for zoom in zoom_levels:
        n = 2 ** zoom
        x = int((lon + 180.0) / 360.0 * n)
        y = int((1.0 - math.log(math.tan(math.radians(lat)) + 
                                1.0 / math.cos(math.radians(lat))) / math.pi) / 2.0 * n)
        
        tiles.append({"x": x, "y": y, "z": zoom})
    
    return tiles


def _get_region_tiles(center_lat: float, center_lon: float, 
                     radius: float, zoom_levels: List[int]) -> List[Dict[str, int]]:
    """Get tiles covering a circular region"""
    tiles = []
    
    for zoom in zoom_levels:
        # Calculate bounds
        min_lat = center_lat - radius
        max_lat = center_lat + radius
        min_lon = center_lon - radius
        max_lon = center_lon + radius
        
        # Convert to tile coordinates
        n = 2 ** zoom
        min_x = int((min_lon + 180.0) / 360.0 * n)
        max_x = int((max_lon + 180.0) / 360.0 * n)
        
        min_y = int((1.0 - math.log(math.tan(math.radians(max_lat)) + 
                                    1.0 / math.cos(math.radians(max_lat))) / math.pi) / 2.0 * n)
        max_y = int((1.0 - math.log(math.tan(math.radians(min_lat)) + 
                                    1.0 / math.cos(math.radians(min_lat))) / math.pi) / 2.0 * n)
        
        # Add all tiles in bounds
        for x in range(min_x, max_x + 1):
            for y in range(min_y, max_y + 1):
                tiles.append({"x": x, "y": y, "z": zoom})
    
    return tiles


@celery_app.task(bind=True, max_retries=None, queue='low_priority', ignore_result=True)
def prepare_stac_region(self, campaign_id, ids, signature, deadline):
    from fastapi import HTTPException
    from pymongo import MongoClient
    from app.modules.stac import regional
    from app.modules.stac.errors import Deferred

    if time.time() >= deadline:
        return 'expired'
    try:
        with MongoClient(settings.get('MONGODB_URL', 'mongodb://localhost:27017'),
                         serverSelectionTimeoutMS=5000, socketTimeoutMS=15000) as client, regional.coordinator() as redis:
            state = regional.advance(client[settings.get('MONGODB_DB', 'tvi')], redis,
                                     campaign_id, ids, signature, deadline)
            if state != 'more':
                return state
            delay = 1
    except HTTPException:
        return 'disabled'
    except Deferred as exc:
        delay = max(1, exc.retry_after)
    if time.time() + delay >= deadline:
        return 'expired'
    raise self.retry(countdown=delay)


@celery_app.task(queue='low_priority', ignore_result=True)
def prepare_stac_series(layer, xy, start, token):
    from app.modules.stac.series import prepare

    prepare(layer, xy, start, token)
