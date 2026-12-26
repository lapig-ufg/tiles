"""Imagens vazias já comprovadas, consultadas antes de disputar uma vaga de geração.

O cache compartilhado não aceita imagem sem pixels. Sem este registro, cada pedido de um ponto na
borda da cena ocuparia uma vaga só para devolver a mesma imagem vazia.
"""
import hashlib
import json
import logging
import time
from functools import lru_cache
from pathlib import Path

import numpy as np

from .tile_validity import PROOF_TTL, absence_kind, checked_time, valid_diagnostics
from .transport import atomic_write, digest


@lru_cache(maxsize=1)
def empty_png():
    from .service import encode_image
    return encode_image(np.zeros((256, 256, 4), dtype='uint8'), 'png')


def _path(root, key):
    return Path(root) / 'absences' / (digest(key) + '.json')


def remember_absence(root, key, document):
    if (document is None or absence_kind(document) is None
            or document['content_sha256'] != hashlib.sha256(empty_png()).hexdigest()):
        return
    try:
        atomic_write(_path(root, key), json.dumps(document, allow_nan=False).encode('utf-8'))
    except OSError:
        logging.getLogger(__name__).warning('Registro de imagem BDC vazia indisponível')


def known_absence(root, key, context, revision):
    try:
        document = json.loads(_path(root, key).read_text())
    except (OSError, ValueError):
        return None
    data = empty_png()
    if (not valid_diagnostics(document, context, revision, hashlib.sha256(data).hexdigest())
            or absence_kind(document) is None or checked_time(document).timestamp() + PROOF_TTL <= time.time()):
        return None
    return data
