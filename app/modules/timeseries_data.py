from __future__ import annotations

from typing import Dict, List, Optional, Tuple

import ee
import numpy as np
import pandas as pd

from app.utils.smoothing import (
    SmoothingMethod,
    get_method_display_name,
    smooth_timeseries,
)
from app.utils.smoothing.config import DEFAULT_METHOD, Satellite


def process_gee_region_data(
    raw_data: list,
    band_name: str,
    valid_range: Optional[Tuple[float, float]] = None,
) -> Tuple[List[str], List[float]]:
    if not raw_data or len(raw_data) <= 1:
        return [], []

    header = raw_data[0]
    time_index = header.index("time")
    band_index = header.index(band_name)

    processed = [
        (row[time_index], row[band_index])
        for row in raw_data[1:]
        if row[band_index] is not None
    ]

    if not processed:
        return [], []

    df = pd.DataFrame(processed, columns=["time", band_name])
    df["date"] = pd.to_datetime(df["time"], unit="ms").dt.strftime("%Y-%m-%d")
    grouped = df.groupby("date")[band_name].mean().reset_index()

    if valid_range:
        lo, hi = valid_range
        grouped = grouped[(grouped[band_name] >= lo) & (grouped[band_name] <= hi)]

    return grouped["date"].tolist(), grouped[band_name].tolist()


def build_precipitation_expr(
    point: ee.Geometry,
    data_inicio: str,
    data_fim: str,
    scale: int = 5000,
) -> ee.ComputedObject:
    """Constrói a expressão EE para dados de precipitação CHIRPS.

    Retorna um ee.ComputedObject (lazy) que pode ser computado via
    compute_value() ou .getInfo().
    """
    chirps = (
        ee.ImageCollection("UCSB-CHG/CHIRPS/DAILY")
        .filterDate(data_inicio, data_fim)
        .filterBounds(point)
    )
    return chirps.getRegion(point, scale)


def process_precipitation_data(
    precip_data: list,
) -> Tuple[List[str], List[float]]:
    """Processa o resultado bruto de getRegion para precipitação."""
    if not precip_data or len(precip_data) <= 1:
        return [], []

    header = precip_data[0]
    time_index = header.index("time")
    precip_index = header.index("precipitation")

    processed = [
        (row[time_index], row[precip_index])
        for row in precip_data[1:]
        if row[precip_index] is not None
    ]

    if not processed:
        return [], []

    df = pd.DataFrame(processed, columns=["time", "precipitation"])
    df["date"] = pd.to_datetime(df["time"], unit="ms").dt.strftime("%Y-%m-%d")
    grouped = df.groupby("date")["precipitation"].sum().reset_index()

    return grouped["date"].tolist(), grouped["precipitation"].tolist()


def apply_smoothing(
    dates: List[str],
    values: List[float],
    satellite: Satellite,
    method: SmoothingMethod = DEFAULT_METHOD,
) -> List[float]:
    return smooth_timeseries(dates, values, satellite, method)


def build_plotly_response(
    ndvi_dates: List[str],
    ndvi_values: List[float],
    ndvi_smoothed: List[float],
    precip_dates: List[str],
    precip_values: List[float],
    method: SmoothingMethod,
    *,
    ndwi_dates: Optional[List[str]] = None,
    ndwi_values: Optional[List[float]] = None,
    ndwi_smoothed: Optional[List[float]] = None,
) -> List[Dict]:
    display_name = get_method_display_name(method)

    traces = [
        {
            "x": list(ndvi_dates),
            "y": list(ndvi_smoothed),
            "type": "scatter",
            "mode": "lines",
            "name": f"NDVI ({display_name})",
            "line": {"color": "rgb(50, 168, 82)"},
        },
        {
            "x": list(ndvi_dates),
            "y": list(ndvi_values),
            "type": "scatter",
            "mode": "markers",
            "name": "NDVI (Original)",
            "marker": {"color": "rgba(50, 168, 82, 0.3)"},
        },
        {
            "x": list(precip_dates),
            "y": list(precip_values),
            "type": "bar",
            "name": "Precipitation",
            "marker": {"color": "blue"},
            "yaxis": "y2",
        },
    ]

    if ndvi_values:
        mean_val = float(np.mean(ndvi_values))
        traces.append({
            "x": [ndvi_dates[0], ndvi_dates[-1]],
            "y": [mean_val, mean_val],
            "type": "scatter",
            "mode": "lines",
            "name": f"Média NDVI ({mean_val:.3f})",
            "line": {"color": "rgb(255, 127, 14)", "dash": "dash", "width": 2},
        })

    if ndwi_dates and ndwi_values and ndwi_smoothed:
        traces.append({
            "x": list(ndwi_dates),
            "y": list(ndwi_smoothed),
            "type": "scatter",
            "mode": "lines",
            "name": f"NDWI ({display_name})",
            "line": {"color": "rgb(31, 119, 180)"},
        })
        traces.append({
            "x": list(ndwi_dates),
            "y": list(ndwi_values),
            "type": "scatter",
            "mode": "markers",
            "name": "NDWI (Original)",
            "marker": {"color": "rgba(31, 119, 180, 0.3)"},
        })
        if ndwi_values:
            ndwi_mean = float(np.mean(ndwi_values))
            traces.append({
                "x": [ndwi_dates[0], ndwi_dates[-1]],
                "y": [ndwi_mean, ndwi_mean],
                "type": "scatter",
                "mode": "lines",
                "name": f"Média NDWI ({ndwi_mean:.3f})",
                "line": {"color": "rgb(214, 39, 40)", "dash": "dash", "width": 2},
            })

    return traces


def build_ndwi_plotly_response(
    ndwi_dates: List[str],
    ndwi_values: List[float],
    ndwi_smoothed: List[float],
    precip_dates: List[str],
    precip_values: List[float],
    method: SmoothingMethod,
) -> List[Dict]:
    """Constrói resposta Plotly exclusiva para NDWI + precipitação."""
    display_name = get_method_display_name(method)

    traces: List[Dict] = [
        {
            "x": list(ndwi_dates),
            "y": list(ndwi_smoothed),
            "type": "scatter",
            "mode": "lines",
            "name": f"NDWI ({display_name})",
            "line": {"color": "rgb(31, 119, 180)"},
        },
        {
            "x": list(ndwi_dates),
            "y": list(ndwi_values),
            "type": "scatter",
            "mode": "markers",
            "name": "NDWI (Original)",
            "marker": {"color": "rgba(31, 119, 180, 0.3)"},
        },
        {
            "x": list(precip_dates),
            "y": list(precip_values),
            "type": "bar",
            "name": "Precipitation",
            "marker": {"color": "blue"},
            "yaxis": "y2",
        },
    ]

    if ndwi_values:
        ndwi_mean = float(np.mean(ndwi_values))
        traces.append({
            "x": [ndwi_dates[0], ndwi_dates[-1]],
            "y": [ndwi_mean, ndwi_mean],
            "type": "scatter",
            "mode": "lines",
            "name": f"Média NDWI ({ndwi_mean:.3f})",
            "line": {"color": "rgb(214, 39, 40)", "dash": "dash", "width": 2},
        })

    return traces


def parse_smoothing_method(method_str: Optional[str]) -> SmoothingMethod:
    if not method_str:
        return DEFAULT_METHOD
    try:
        return SmoothingMethod(method_str.lower())
    except ValueError:
        return DEFAULT_METHOD


def series_response(
    sensor: str,
    index: str,
    series_data: list,
    precip_data: list,
    method: SmoothingMethod,
) -> List[Dict]:
    """Monta a resposta da série a partir do que o Earth Engine calculou."""
    if index == "ndwi":
        valid_range = (-1, 1)
    else:
        # O Sentinel-2 entrega o NDVI como calculado, sem corte.
        valid_range = {"landsat": (0, 1), "modis": (-1, 1)}.get(sensor)
    dates, values = process_gee_region_data(series_data, index.upper(), valid_range=valid_range)
    smoothed = apply_smoothing(dates, values, Satellite(sensor), method)
    precip_dates, precip_values = process_precipitation_data(precip_data)
    build = build_ndwi_plotly_response if index == "ndwi" else build_plotly_response
    return build(dates, values, smoothed, precip_dates, precip_values, method)
