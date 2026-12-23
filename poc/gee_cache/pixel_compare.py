import io
import math

import numpy as np
from PIL import Image


def compare_rgba(reference: bytes, candidate: bytes) -> dict:
    with Image.open(io.BytesIO(reference)) as first, Image.open(io.BytesIO(candidate)) as second:
        if first.size != second.size:
            raise ValueError('Dimensões das imagens não coincidem')
        left = np.asarray(first.convert('RGBA'), dtype=np.int16)
        right = np.asarray(second.convert('RGBA'), dtype=np.int16)
    difference = np.abs(left - right)
    changed = np.any(difference != 0, axis=2)
    return {
        'identical': not bool(changed.any()),
        'different_pixels': int(changed.sum()),
        'different_alpha': int(np.count_nonzero(difference[:, :, 3])),
        'pixel_count': int(changed.size),
        'mae': float(difference.mean()),
        'rmse': math.sqrt(float(np.square(difference.astype(np.float64)).mean())),
        'max_error': int(difference.max()),
    }
