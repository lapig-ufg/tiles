"""
Endpoints de séries temporais — NDWI (Landsat, Sentinel-2, MODIS) e Precipitação.

Endpoints independentes para o índice NDWI, separados dos endpoints NDVI.
"""
from datetime import datetime, timedelta
from typing import Optional

import ee
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse

from app.modules.timeseries_expressions import landsat_ndwi, modis_ndwi
from app.services.timeseries_service import (
    apply_smoothing,
    build_ndwi_plotly_response,
    build_precipitation_expr,
    parse_smoothing_method,
    process_gee_region_data,
    process_precipitation_data,
)
from app.core.config import logger
from app.utils.ee_compute import compute_parallel
from app.utils.smoothing.config import Satellite

router = APIRouter()

# Data de início da coleção COPERNICUS/S2_SR_HARMONIZED (primeira imagem disponível).
# Usada como default de data_inicio para que a série temporal Sentinel-2 cubra todo o histórico.
S2_SR_HARMONIZED_START = "2017-03-28"


def _handle_ee_quota_error(exc: ee.EEException) -> None:
    """Registra rotação de SA quando o erro é de quota/429."""
    error_msg = str(exc).lower()
    if "429" in error_msg or "quota" in error_msg or "too many requests" in error_msg:
        from app.core.gee_auth import get_gee_manager
        mgr = get_gee_manager()
        if mgr:
            mgr.rotate_on_429()


@router.get("/landsat/{lat}/{lon}")
async def timeseries_ndwi_landsat(
        lat: float,
        lon: float,
        data_inicio: str = Query(None, description="Start date in YYYY-MM-DD format"),
        data_fim: str = Query(None, description="End date in YYYY-MM-DD format"),
        method: Optional[str] = Query(None, description="Smoothing method: raw, savgol, whittaker, spline, loess"),
):
    try:
        if not data_fim:
            data_fim = datetime.now().strftime('%Y-%m-%d')
        if not data_inicio:
            data_inicio = (datetime.now() - timedelta(days=365 * 50)).strftime('%Y-%m-%d')

        smoothing_method = parse_smoothing_method(method)
        ndwi_expr, precip_expr = landsat_ndwi(lon, lat, data_inicio, data_fim)

        ndwi_data, precip_data = await compute_parallel(ndwi_expr, precip_expr)

        ndwi_dates, ndwi_values = process_gee_region_data(ndwi_data, 'NDWI', valid_range=(-1, 1))
        ndwi_smoothed = apply_smoothing(ndwi_dates, ndwi_values, Satellite.LANDSAT, smoothing_method)
        precip_dates, precip_values = process_precipitation_data(precip_data)

        plotly_data = build_ndwi_plotly_response(
            ndwi_dates, ndwi_values, ndwi_smoothed,
            precip_dates, precip_values, smoothing_method,
        )
        return JSONResponse(content=plotly_data)

    except ee.EEException as e:
        _handle_ee_quota_error(e)
        logger.exception("Falha do Earth Engine na série temporal")
        raise HTTPException(status_code=500, detail="Error fetching data from Earth Engine") from e
    except Exception as e:
        logger.exception("Falha na série temporal")
        raise HTTPException(status_code=500, detail="An unexpected error occurred") from e


@router.get("/modis/{lat}/{lon}")
async def timeseries_ndwi_modis(
        lat: float,
        lon: float,
        data_inicio: str = Query(None, description="Start date in YYYY-MM-DD format"),
        data_fim: str = Query(None, description="End date in YYYY-MM-DD format"),
        method: Optional[str] = Query(None, description="Smoothing method: raw, savgol, whittaker, spline, loess"),
):
    try:
        if not data_fim:
            data_fim = datetime.now().strftime('%Y-%m-%d')
        if not data_inicio:
            data_inicio = (datetime.now() - timedelta(days=365 * 20)).strftime('%Y-%m-%d')

        smoothing_method = parse_smoothing_method(method)
        ndwi_expr, precip_expr = modis_ndwi(lon, lat, data_inicio, data_fim)

        ndwi_data, precip_data = await compute_parallel(ndwi_expr, precip_expr)

        ndwi_dates, ndwi_values = process_gee_region_data(ndwi_data, 'NDWI', valid_range=(-1, 1))
        ndwi_smoothed = apply_smoothing(ndwi_dates, ndwi_values, Satellite.MODIS, smoothing_method)
        precip_dates, precip_values = process_precipitation_data(precip_data)

        plotly_data = build_ndwi_plotly_response(
            ndwi_dates, ndwi_values, ndwi_smoothed,
            precip_dates, precip_values, smoothing_method,
        )
        return JSONResponse(content=plotly_data)

    except ee.EEException as e:
        _handle_ee_quota_error(e)
        logger.exception("Falha do Earth Engine na série temporal")
        raise HTTPException(status_code=500, detail="Error fetching data from Earth Engine") from e
    except Exception as e:
        logger.exception("Falha na série temporal")
        raise HTTPException(status_code=500, detail="An unexpected error occurred") from e


@router.get("/sentinel2/{lat}/{lon}")
async def timeseries_ndwi_sentinel2(
    lat: float,
    lon: float,
    data_inicio: str = Query(None, description="Start date in YYYY-MM-DD format"),
    data_fim: str = Query(None, description="End date in YYYY-MM-DD format"),
    method: Optional[str] = Query(None, description="Smoothing method: raw, savgol, whittaker, spline, loess"),
):
    try:
        if not data_fim:
            data_fim = datetime.now().strftime('%Y-%m-%d')
        if not data_inicio:
            # Cobre toda a série do S2_SR_HARMONIZED (início da coleção: 2017-03-28).
            # Antes usava janela deslizante de 4,5 anos, que truncava o início em ~2022.
            data_inicio = S2_SR_HARMONIZED_START

        smoothing_method = parse_smoothing_method(method)
        point = ee.Geometry.Point([lon, lat])

        def maskS2clouds(image):
            qa = image.select('QA60')
            cloudBitMask = 1 << 10
            cirrusBitMask = 1 << 11
            mask = qa.bitwiseAnd(cloudBitMask).eq(0).And(qa.bitwiseAnd(cirrusBitMask).eq(0))
            return image.updateMask(mask).divide(10000).copyProperties(image, ["system:time_start"])

        def addNdwi(image):
            ndwi = image.normalizedDifference(['B3', 'B8']).rename('NDWI')
            return image.addBands(ndwi)

        s2 = (ee.ImageCollection('COPERNICUS/S2_SR_HARMONIZED')
              .filterDate(data_inicio, data_fim)
              .filterBounds(point)
              .filter(ee.Filter.lt('CLOUDY_PIXEL_PERCENTAGE', 20))
              .map(maskS2clouds))

        s2_ndwi = s2.map(addNdwi)

        ndwi_expr = s2_ndwi.select(['NDWI']).getRegion(point, 10)
        precip_expr = build_precipitation_expr(point, data_inicio, data_fim, scale=5000)

        ndwi_data, precip_data = await compute_parallel(ndwi_expr, precip_expr)

        ndwi_dates, ndwi_values = process_gee_region_data(ndwi_data, 'NDWI', valid_range=(-1, 1))
        ndwi_smoothed = apply_smoothing(ndwi_dates, ndwi_values, Satellite.SENTINEL2, smoothing_method)
        precip_dates, precip_values = process_precipitation_data(precip_data)

        plotly_data = build_ndwi_plotly_response(
            ndwi_dates, ndwi_values, ndwi_smoothed,
            precip_dates, precip_values, smoothing_method,
        )
        return JSONResponse(content=plotly_data)

    except ee.EEException as e:
        _handle_ee_quota_error(e)
        logger.exception("Falha do Earth Engine na série temporal")
        raise HTTPException(status_code=500, detail="Error fetching data from Earth Engine") from e
    except Exception as e:
        logger.exception("Falha na série temporal")
        raise HTTPException(status_code=500, detail="An unexpected error occurred") from e
