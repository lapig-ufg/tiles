"""Janela quadrada em torno do ponto e recorte das peças XYZ que ela cobre."""
from __future__ import annotations

import math
from dataclasses import dataclass

from PIL import Image

EARTH_RADIUS = 6378137.0
WORLD = 2 * math.pi * EARTH_RADIUS
SIZES = (256, 512, 1024)
TILE = 256


@dataclass(frozen=True)
class Window:
    """Limites em EPSG:3857 e lado da miniatura em pixels."""
    left: float
    bottom: float
    right: float
    top: float
    size: int

    @classmethod
    def around(cls, lon: float, lat: float, half_window: float, native_scale: float) -> "Window":
        latitude = math.radians(lat)
        # O Mercator estica as distâncias pelo inverso do cosseno da latitude.
        half = half_window / math.cos(latitude)
        x = EARTH_RADIUS * math.radians(lon)
        y = EARTH_RADIUS * math.asinh(math.tan(latitude))
        pixels = 2 * half_window / native_scale
        size = next((side for side in SIZES if side >= pixels), SIZES[-1])
        return cls(x - half, y - half, x + half, y + half, size)

    @property
    def bounds(self) -> list[float]:
        return [self.left, self.bottom, self.right, self.top]

    def _tile(self, x: int, y: int, z: int) -> tuple[float, float, float]:
        span = WORLD / 2 ** z
        left = x * span - WORLD / 2
        # Junto ao antimeridiano a janela continua do outro lado do mapa.
        left += WORLD * round(((self.left + self.right) / 2 - left - span / 2) / WORLD)
        return left, WORLD / 2 - y * span, span

    def intersects(self, x: int, y: int, z: int) -> bool:
        left, top, span = self._tile(x, y, z)
        return left < self.right and left + span > self.left and top > self.bottom and top - span < self.top

    def crop(self, image: Image.Image, x: int, y: int, z: int) -> Image.Image | None:
        """Peça XYZ recortada da miniatura, ou ``None`` quando ela não toca a janela."""
        if not self.intersects(x, y, z):
            return None
        left, top, span = self._tile(x, y, z)
        scale = self.size / (self.right - self.left)
        box = ((left - self.left) * scale, (self.top - top) * scale,
               (left + span - self.left) * scale, (self.top - top + span) * scale)
        return image.transform((TILE, TILE), Image.Transform.EXTENT, box, Image.Resampling.NEAREST)
