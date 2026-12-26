import math

import geohash


def latlon_to_tile(lat, lon, zoom):
    """Converts latitude and longitude to tile coordinates."""
    lat_rad = math.radians(lat)
    n = 2**zoom
    x_tile = int((lon + 180.0) / 360.0 * n)
    y_tile = int((1.0 - math.asinh(math.tan(lat_rad)) / math.pi) / 2.0 * n)
    return x_tile, y_tile


def tile2goehashBBOX(x_tile, y_tile, zoom):
    """Converts tile coordinates to latitude and longitude."""
    n = 2.0**zoom
    # There is no tile outside the grid, and geohash.encode never returns for a huge longitude.
    if not (0 <= x_tile < n and 0 <= y_tile < n):
        raise ValueError("Tile fora dos limites")
    lon = x_tile / n * 360.0 - 180.0
    lat_rad = math.atan(math.sinh(math.pi * (1 - 2 * y_tile / n)))
    lat = math.degrees(lat_rad)
    _hash = geohash.encode(lat, lon, precision=3)
    bbox = geohash.bbox(_hash)

    return _hash, bbox
