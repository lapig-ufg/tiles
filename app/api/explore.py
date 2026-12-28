"""Mapas, cenas e séries calculados na conta do Earth Engine de quem está explorando.

Rotas reservadas à conta de serviço: a tvi-api resolve a pessoa e envia a credencial dela em cada
pedido. Nada é guardado aqui.
"""
from __future__ import annotations

import asyncio
import datetime
import math
import traceback
from functools import partial
from typing import Literal

import ee
from fastapi import APIRouter, Depends, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.api import imagery, layers
from app.core.config import logger
from app.core.gee_admission import GoogleAdmissionError
from app.core.gee_auth import ensure_gee_initialized
from app.explore import images, owner, runner
from app.modules import timeseries_expressions
from app.modules.timeseries_data import parse_smoothing_method, series_response
from app.v2.gateway import require_service

_NO_STORE = {"Cache-Control": "no-store"}


class ExploreRoute(APIRoute):
    """Traduz as falhas sem devolver nem registrar o corpo, que carrega o token de quem pede."""

    area = "exploração"

    def refusal(self, exc: Exception) -> owner.OwnerFailure | None:
        """Recusa conhecida que a exceção representa, para as rotas que levantam outras além das daqui."""
        return None

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def guarded(request):
            try:
                return await handler(request)
            except RequestValidationError as exc:
                # A resposta padrão repete em "input" o que foi recebido.
                # O nome de um campo desconhecido também é escolhido por quem envia.
                detail = [{"loc": error["loc"][:-1] if error["type"] == "extra_forbidden" else error["loc"],
                           "type": error["type"]} for error in exc.errors()]
                return JSONResponse({"detail": detail}, 400, headers=_NO_STORE)
            except owner.OwnerFailure as exc:
                return _refused(exc)
            except HTTPException:
                raise
            except Exception as exc:
                known = self.refusal(exc)
                if known is not None:
                    return _refused(known)
                # Sem a mensagem nem o rastro com variáveis locais, que podem conter a credencial.
                origin = traceback.extract_tb(exc.__traceback__)[-1]
                logger.error("Falha inesperada na {}: {} em {}:{}",
                             self.area, type(exc).__name__, origin.filename, origin.lineno)
                return JSONResponse({"detail": "internal_error"}, 500, headers=_NO_STORE)

        return guarded


def _refused(failure: owner.OwnerFailure) -> JSONResponse:
    headers = {**_NO_STORE, "X-Error-Reason": failure.reason}
    if failure.retry_after:
        headers["Retry-After"] = str(math.ceil(failure.retry_after))
    return JSONResponse({"detail": failure.reason}, failure.status, headers=headers)


async def _connected() -> None:
    # As expressões só são montadas com o SDK iniciado, mesmo quando o cálculo usa a conta de quem pede.
    try:
        await ensure_gee_initialized()
    except GoogleAdmissionError as exc:
        raise owner.OwnerFailure(503, "service_busy", exc.retry_after) from None


router = APIRouter(route_class=ExploreRoute, dependencies=[Depends(require_service), Depends(_connected)])

Collection = Literal["s2_harmonized", "landsat"]


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True, allow_inf_nan=False)

    credential: owner.Credential


class Cell(BaseModel):
    model_config = ConfigDict(extra="forbid")

    x: int = Field(ge=0, lt=2 ** images.CELL_ZOOM)
    y: int = Field(ge=0, lt=2 ** images.CELL_ZOOM)


class MapRequest(_Request):
    collection: Collection
    visParam: str = Field(min_length=1, max_length=100)
    imageId: str | None = Field(None, max_length=200)
    period: Literal["WET", "DRY", "MONTH"] | None = None
    year: int | None = None
    month: int | None = Field(None, ge=1, le=12)
    cell: Cell | None = None

    @model_validator(mode="after")
    def one_form(self):
        if self.imageId is not None:
            if any(value is not None for value in (self.period, self.year, self.month, self.cell)):
                raise ValueError("A cena não tem período nem célula")
        elif self.period is None or self.year is None or self.cell is None:
            raise ValueError("O mosaico exige período, ano e célula")
        elif (self.month is not None) != (self.period == "MONTH"):
            raise ValueError("O mês acompanha somente o período mensal")
        return self


class ScenesRequest(_Request):
    collection: Collection
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    start: str = Field(max_length=10)
    end: str = Field(max_length=10)
    maxCloud: int = Field(100, ge=0, le=100)
    sort: Literal["date_asc", "cloud_asc"] = "date_asc"
    limit: int = Field(50, ge=1, le=200)
    offset: int = Field(0, ge=0)


class SeriesRequest(_Request):
    sensor: Literal["landsat", "modis", "sentinel2"]
    index: Literal["ndvi", "ndwi"]
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    start: datetime.date | None = None
    end: datetime.date | None = None
    method: str | None = Field(None, max_length=20)


def _exclusive_end(start: str, end: str) -> str:
    """Fim a passar ao filtro de datas, que o exclui: quem explora conta o último dia no intervalo."""
    try:
        first, last = (datetime.datetime.strptime(day, "%Y-%m-%d").date() for day in (start, end))
        following = (last + datetime.timedelta(days=1)).isoformat()
    except (ValueError, OverflowError):
        raise HTTPException(400, "Formato de data inválido. Use YYYY-MM-DD") from None
    if not 0 <= (last - first).days <= imagery.MAX_DATE_RANGE_DAYS:
        raise HTTPException(400, f"O intervalo vai de start a end, com até {imagery.MAX_DATE_RANGE_DAYS} dias")
    return following


def series_expressions(sensor: str, index: str, lon: float, lat: float, start: str, end: str):
    """Expressões do índice e da precipitação, as mesmas das rotas de séries."""
    return getattr(timeseries_expressions, f"{sensor}_{index}")(lon, lat, start, end)


@router.post("/map")
async def create_map(body: MapRequest) -> dict:
    meta = await layers._collection_capability(body.collection)
    try:
        if body.imageId is not None:
            layers._check_visparam(meta, body.visParam)
            imagery._validate_image_id(body.collection, body.imageId)
            image, vis = await images.scene(body.collection, body.visParam, body.imageId)
        else:
            await layers._check_capability(body.collection, body.year, body.period, body.visParam)
            dates = layers._build_periods(body.period, body.year, body.month)
            image, vis = await images.mosaic(body.collection, body.visParam, dates, (body.cell.x, body.cell.y))
    except ValueError:
        # Catálogo sem a visualização desta coleção, ou ano sem coleção Landsat.
        raise HTTPException(404, "Visualização indisponível para o pedido") from None
    return {"url": await runner.run(owner.register_map, image, vis, body.credential)}


@router.post("/scenes")
async def scenes(body: ScenesRequest) -> dict:
    end = _exclusive_end(body.start, body.end)
    lat, lon = imagery._normalize_coord(body.lat), imagery._normalize_coord(body.lon)
    # O ponto, sem a folga da rota da inspeção: junto à borda de uma faixa, ela traz cenas que não o contêm.
    region = ee.Geometry.Point([lon, lat])
    build = imagery.s2_catalog_expression
    if body.collection == "landsat":
        await images.load_catalog()
        build = partial(imagery.landsat_catalog_expression, concurrent=True)
    try:
        expression = build(region, body.start, end, body.sort, body.maxCloud, body.limit, body.offset)
    except ValueError:
        raise HTTPException(400, "Intervalo sem coleção disponível") from None
    raw = (await runner.run(owner.compute, expression, body.credential)
           if expression is not None else {"total": 0, "items": []})
    query = {"lat": lat, "lon": lon, "start": body.start, "end": body.end,
             "sort": body.sort, "maxCloud": body.maxCloud}
    return imagery._format_catalog_response(body.collection, raw, query, body.limit, body.offset)


@router.post("/series")
async def series(body: SeriesRequest):
    start, end = timeseries_expressions.series_period(
        body.sensor, body.start and body.start.isoformat(), body.end and body.end.isoformat())
    if start >= end:
        raise HTTPException(400, "start deve ser anterior a end")
    end = (datetime.date.fromisoformat(end) + datetime.timedelta(days=1)).isoformat()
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
