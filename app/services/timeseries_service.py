import ee
from typing import List, Tuple

from app.modules.timeseries_data import (
    apply_smoothing, build_ndwi_plotly_response, build_plotly_response, build_precipitation_expr,
    parse_smoothing_method, process_gee_region_data, process_precipitation_data, series_response,
)


def fetch_precipitation(
    point: ee.Geometry,
    data_inicio: str,
    data_fim: str,
    scale: int = 5000,
) -> Tuple[List[str], List[float]]:
    """Versão síncrona (legada) — usa .getInfo(). Manter para compatibilidade."""
    expr = build_precipitation_expr(point, data_inicio, data_fim, scale)
    precip_data = expr.getInfo()
    return process_precipitation_data(precip_data)
