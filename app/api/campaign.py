"""Imagens, cenas e séries de uma campanha geradas na conta do Earth Engine do responsável por ela.

Rotas reservadas à conta de serviço: a tvi-api decide qual conta responde pela campanha e envia a
credencial em cada pedido. A imagem gerada vai para o cache comum; a credencial não é guardada.
"""
from __future__ import annotations

import asyncio
import math
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator
from typing import Literal

from app.api import imagery, layers
from app.api.explore import ExploreRoute, _connected, series_expressions
from app.cache.errors import TileLockUnavailable
from app.campaign import maps, runner
from app.core.errors import tile_error_response
from app.core.gee_admission import GoogleAdmissionError
from app.core.metrics import campaign_requests_total
from app.explore import owner
from app.modules import timeseries_expressions
from app.modules.bdc.encoding import Encoding
from app.modules.inspace import service as inspace
from app.utils.http import EarthEngineRateLimitedError
from app.modules.timeseries_data import parse_smoothing_method, series_response
from app.v2.gateway import refresh_requested, require_service

_S2_PERIODS = ("WET", "DRY", "MONTH")


class CampaignRoute(ExploreRoute):
    area = "campanha"

    def refusal(self, exc: Exception) -> owner.OwnerFailure | None:
        if isinstance(exc, GoogleAdmissionError):
            return owner.admission_failure(exc)
        if isinstance(exc, EarthEngineRateLimitedError):
            return owner.OwnerFailure(429, "quota_exceeded", math.ceil(exc.retry_after))
        if isinstance(exc, TileLockUnavailable):
            return owner.OwnerFailure(503, "cache_busy", 1)
        return None

    def get_route_handler(self):
        handler = super().get_route_handler()
        route = self.path.strip("/")

        async def counted(request):
            try:
                response = await handler(request)
            except HTTPException as exc:
                campaign_requests_total.labels(route, "failed", str(exc.status_code)).inc()
                raise
            reason = response.headers.get("x-error-reason", "")
            if response.status_code < 400:
                result = request.scope.get("state", {}).get("campaign_result", "generated")
            elif reason:
                result = "refused"
            else:
                result, reason = "failed", str(response.status_code)
            campaign_requests_total.labels(route, result, reason).inc()
            return response

        return counted


router = APIRouter(route_class=CampaignRoute, dependencies=[Depends(require_service), Depends(_connected)])


def _counted(request: Request, response):
    """Anota, para a contagem, se a resposta veio do que estava guardado ou foi gerada agora."""
    request.state.campaign_result = "generated" if maps.generated.get() else "cached"
    return response


class Owned(BaseModel):
    """Pedido que diz por qual campanha e com a credencial de quem o Earth Engine é chamado."""
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True, allow_inf_nan=False)

    credential: owner.Credential
    campaign: UUID


class ByPoint(Owned):
    """Pedido que pode ser atendido pela miniatura em torno do ponto, com os nomes da consulta atual."""
    # A API omite a credencial quando a campanha está sem responsável válido.
    credential: owner.Credential | None = None
    provider: Literal["inspace"] | None = None
    lon: float | None = Field(None, ge=-180, le=180)
    lat: float | None = Field(None, gt=-90, lt=90)
    half_window: int | None = Field(None, ge=250, le=40_000)
    encoding: Encoding = "png"


class SeriesRequest(Owned):
    sensor: Literal["landsat", "modis", "sentinel2"]
    index: Literal["ndvi", "ndwi"]
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    data_inicio: str | None = Field(None, max_length=10)
    data_fim: str | None = Field(None, max_length=10)
    method: str | None = Field(None, max_length=20)


@router.post("/series")
async def series(body: SeriesRequest):
    # O fim chega ao filtro como veio, igual à rota de séries da conta de serviço.
    start, end = timeseries_expressions.series_period(body.sensor, body.data_inicio, body.data_fim)
    expressions = series_expressions(body.sensor, body.index, body.lon, body.lat, start, end)
    results = await asyncio.gather(
        *[runner.run(owner.compute, expression, body.credential) for expression in expressions],
        return_exceptions=True,
    )
    for result in results:
        if isinstance(result, BaseException):
            raise result
    return JSONResponse(series_response(body.sensor, body.index, *results,
                                        parse_smoothing_method(body.method)))


class MosaicRequest(ByPoint):
    """Peça do mosaico, com os nomes e os padrões da consulta das rotas de mosaico."""
    layer: Literal["landsat", "s2_harmonized"]
    x: int
    y: int
    z: int
    period: str | None = Field(None, max_length=10)
    year: int = layers.DEFAULT_YEAR
    month: int = layers.DEFAULT_MONTH
    visparam: str | None = Field(None, max_length=100)
    compositeMode: Literal["MOSAIC", "BEST_IMAGE", "MEDIAN"] | None = None

    @model_validator(mode="after")
    def defaults(self):
        landsat = self.layer == "landsat"
        self.period = self.period or ("MONTH" if landsat else "WET")
        self.visparam = self.visparam or ("landsat-tvi-false" if landsat else "tvi-red")
        if not landsat and self.period not in _S2_PERIODS:
            raise ValueError("period")
        return self


@router.post("/mosaic")
async def mosaic(body: MosaicRequest, request: Request):
    context = maps.OwnerContext(body.credential, body.campaign)
    maps.generated.set(False)
    if body.provider == "inspace":
        return _counted(request, await inspace.tile_response(
            request, layer=body.layer, x=body.x, y=body.y, z=body.z, lon=body.lon, lat=body.lat,
            half_window=body.half_window, period=body.period, year=body.year, month=body.month,
            visparam=body.visparam, composite=body.compositeMode if body.layer == "landsat" else None,
            encoding=body.encoding, owner=context))
    composite = None
    if body.layer == "landsat":
        composite, refusal = layers.landsat_composite(body.year, body.visparam, body.compositeMode)
        if refusal is not None:
            return tile_error_response(status_code=refusal.status_code, reason=refusal.reason)
    try:
        # Com responsável, o mapa não sai pelo construtor da conta de serviço.
        response = await layers._serve_tile(
            body.layer, body.x, body.y, body.z, body.period, body.year, body.month, body.visparam,
            None, composite, refresh=refresh_requested(request), owner=context)
    except HTTPException as exc:
        return tile_error_response.from_exception(exc)
    return _counted(request, response)


class SceneRequest(ByPoint):
    """Peça de uma cena, com os nomes da consulta da rota de cenas."""
    layer: Literal["landsat", "s2_harmonized"]
    x: int
    y: int
    z: int
    imageId: str = Field(max_length=200)
    visparam: str | None = Field(None, max_length=100)


@router.post("/scene")
async def scene(body: SceneRequest, request: Request):
    context = maps.OwnerContext(body.credential, body.campaign)
    maps.generated.set(False)
    try:
        if body.provider == "inspace":
            response = await inspace.tile_response(
                request, layer=body.layer, x=body.x, y=body.y, z=body.z, lon=body.lon, lat=body.lat,
                half_window=body.half_window, visparam=body.visparam, image_id=body.imageId,
                encoding=body.encoding, owner=context)
        else:
            response = await imagery.scene_tile_response(
                body.layer, body.x, body.y, body.z, body.imageId, body.visparam,
                refresh=refresh_requested(request), owner=context)
    except HTTPException as exc:
        return tile_error_response.from_exception(exc)
    return _counted(request, response)


class ScenesRequest(Owned):
    """Lista de cenas de um ponto, com os nomes e os limites da consulta da rota de catálogo."""
    layer: Literal["landsat", "s2_harmonized"]
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    start: str = Field(max_length=10)
    end: str = Field(max_length=10)
    visparam: str | None = Field(None, max_length=100)
    bufferMeters: int = Field(1000, ge=100, le=50000)
    limit: int = Field(50, ge=1, le=200)
    offset: int = Field(0, ge=0)
    sort: Literal["date_asc", "cloud_asc"] = "date_asc"
    maxCloud: int = Field(100, ge=0, le=100)


@router.post("/scenes")
async def scenes(body: ScenesRequest, request: Request):
    maps.generated.set(False)
    response = await imagery.catalog_response(
        body.layer, body.lat, body.lon, body.start, body.end, body.visparam, body.bufferMeters,
        body.limit, body.offset, body.sort, body.maxCloud,
        owner=maps.OwnerContext(body.credential, body.campaign))
    return _counted(request, response)
