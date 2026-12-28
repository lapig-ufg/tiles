import ee


def build_s2_image(geom, dates, vis):
    """Mosaico Sentinel-2 do período sobre a área, com a cena menos nublada por cima."""
    return (ee.ImageCollection("COPERNICUS/S2_HARMONIZED")
            .filterDate(dates["dtStart"], dates["dtEnd"])
            .filterBounds(geom)
            .sort("CLOUDY_PIXEL_PERCENTAGE", False)
            .select(*vis["select"])
            .mosaic())
