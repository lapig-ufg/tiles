"""Imagens, cenas e séries de uma campanha geradas na conta do Earth Engine do responsável por ela.

Rotas reservadas à conta de serviço: a tvi-api decide qual conta responde pela campanha e envia a
credencial em cada pedido. A imagem gerada vai para o cache comum; a credencial não é guardada.
"""
from __future__ import annotations

import asyncio
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from typing import Literal

from app.api.explore import ExploreRoute, _connected, series_expressions
from app.cache.errors import TileLockUnavailable
from app.campaign import runner
from app.core.gee_admission import GoogleAdmissionError
from app.core.metrics import campaign_requests_total
from app.explore import owner
from app.modules import timeseries_expressions
from app.modules.timeseries_data import parse_smoothing_method, series_response
from app.v2.gateway import require_service

_BUSY_SECONDS = 2


class CampaignRoute(ExploreRoute):
    area = "campanha"

    def refusal(self, exc: Exception) -> owner.OwnerFailure | None:
        if isinstance(exc, GoogleAdmissionError):
            return owner.admission_failure(exc)
        if isinstance(exc, TileLockUnavailable):
            return owner.OwnerFailure(503, "service_busy", _BUSY_SECONDS)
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


class Owned(BaseModel):
    """Pedido que diz por qual campanha e com a credencial de quem o Earth Engine é chamado."""
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True, allow_inf_nan=False)

    credential: owner.Credential
    campaign: UUID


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
