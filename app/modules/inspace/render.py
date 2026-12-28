"""Expressão da miniatura: composição, máscara de nuvem e contraste por percentis."""
from __future__ import annotations

from datetime import datetime

import ee

from app.visualization.indices import resolve_visualization
from app.visualization.landsat_image import build_landsat_image, ordered_landsat_images, scale_landsat
from app.visualization.vis_params_loader import get_landsat_collection

NATIVE_SCALE = {'landsat': 30, 's2_harmonized': 10}
COMPOSITES = {'landsat': ('MEDIAN', 'BEST_IMAGE', 'MOSAIC'), 's2_harmonized': ('MEDIAN',)}
SENTINEL = 'COPERNICUS/S2_HARMONIZED'
SENTINEL_CLOUDS = 'COPERNICUS/S2_CLOUD_PROBABILITY'
MAX_CLOUD_PROBABILITY = 30
# A mediana usa as cenas menos nubladas do período: em áreas de sobreposição de órbitas, um
# quadrimestre do Sentinel-2 passa de 100 cenas e a miniatura não fica pronta no prazo.
MAX_SCENES = 30
# Parte de MAX_SCENES reservada às cenas que cobrem o ponto inspecionado: as menos nubladas da
# janela podem ser recortes de borda de órbita que deixariam o ponto sem imagem.
POINT_SCENES = 20
PERCENTILES = (2, 98)
# Lado máximo, em pixels, da amostra usada nos percentis.
STATS_SIDE = 512
# Menor intervalo esticado, como fração do intervalo da visualização: abaixo dele, em janelas
# homogêneas como água ou floresta fechada, o contraste passaria a ampliar ruído.
MIN_SPREAD = 0.25


def numbers(value, count: int) -> list[float] | None:
    """Limites da visualização, gravados como lista, número ou texto separado por vírgulas."""
    if value is None:
        return None
    if isinstance(value, str):
        value = value.split(',')
    elif not isinstance(value, (list, tuple)):
        value = [value]
    result = [float(item) for item in value]
    return result * count if len(result) == 1 else result


def _mask_landsat(image):
    # Nuvem dilatada, nuvem e sombra de nuvem.
    return image.updateMask(image.select('QA_PIXEL').bitwiseAnd(1 << 1 | 1 << 3 | 1 << 4).eq(0))


def _mask_sentinel(image):
    """Mascara pela probabilidade de nuvem ligada à cena; sem ela, a cena segue inteira."""
    return image.updateMask(image.select('probability').unmask(0).lte(MAX_CLOUD_PROBABILITY))


def _with_cloud_probability(images):
    return images.linkCollection(ee.ImageCollection(SENTINEL_CLOUDS), ['probability'])


def _with_bands(images, bands):
    # Cenas reprocessadas às vezes chegam à coleção sem todas as bandas.
    return images.filter(ee.Filter.And(*[ee.Filter.listContains('system:band_names', band) for band in bands]))


def _least_cloudy(scenes, point, cloud, prepare=lambda images: images):
    """Cenas da mediana: primeiro as que cobrem o ponto, depois as demais que tocam a janela."""
    covering = scenes.filterBounds(point).limit(POINT_SCENES, cloud)
    around = scenes.filter(ee.Filter.bounds(point).Not()).limit(MAX_SCENES - POINT_SCENES, cloud)
    # ``merge`` troca o identificador das cenas, que a ligação com a probabilidade de nuvem usa.
    return prepare(covering).merge(prepare(around))


def _blank(bands):
    return ee.Image.constant([0] * len(bands)).rename(list(bands)).toFloat().updateMask(0)


def _median(images, bands):
    # A imagem vazia mantém as bandas quando o período não tem nenhuma cena.
    return images.merge(ee.ImageCollection([_blank(bands)])).median()


def _landsat_period(region, point, dates, vis, composite):
    bands = list(vis['bands'])
    collection = get_landsat_collection(datetime.fromisoformat(dates['dtStart']).year)
    if composite == 'MOSAIC':
        mosaic = ee.Image(build_landsat_image(region, dates, vis, collection, 'MOSAIC'))
        return mosaic, mosaic
    if composite == 'BEST_IMAGE':
        scenes = _with_bands(ordered_landsat_images(region, dates, collection), bands).filterBounds(point).sort(
            'CLOUD_COVER')
        scene = ee.Image(ee.Algorithms.If(scenes.size().gt(0), scenes.first(), _blank([*bands, 'QA_PIXEL'])))
        return _landsat_scene(scene, bands)
    images = (ee.ImageCollection(collection)
              .filterDate(dates['dtStart'], dates['dtEnd'])
              .filterBounds(region))
    clean = _least_cloudy(_with_bands(images, bands), point, 'CLOUD_COVER').map(
        lambda image: scale_landsat(_mask_landsat(image)).select(bands).toFloat())
    median = _median(clean, bands)
    return median, median


def _landsat_scene(scene, bands):
    # O filtro inteiro do QA_PIXEL exige inteiro, e a imagem vazia é de ponto flutuante.
    scene = scene.addBands(scene.select('QA_PIXEL').toInt(), None, True)
    return scale_landsat(scene).select(bands), scale_landsat(_mask_landsat(scene)).select(bands)


def _sentinel_period(region, point, dates, vis):
    bands = list(vis['visparam']['bands'])
    scenes = ee.ImageCollection(SENTINEL).filterDate(dates['dtStart'], dates['dtEnd']).filterBounds(region)
    clean = _least_cloudy(scenes, point, 'CLOUDY_PIXEL_PERCENTAGE', _with_cloud_probability).map(
        lambda image: _mask_sentinel(image).select(*vis['select']).select(bands).toFloat())
    median = _median(clean, bands)
    return median, median


def _sentinel_scene(image_id, vis):
    scene = ee.Image(image_id)
    linked = ee.Image(_with_cloud_probability(ee.ImageCollection([scene])).first())
    return scene.select(*vis['select']), _mask_sentinel(linked).select(*vis['select'])


def _contrast(shown, clean, vis, region, half_window, native_scale):
    """Realça o contraste sem trocar a chave de cores do TVI.

    As bandas vão para a escala da visualização e são esticadas juntas, do menor percentil 2 ao
    maior percentil 98 dos pixels sem nuvem. Esticar cada banda por conta própria mudaria a cor de
    cada classe de uma janela para outra. Sem nenhum pixel limpo, vale a própria visualização.
    """
    bands = list(vis['bands'])
    low, high = numbers(vis['min'], len(bands)), numbers(vis['max'], len(bands))
    spans = [maximum - minimum for minimum, maximum in zip(low, high)]

    def in_view_scale(image):
        return image.select(bands).subtract(ee.Image.constant(low)).divide(ee.Image.constant(spans))

    stats = in_view_scale(clean).reduceRegion(
        reducer=ee.Reducer.percentile(list(PERCENTILES)), geometry=region,
        scale=max(native_scale, 2 * half_window / STATS_SIDE),
        maxPixels=1e7, bestEffort=True, tileScale=4)

    def limit(percentile, default, reducer):
        values = [ee.List([stats.get(f'{band}_p{percentile}'), default]).reduce(ee.Reducer.firstNonNull())
                  for band in bands]
        return ee.Number(ee.List(values).reduce(reducer))

    start = limit(PERCENTILES[0], 0, ee.Reducer.min())
    spread = limit(PERCENTILES[1], 1, ee.Reducer.max()).subtract(start).max(MIN_SPREAD)
    stretched = in_view_scale(shown).subtract(ee.Image.constant(start)).divide(ee.Image.constant(spread))
    gamma = numbers(vis.get('gamma'), len(bands))
    return stretched.visualize(bands=bands, min=0, max=1, **({'gamma': gamma} if gamma else {}))


def is_index(layer, vis) -> bool:
    colors = vis if layer == 'landsat' else vis['visparam']
    return bool(colors.get('index') or colors.get('palette'))


def render(layer, region, point, half_window, vis, *, dates=None, composite='MEDIAN', image_id=None):
    """Imagem RGB pronta para a miniatura, de um período ou de uma cena, em torno de ``point``."""
    if layer == 'landsat':
        colors = vis
        shown, clean = (_landsat_scene(ee.Image(image_id), list(vis['bands'])) if image_id
                        else _landsat_period(region, point, dates, vis, composite))
    else:
        colors = vis['visparam']
        shown, clean = (_sentinel_scene(image_id, vis) if image_id
                        else _sentinel_period(region, point, dates, vis))
    if is_index(layer, vis):
        # A cor de um índice representa valor: contraste próprio de cada imagem mudaria o significado.
        image, options = resolve_visualization(shown, colors)
        count = 1 if options.get('palette') else len(options['bands'])
        for name in ('min', 'max'):
            options[name] = numbers(options[name], count)
        return ee.Image(image).visualize(**options)
    return _contrast(shown, clean, colors, region, half_window, NATIVE_SCALE[layer])


def _thumbnail_parameters(window) -> dict:
    region = ee.Geometry.Rectangle(window.bounds, 'EPSG:3857', False)
    return {'region': region, 'dimensions': [window.size, window.size], 'crs': 'EPSG:3857', 'format': 'png'}


def thumbnail_url(image, window) -> str:
    return image.getThumbURL(_thumbnail_parameters(window))


def thumbnail_expression(image, window):
    """Imagem que ``getThumbURL`` registraria, para o registro feito com outra credencial.

    ``getThumbURL`` prepara a imagem e registra a miniatura de uma vez, na conta do processo. A
    preparação só existe em duas funções internas do earthengine-api, ``_apply_spatial_transformations``
    e ``_apply_visualization``, conferidas na versão 0.1.406 (``ee/image.py``, ``getThumbId``). Podem
    sair daqui quando o SDK oferecer a preparação separada do registro.
    """
    prepared, parameters = image._apply_spatial_transformations(_thumbnail_parameters(window))
    prepared, _ = prepared._apply_visualization(parameters)
    return prepared
