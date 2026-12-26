"""Formato em que as imagens compostas pelo serviço são gravadas."""
import io
from typing import Literal

import numpy as np
from PIL import Image

Encoding = Literal["png", "jpeg"]

JPEG_QUALITY = 90
# Acima desta fração do PNG, a perda de qualidade não compensa o espaço economizado.
WORTHWHILE = 0.7
JPEG_START = b"\xff\xd8\xff"


def content_type(data: bytes) -> str:
    return "image/jpeg" if data.startswith(JPEG_START) else "image/png"


def _save(image: Image.Image, format_: str, **options) -> bytes:
    output = io.BytesIO()
    image.save(output, format_, **options)
    return output.getvalue()


def _uniform_extreme(data: bytes) -> bool:
    with Image.open(io.BytesIO(data)) as image:
        return image.convert("RGB").getextrema() in (((0, 0),) * 3, ((255, 255),) * 3)


def encode_tile(rgba: np.ndarray, encoding: Encoding = "png", index: bool = False) -> bytes:
    """PNG ou, quando pedido e vantajoso, JPEG.

    O JPEG não guarda transparência e altera a escala de cores dos índices; nesses casos a imagem
    continua em PNG. Quem recebe um JPEG pode contar que ele tem conteúdo em todos os pixels.
    """
    if encoding not in ("png", "jpeg"):
        raise ValueError("Formato de imagem inválido")
    whole = _save(Image.fromarray(rgba, "RGBA"), "PNG")
    if encoding == "png" or index or not (rgba[..., 3] == 255).all():
        return whole
    # Sem reduzir a resolução da cor, que é o que distingue os alvos em falsa cor.
    compact = _save(Image.fromarray(rgba[..., :3], "RGB"), "JPEG", quality=JPEG_QUALITY, subsampling=0)
    if len(compact) > WORTHWHILE * len(whole) or _uniform_extreme(compact):
        return whole
    return compact
