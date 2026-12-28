"""Imagem do TVI servida a partir de uma única miniatura do Earth Engine em torno do ponto."""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache

import ee
import numpy as np
from fastapi import HTTPException
from fastapi.responses import Response
from PIL import Image
from starlette.concurrency import run_in_threadpool

from app.cache.cache import (
    PNG_TTL, PNG_TTL_HISTORICAL,
    adelete_meta as delete_meta, aexpires_at as expires_at,
    aget_meta as get_meta, aget_png as get_png, aset_meta as set_meta, aset_png as set_png,
    atile_lock as tile_lock,
)
from app.cache.errors import TileLockUnavailable
from app.campaign import maps as campaign_maps
from app.core.circuit_breaker import get_ee_circuit_breaker
from app.core.config import logger
from app.core.errors import REASON_UNAVAILABLE, tile_error_response
from app.core.gee_admission import GoogleAdmissionError, call_gee
from app.core.gee_auth import ensure_gee_initialized
from app.core.gee_pool import gee_retry
from app.modules.bdc.encoding import Encoding, content_type, encode_tile
from app.utils.http import EarthEngineRateLimitedError, http_get_bytes
from app.v2.gateway import REFRESHED_HEADERS, principal, refresh_requested
from app.visualization.validation import validate_landsat_request
from app.visualization.vis_params_db import get_landsat_vis_params_async
from app.visualization.vis_params_loader import get_landsat_collection

from . import render
from .window import TILE, Window

# Compõe a chave do cache: muda quando a forma de gerar a miniatura muda.
VERSION = 1
MIN_HALF_WINDOW, MAX_HALF_WINDOW = 250, 40_000
# Abaixo dos 60 s que a tvi-api espera pela imagem.
DEADLINE_SECONDS = 50
DOWNLOAD_TIMEOUT_SECONDS = 45
ABSENCE_TTL = 24 * 3600
# As peças de uma célula pedem a mesma miniatura: depois de uma falha, as que esperavam a vez
# recebem a mesma recusa em vez de repetir a geração, cada uma por até DEADLINE_SECONDS.
FAILURE_TTL = 15

# Gerações que passaram do prazo e ainda ocupam uma thread do Earth Engine.
_overdue: set[asyncio.Task] = set()


class _Refused(Exception):
    def __init__(self, response: Response):
        self.response = response


def _encode(image: Image.Image) -> bytes:
    output = io.BytesIO()
    image.save(output, format='PNG')
    return output.getvalue()


@lru_cache(maxsize=1)
def _transparent() -> bytes:
    return _encode(Image.new('RGBA', (TILE, TILE), (0, 0, 0, 0)))


def _response(data: bytes, status: str | None = None) -> Response:
    headers = {'X-Tile-Provider': 'inspace'}
    if status:
        headers.update({'X-Tile-Status': status, 'Cache-Control': 'no-store'})
    return Response(data, media_type=content_type(data), headers=headers)


def _cache_key(layer, window, lon, lat, half_window, subject, vis) -> str:
    # O conteúdo da visualização entra na chave: editá-la muda a imagem sem limpar o cache.
    content = json.dumps({
        'version': VERSION, 'layer': layer, 'subject': subject, 'vis': vis,
        'lon': round(lon, 6), 'lat': round(lat, 6), 'half_window': half_window, 'size': window.size,
    }, sort_keys=True, default=list)
    return f'inspace/v{VERSION}/{layer}/{hashlib.sha256(content.encode()).hexdigest()}.png'


def _thumbnail_image(layer, window, lon, lat, half_window, vis, dates, composite, image_id):
    region = ee.Geometry.Rectangle(window.bounds, 'EPSG:3857', False)
    return render.render(layer, region, ee.Geometry.Point([lon, lat]), half_window, vis,
                         dates=dates, composite=composite, image_id=image_id)


@gee_retry()
def _thumbnail_url(layer, window, lon, lat, half_window, vis, dates, composite, image_id) -> str:
    image = _thumbnail_image(layer, window, lon, lat, half_window, vis, dates, composite, image_id)
    return call_gee(render.thumbnail_url, image, window)


def _thumbnail_expression(layer, window, lon, lat, half_window, vis, dates, composite, image_id):
    image = _thumbnail_image(layer, window, lon, lat, half_window, vis, dates, composite, image_id)
    return render.thumbnail_expression(image, window)


def _piece(data: bytes, window: Window, x: int, y: int, z: int, encoding: Encoding, index: bool) -> bytes:
    with Image.open(io.BytesIO(data)) as thumbnail:
        return encode_tile(np.asarray(window.crop(thumbnail.convert('RGBA'), x, y, z)), encoding, index)


def _is_empty(data: bytes, window: Window) -> bool:
    with Image.open(io.BytesIO(data)) as thumbnail:
        if thumbnail.size != (window.size, window.size):
            raise HTTPException(502, 'Miniatura do Earth Engine com tamanho inesperado')
        return thumbnail.convert('RGBA').getchannel('A').getextrema()[1] == 0


async def _period(layer, period, year, month, visparam, composite):
    from app.api import layers
    composite = composite if layer == 'landsat' and composite else 'MEDIAN'
    if layer == 'landsat':
        refusal = validate_landsat_request(year, visparam, 'BEST_IMAGE' if composite == 'MEDIAN' else composite)
        if refusal is not None:
            raise _Refused(tile_error_response(status_code=refusal.status_code, reason=refusal.reason))
    await layers._check_capability(layer, year, period, visparam)
    dates = layers._build_periods(period, year, month)
    if layer == 'landsat':
        # As faixas de ano gravadas pela administração chegam com o catálogo; até lá vale a tabela fixa.
        await layers.get_visparams()
        vis = await get_landsat_vis_params_async(visparam, get_landsat_collection(year))
    else:
        vis = await layers._vis_param(visparam)
    ttl = PNG_TTL_HISTORICAL if year < datetime.now(timezone.utc).year else PNG_TTL
    return {'dates': dates, 'composite': composite}, vis, ttl


async def _scene(layer, image_id, visparam):
    from app.api import imagery
    imagery._validate_image_id(layer, image_id)
    if layer == 'landsat':
        vis = await imagery._vis_param_for_landsat(visparam or 'landsat-tvi-false', image_id)
    else:
        vis = await imagery._vis_param_for_s2(visparam or 'tvi-red')
    return {'image_id': image_id}, vis, PNG_TTL


def _discard_overdue(task: asyncio.Task) -> None:
    _overdue.discard(task)
    if not task.cancelled():
        task.exception()


async def _within_deadline(work):
    """Resultado de ``work`` dentro do prazo, sem esperar que ela termine quando ele vence.

    O construtor roda em uma thread que não se interrompe e, ao ser cancelado, só retorna quando ela
    acaba: ``asyncio.timeout`` deixaria a resposta passar do tempo que a tvi-api espera.
    """
    task = asyncio.ensure_future(work)
    try:
        done, _ = await asyncio.wait({task}, timeout=DEADLINE_SECONDS)
    except asyncio.CancelledError:
        task.cancel()
        await asyncio.wait({task})
        _discard_overdue(task)
        raise
    if done:
        return task.result()
    task.cancel()
    _overdue.add(task)
    task.add_done_callback(_discard_overdue)
    raise TimeoutError


async def _thumbnail(key, ttl, window, build, *, refresh=False, own_quota=False) -> tuple[bytes | None, bool]:
    """Miniatura do cache ou recém-gerada, e se o refazer pedido foi cumprido.

    A miniatura é ``None`` quando o período não tem imagem. No refazer, a guardada e os marcadores
    não são lidos, e nada dela é apagado antes de haver o que ponha no lugar.

    Com ``own_quota``, a geração é cobrada do projeto de quem responde pela campanha: o disjuntor da
    conta de serviço não participa e a recusa do Google sobe como exceção.
    """
    absence, failure = f'{key}:absent', f'{key}:failed'

    async def cached():
        if refresh:
            return None, False
        data = await get_png(key)
        if data:
            return data, False
        failed = await get_meta(failure)
        if failed:
            raise _Refused(tile_error_response(status_code=failed['status'], reason=failed['reason']))
        return None, bool(await get_meta(absence))

    async def refuse(status, reason):
        if breaker:
            await _record_failure(breaker)
        await set_meta(failure, {'status': status, 'reason': reason}, ttl=FAILURE_TTL)
        return _Refused(tile_error_response(status_code=status, reason=reason))

    data, absent = await cached()
    if data or absent:
        return data, False
    async with tile_lock(key) as should_generate:
        data, absent = await cached()
        if data or absent:
            return data, False
        if not should_generate:
            raise _Refused(tile_error_response(status_code=503, reason='cache_busy', retry_after=1))
        breaker = None if own_quota else get_ee_circuit_breaker()
        if breaker and await breaker.is_open():
            raise _Refused(tile_error_response(
                status_code=503, reason='ee_unavailable', retry_after=await breaker.seconds_until_retry()))
        if own_quota:
            campaign_maps.generated.set(True)

        async def generate():
            return await http_get_bytes(await build(), max_retries=1, timeout=DOWNLOAD_TIMEOUT_SECONDS,
                                        **({'own_quota': True} if own_quota else {}))

        try:
            data = await _within_deadline(generate())
        except (GoogleAdmissionError, TileLockUnavailable):
            raise
        except EarthEngineRateLimitedError as exc:
            if own_quota:
                raise
            await _record_failure(breaker)
            raise _Refused(tile_error_response(
                status_code=503, reason='ee_unavailable', retry_after=max(1, round(getattr(exc, 'retry_after', 5)))))
        except TimeoutError:
            raise await refuse(504, 'ee_timeout')
        except HTTPException as exc:
            if isinstance(exc.__cause__, TimeoutError):
                raise await refuse(504, 'ee_timeout') from exc
            logger.error('Miniatura não baixada do Earth Engine: {}', exc.detail)
            raise await refuse(502, REASON_UNAVAILABLE) from exc
        except ee.EEException as exc:
            logger.error('Miniatura recusada pelo Earth Engine: {}', exc)
            raise await refuse(502, REASON_UNAVAILABLE) from exc
        if breaker:
            await breaker.record_success()
        if await run_in_threadpool(_is_empty, data, window):
            if refresh:
                # A imagem guardada tem precedência sobre o marcador: registrar a ausência ao lado
                # dela não teria efeito, e apagá-la deixaria a entrada sem imagem.
                if await expires_at(key) is not None:
                    logger.warning('Refazer sem imagem no período; a miniatura anterior foi mantida: {}', key)
                    return None, False
                await delete_meta(failure)
            await set_meta(absence, {'date': datetime.now(timezone.utc).isoformat()}, ttl=ABSENCE_TTL)
            return None, refresh
        outcome = await set_png(key, data, ttl=ttl, background=False)
        refreshed = refresh and outcome == 'persisted'
        if refreshed:
            await delete_meta(absence)
            await delete_meta(failure)
        if refresh:
            logger.info('Miniatura refeita: {} outcome={}', key, outcome)
        return data, refreshed


async def _record_failure(breaker):
    try:
        await breaker.record_failure()
    except Exception:
        logger.exception('Falha ao registrar evento no CB')


@dataclass(frozen=True)
class PointRequest:
    key: str | None  # ``None``: a peça fica fora da janela e nada é guardado.
    ttl: int
    window: Window
    subject: dict
    vis: object


async def point_request(*, layer, x, y, z, lon, lat, half_window, visparam,
                        composite=None, period=None, year=None, month=None, image_id=None) -> PointRequest:
    """Valida o pedido por ponto e resolve a chave da miniatura que o atende."""
    from app.api import imagery, layers
    if lon is None or lat is None or half_window is None:
        raise HTTPException(400, 'lon, lat e half_window são obrigatórios')
    if image_id is None:
        layers._check_zoom(z)
        subject, vis, ttl = await _period(layer, period, year, month, visparam, composite)
    else:
        imagery._validate_layer(layer)
        imagery._check_zoom(z)
        subject, vis, ttl = await _scene(layer, image_id, visparam)
    window = Window.around(lon, lat, half_window, render.NATIVE_SCALE[layer])
    key = (_cache_key(layer, window, lon, lat, half_window, subject, vis)
           if window.intersects(x, y, z) else None)
    return PointRequest(key, ttl, window, subject, vis)


async def tile_response(request, *, layer, x, y, z, lon, lat, half_window, visparam,
                        composite=None, period=None, year=None, month=None, image_id=None,
                        encoding: Encoding = 'png',
                        owner: campaign_maps.OwnerContext | None = None) -> Response:
    """Peça recortada da miniatura em torno do ponto.

    Com ``owner``, a miniatura é registrada e baixada na conta do responsável pela campanha; a
    guardada é a mesma nos dois casos.
    """
    from app.api import layers
    identity = principal(request)
    if identity is None:
        raise HTTPException(404)
    refresh = getattr(identity, 'service', False) and refresh_requested(request)
    try:
        point = await point_request(
            layer=layer, x=x, y=y, z=z, lon=lon, lat=lat, half_window=half_window, visparam=visparam,
            composite=composite, period=period, year=year, month=month, image_id=image_id)
        if point.key is None:
            return _response(_transparent(), 'outside_window')

        recipe = (layer, point.window, lon, lat, half_window, point.vis,
                  point.subject.get('dates'), point.subject.get('composite'), image_id)

        async def build():
            if owner:
                return await campaign_maps.thumbnail_url(owner, _thumbnail_expression, *recipe)
            await ensure_gee_initialized()
            return await layers._run_ee_builder(_thumbnail_url, *recipe)

        data, refreshed = await _thumbnail(point.key, point.ttl, point.window, build, refresh=refresh,
                                           own_quota=owner is not None)
        if data is None:
            response = _response(_transparent(), 'no_data')
        else:
            response = _response(await run_in_threadpool(
                _piece, data, point.window, x, y, z, encoding, render.is_index(layer, point.vis)))
        if refreshed:
            response.headers.update(REFRESHED_HEADERS)
        return response
    except _Refused as refusal:
        return refusal.response
    except (GoogleAdmissionError, TileLockUnavailable, HTTPException) as exc:
        if owner and not isinstance(exc, HTTPException):
            raise
        if image_id is not None and isinstance(exc, HTTPException) and exc.status_code < 500:
            # A rota de cena responde em JSON aos pedidos inválidos, com ou sem ``provider``.
            raise
        if not isinstance(exc, HTTPException) or exc.status_code >= 500:
            logger.warning('Imagem inspace {}/{}/{}/{} indisponível: {}', layer, x, y, z, exc)
        return tile_error_response.from_exception(exc)
