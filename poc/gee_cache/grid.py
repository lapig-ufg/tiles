import io
import math
from dataclasses import dataclass

from PIL import Image


@dataclass(frozen=True)
class TileBlock:
    x: int
    y: int
    z: int
    size: int

    def __post_init__(self):
        self._validate(self.x, self.y, self.z, self.size)
        extent = 1 << self.z
        if not 0 <= self.x < extent or self.x % self.size or self.y % self.size:
            raise ValueError('Origem do bloco fora da grade alinhada')

    @staticmethod
    def _validate(x, y, z, size):
        if any(type(value) is not int for value in (x, y, z, size)):
            raise ValueError('Coordenadas e dimensões devem ser inteiros')
        if not 0 <= z <= 30 or size not in (1, 4, 8):
            raise ValueError('Zoom ou dimensão de bloco inválidos')
        if size > (1 << z) or not 0 <= y < (1 << z):
            raise ValueError('Bloco fora da extensão vertical da grade')

    @classmethod
    def for_tile(cls, x, y, z, size):
        cls._validate(x, y, z, size)
        x %= 1 << z
        return cls(x // size * size, y // size * size, z, size)

    def pixel_grid(self):
        half_world = math.pi * 6378137
        resolution = 2 * half_world / (256 * (1 << self.z))
        return {
            'dimensions': {'width': 256 * self.size, 'height': 256 * self.size},
            'crsCode': 'EPSG:3857',
            'affineTransform': {
                'scaleX': resolution, 'shearX': 0,
                'translateX': -half_world + self.x * 256 * resolution,
                'shearY': 0, 'scaleY': -resolution,
                'translateY': half_world - self.y * 256 * resolution,
            },
        }

    def crop_box(self, x, y):
        self._validate(x, y, self.z, self.size)
        column = x % (1 << self.z) - self.x
        row = y - self.y
        if not 0 <= column < self.size or not 0 <= row < self.size:
            raise ValueError('Tile não pertence ao bloco')
        return column * 256, row * 256, (column + 1) * 256, (row + 1) * 256

    def extract_tile(self, encoded, x, y):
        box = self.crop_box(x, y)
        with Image.open(io.BytesIO(encoded)) as image:
            if image.size != (256 * self.size, 256 * self.size):
                raise ValueError('Dimensões da imagem não correspondem ao bloco')
            tile = image.convert('RGBA').crop(box)
        result = io.BytesIO()
        tile.save(result, format='PNG')
        return result.getvalue()
