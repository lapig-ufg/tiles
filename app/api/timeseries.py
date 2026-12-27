"""
Endpoints de séries temporais — NDVI (Landsat, Sentinel-2, MODIS) e Precipitação.

Usa REST API v1 do GEE (ee_compute) para computação assíncrona e paralela,
substituindo .getInfo() por chamadas HTTP não-bloqueantes.

Nota: endpoints NDWI foram separados em timeseries_ndwi.py.
"""
from typing import Optional

import ee
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse

from app.modules.timeseries_expressions import (
    landsat_ndvi,
    modis_ndvi,
    sentinel2_ndvi,
    series_period,
)
from app.services.timeseries_service import parse_smoothing_method, series_response
from app.core.config import logger
from app.core.gee_admission import GoogleAdmissionError
from app.core.gee_auth import ensure_gee_initialized
from app.utils.ee_compute import compute_parallel

router = APIRouter(dependencies=[Depends(ensure_gee_initialized)])


def _handle_ee_quota_error(exc: ee.EEException) -> None:
    """Registra rotação de SA quando o erro é de quota/429."""
    error_msg = str(exc).lower()
    if "429" in error_msg or "quota" in error_msg or "too many requests" in error_msg:
        from app.core.gee_auth import get_gee_manager
        mgr = get_gee_manager()
        if mgr:
            mgr.rotate_on_429()


@router.get("/landsat/{lat}/{lon}")
async def timeseries_landsat(
        lat: float,
        lon: float,
        data_inicio: str = Query(None, description="Start date in YYYY-MM-DD format"),
        data_fim: str = Query(None, description="End date in YYYY-MM-DD format"),
        method: Optional[str] = Query(None, description="Smoothing method: raw, savgol, whittaker, spline, loess"),
):
    try:
        data_inicio, data_fim = series_period("landsat", data_inicio, data_fim)
        smoothing_method = parse_smoothing_method(method)
        index_expr, precip_expr = landsat_ndvi(lon, lat, data_inicio, data_fim)

        # Computar índice e precipitação em paralelo via REST API
        index_data, precip_data = await compute_parallel(index_expr, precip_expr)

        return JSONResponse(content=series_response(
            "landsat", "ndvi", index_data, precip_data, smoothing_method,
        ))

    except ee.EEException as e:
        _handle_ee_quota_error(e)
        logger.exception("Falha do Earth Engine na série temporal")
        raise HTTPException(status_code=500, detail="Error fetching data from Earth Engine") from e
    except GoogleAdmissionError:
        raise
    except Exception as e:
        logger.exception("Falha na série temporal")
        raise HTTPException(status_code=500, detail="An unexpected error occurred") from e


@router.get("/modis/{lat}/{lon}")
async def timeseries_modis(
        lat: float,
        lon: float,
        data_inicio: str = Query(None, description="Start date in YYYY-MM-DD format"),
        data_fim: str = Query(None, description="End date in YYYY-MM-DD format"),
        method: Optional[str] = Query(None, description="Smoothing method: raw, savgol, whittaker, spline, loess"),
):
    try:
        data_inicio, data_fim = series_period("modis", data_inicio, data_fim)
        smoothing_method = parse_smoothing_method(method)
        index_expr, precip_expr = modis_ndvi(lon, lat, data_inicio, data_fim)

        # Computar índice e precipitação em paralelo via REST API
        index_data, precip_data = await compute_parallel(index_expr, precip_expr)

        return JSONResponse(content=series_response(
            "modis", "ndvi", index_data, precip_data, smoothing_method,
        ))

    except ee.EEException as e:
        _handle_ee_quota_error(e)
        logger.exception("Falha do Earth Engine na série temporal")
        raise HTTPException(status_code=500, detail="Error fetching data from Earth Engine") from e
    except GoogleAdmissionError:
        raise
    except Exception as e:
        logger.exception("Falha na série temporal")
        raise HTTPException(status_code=500, detail="An unexpected error occurred") from e


@router.get("/sentinel2/{lat}/{lon}")
async def timeseries_sentinel2(
    lat: float,
    lon: float,
    data_inicio: str = Query(None, description="Start date in YYYY-MM-DD format"),
    data_fim: str = Query(None, description="End date in YYYY-MM-DD format"),
    method: Optional[str] = Query(None, description="Smoothing method: raw, savgol, whittaker, spline, loess"),
):
    try:
        data_inicio, data_fim = series_period("sentinel2", data_inicio, data_fim)
        smoothing_method = parse_smoothing_method(method)
        index_expr, precip_expr = sentinel2_ndvi(lon, lat, data_inicio, data_fim)

        # Computar índice e precipitação em paralelo via REST API
        index_data, precip_data = await compute_parallel(index_expr, precip_expr)

        return JSONResponse(content=series_response(
            "sentinel2", "ndvi", index_data, precip_data, smoothing_method,
        ))

    except ee.EEException as e:
        _handle_ee_quota_error(e)
        logger.exception("Falha do Earth Engine na série temporal")
        raise HTTPException(status_code=500, detail="Error fetching data from Earth Engine") from e
    except GoogleAdmissionError:
        raise
    except Exception as e:
        logger.exception("Falha na série temporal")
        raise HTTPException(status_code=500, detail="An unexpected error occurred") from e
