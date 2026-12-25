"""Expressões do mosaico e da cena. Nada aqui chama o Earth Engine."""
from __future__ import annotations

import math
from datetime import date, timedelta

import ee

from app.api import imagery, layers
from app.visualization.indices import resolve_visualization
from app.visualization.landsat_image import empty_image_with_bands, scale_landsat, with_band_check
from app.visualization.vis_params_db import get_landsat_vis_params_async

# A célula é o bloco deste zoom que contém a peça: o alinhamento com a pirâmide evita emenda dentro dela.
CELL_ZOOM = 8


def cell_bounds(x: int, y: int) -> tuple[float, float, float, float]:
    """Oeste, sul, leste e norte do bloco na grade Web Mercator."""
    side = 2 ** CELL_ZOOM

    def latitude(row):
        return math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * row / side))))

    return x / side * 360 - 180, latitude(y + 1), (x + 1) / side * 360 - 180, latitude(y)


async def load_catalog() -> None:
    """Carrega o catálogo antes de se escolher a coleção Landsat de um ano.

    As faixas de ano gravadas pela administração chegam com as visualizações; até lá vale a tabela fixa.
    """
    await layers.get_visparams()


async def mosaic(collection: str, vis_name: str, dates: dict, cell: tuple[int, int]) -> tuple[ee.Image, dict]:
    """Cenas do período sobre a célula, com a menos nublada por cima; ``dtEnd`` entra no período."""
    end = (date.fromisoformat(dates["dtEnd"]) + timedelta(days=1)).isoformat()
    geom = ee.Geometry.BBox(*cell_bounds(*cell))
    if collection == "landsat":
        await load_catalog()
        source = layers.get_landsat_collection(date.fromisoformat(dates["dtStart"]).year)
        vis = await get_landsat_vis_params_async(vis_name, source)
        bands = vis["bands"]
        images = (ee.ImageCollection(source)
                  .filterDate(dates["dtStart"], end)
                  .filterBounds(geom)
                  .map(with_band_check(bands))
                  # A conferência devolve um booleano; comparada com 1, nenhuma cena passaria.
                  .filter(ee.Filter.eq("has_required_bands", True))
                  .sort("CLOUD_COVER", False))
        composite = images.map(scale_landsat).select(bands).mosaic()
    else:
        entry = await layers._vis_param(vis_name)
        vis = entry["visparam"]
        bands = vis["bands"]
        images = (ee.ImageCollection("COPERNICUS/S2_HARMONIZED")
                  .filterDate(dates["dtStart"], end)
                  .filterBounds(geom)
                  .sort("CLOUDY_PIXEL_PERCENTAGE", False))
        if "select" in entry:
            images = images.select(*entry["select"])
        composite = images.mosaic()
    # O mosaico de coleção vazia não tem banda, e a visualização recusaria o mapa.
    image = ee.Image(ee.Algorithms.If(images.size().gt(0), composite, empty_image_with_bands(bands)))
    return _visualization(image, vis)


async def scene(collection: str, vis_name: str, image_id: str) -> tuple[ee.Image, dict]:
    if collection == "landsat":
        vis = await imagery._vis_param_for_landsat(vis_name, image_id)
        return _visualization(imagery.landsat_scene_image(image_id, vis), vis)
    entry = await imagery._vis_param_for_s2(vis_name)
    return _visualization(imagery.s2_scene_image(image_id, entry), entry["visparam"])


def _visualization(image, vis: dict) -> tuple[ee.Image, dict]:
    image, vis = resolve_visualization(image, vis)
    # Image.visualize recebe números; o catálogo guarda cada limite como texto separado por vírgula.
    for key in ("min", "max", "gamma"):
        if isinstance(vis.get(key), str):
            vis[key] = [float(part) for part in vis[key].split(",")]
    return image, vis
