import ee

from app.modules.timeseries_data import build_precipitation_expr


def landsat_ndvi(lon, lat, data_inicio, data_fim):
    point = ee.Geometry.Point([lon, lat])

    def mask(image):
        qa = image.select('QA_PIXEL')
        cloud = qa.bitwiseAnd(1 << 3).eq(0)
        cloud_shadow = qa.bitwiseAnd(1 << 4).eq(0)
        return image.updateMask(cloud).updateMask(cloud_shadow)

    def apply_scale(image):
        optical_bands = image.select(['GREEN', 'RED', 'NIR']) \
            .multiply(0.0000275) \
            .add(-0.2)
        return image.addBands(optical_bands, None, True)

    def calculate_ndvi(image):
        ndvi = image.normalizedDifference(['NIR', 'RED']).rename('NDVI')
        return image.addBands(ndvi)

    l4 = ee.ImageCollection('LANDSAT/LT04/C02/T1_L2') \
        .filterBounds(point).filterDate(data_inicio, data_fim) \
        .select(['SR_B2', 'SR_B3', 'SR_B4', 'QA_PIXEL'], ['GREEN', 'RED', 'NIR', 'QA_PIXEL'])
    l5 = ee.ImageCollection('LANDSAT/LT05/C02/T1_L2') \
        .filterBounds(point).filterDate(data_inicio, data_fim) \
        .select(['SR_B2', 'SR_B3', 'SR_B4', 'QA_PIXEL'], ['GREEN', 'RED', 'NIR', 'QA_PIXEL'])
    l7 = ee.ImageCollection('LANDSAT/LE07/C02/T1_L2') \
        .filterBounds(point).filterDate(data_inicio, data_fim) \
        .select(['SR_B2', 'SR_B3', 'SR_B4', 'QA_PIXEL'], ['GREEN', 'RED', 'NIR', 'QA_PIXEL'])
    l8 = ee.ImageCollection('LANDSAT/LC08/C02/T1_L2') \
        .filterBounds(point).filterDate(data_inicio, data_fim) \
        .select(['SR_B3', 'SR_B4', 'SR_B5', 'QA_PIXEL'], ['GREEN', 'RED', 'NIR', 'QA_PIXEL'])
    l9 = ee.ImageCollection('LANDSAT/LC09/C02/T1_L2') \
        .filterBounds(point).filterDate(data_inicio, data_fim) \
        .select(['SR_B3', 'SR_B4', 'SR_B5', 'QA_PIXEL'], ['GREEN', 'RED', 'NIR', 'QA_PIXEL'])

    collections = l4.merge(l5).merge(l7).merge(l8).merge(l9) \
        .map(mask).map(apply_scale).map(calculate_ndvi) \
        .sort('system:time_start')

    ndvi_expr = collections.select(['NDVI']).getRegion(point, 10)
    precip_expr = build_precipitation_expr(point, data_inicio, data_fim, scale=500)
    return ndvi_expr, precip_expr


def modis_ndvi(lon, lat, data_inicio, data_fim):
    point = ee.Geometry.Point([lon, lat])

    modis = ee.ImageCollection('MODIS/061/MOD13Q1').filterBounds(point).filterDate(data_inicio, data_fim)

    def scale_ndvi(image):
        return image.select('NDVI').multiply(0.0001).copyProperties(image, ['system:time_start'])

    modis_scaled = modis.map(scale_ndvi)

    ndvi_expr = modis_scaled.getRegion(point, 250)
    precip_expr = build_precipitation_expr(point, data_inicio, data_fim, scale=5000)
    return ndvi_expr, precip_expr


def landsat_ndwi(lon, lat, data_inicio, data_fim):
    point = ee.Geometry.Point([lon, lat])

    def mask(image):
        qa = image.select('QA_PIXEL')
        cloud = qa.bitwiseAnd(1 << 3).eq(0)
        cloud_shadow = qa.bitwiseAnd(1 << 4).eq(0)
        return image.updateMask(cloud).updateMask(cloud_shadow)

    def apply_scale(image):
        optical_bands = image.select(['GREEN', 'NIR']) \
            .multiply(0.0000275) \
            .add(-0.2)
        return image.addBands(optical_bands, None, True)

    def calculate_ndwi(image):
        ndwi = image.normalizedDifference(['GREEN', 'NIR']).rename('NDWI')
        return image.addBands(ndwi)

    l4 = ee.ImageCollection('LANDSAT/LT04/C02/T1_L2') \
        .filterBounds(point).filterDate(data_inicio, data_fim) \
        .select(['SR_B2', 'SR_B4', 'QA_PIXEL'], ['GREEN', 'NIR', 'QA_PIXEL'])
    l5 = ee.ImageCollection('LANDSAT/LT05/C02/T1_L2') \
        .filterBounds(point).filterDate(data_inicio, data_fim) \
        .select(['SR_B2', 'SR_B4', 'QA_PIXEL'], ['GREEN', 'NIR', 'QA_PIXEL'])
    l7 = ee.ImageCollection('LANDSAT/LE07/C02/T1_L2') \
        .filterBounds(point).filterDate(data_inicio, data_fim) \
        .select(['SR_B2', 'SR_B4', 'QA_PIXEL'], ['GREEN', 'NIR', 'QA_PIXEL'])
    l8 = ee.ImageCollection('LANDSAT/LC08/C02/T1_L2') \
        .filterBounds(point).filterDate(data_inicio, data_fim) \
        .select(['SR_B3', 'SR_B5', 'QA_PIXEL'], ['GREEN', 'NIR', 'QA_PIXEL'])
    l9 = ee.ImageCollection('LANDSAT/LC09/C02/T1_L2') \
        .filterBounds(point).filterDate(data_inicio, data_fim) \
        .select(['SR_B3', 'SR_B5', 'QA_PIXEL'], ['GREEN', 'NIR', 'QA_PIXEL'])

    collections = l4.merge(l5).merge(l7).merge(l8).merge(l9) \
        .map(mask).map(apply_scale).map(calculate_ndwi) \
        .sort('system:time_start')

    ndwi_expr = collections.select(['NDWI']).getRegion(point, 10)
    precip_expr = build_precipitation_expr(point, data_inicio, data_fim, scale=500)
    return ndwi_expr, precip_expr


def modis_ndwi(lon, lat, data_inicio, data_fim):
    point = ee.Geometry.Point([lon, lat])

    mod09 = ee.ImageCollection('MODIS/061/MOD09A1').filterBounds(point).filterDate(data_inicio, data_fim)

    def compute_ndwi_modis(image):
        ndwi = image.normalizedDifference(['sur_refl_b04', 'sur_refl_b02']).rename('NDWI')
        return ndwi.copyProperties(image, ['system:time_start'])

    mod09_ndwi = mod09.map(compute_ndwi_modis)

    ndwi_expr = mod09_ndwi.getRegion(point, 500)
    precip_expr = build_precipitation_expr(point, data_inicio, data_fim, scale=5000)
    return ndwi_expr, precip_expr
