import math

from app.cache.campaign_manifest import viewport_tiles


def window(point, zoom):
    return viewport_tiles(point["lat"], point["lon"], [zoom], 512, 512, 2)


def center(point, zoom):
    n = 1 << zoom
    latitude = max(-85.0511287798066, min(85.0511287798066, point["lat"]))
    x = math.floor((point["lon"] + 180) / 360 * n) % n
    y = math.floor((1 - math.asinh(math.tan(math.radians(latitude))) / math.pi) / 2 * n)
    return x, max(0, min(n - 1, y))
