"""Conferência dos diretórios de um TIFF antes de entregá-lo ao GDAL."""
from __future__ import annotations

import struct
from typing import BinaryIO

from .transport import SourceRefused

#: O bloco é lido inteiro, e poucos bytes comprimidos podem se expandir a gigabytes.
MAX_BLOCK_BYTES = 64 * 1024 * 1024
MAX_DIRECTORIES = 64
MAX_TAGS = 4096
WIDTH, HEIGHT, BITS, SAMPLES, ROWS, PLANAR, TILE_WIDTH, TILE_HEIGHT = 256, 257, 258, 277, 278, 284, 322, 323
#: Tipos inteiros do TIFF 6.0 e do BigTIFF.
FORMATS = {1: "B", 3: "H", 4: "I", 13: "I", 16: "Q", 18: "Q"}


def _values(source: BinaryIO, order: str, tags: bytes, big: bool) -> dict[int, int]:
    """Primeiro valor de cada etiqueta que define o tamanho dos blocos."""
    entry, inline = (order + "HHQ8s", 8) if big else (order + "HHI4s", 4)
    found = {}
    for tag, kind, count, field in struct.iter_unpack(entry, tags):
        if tag not in (WIDTH, HEIGHT, BITS, SAMPLES, ROWS, PLANAR, TILE_WIDTH, TILE_HEIGHT) or not count:
            continue
        form = order + FORMATS[kind]
        size = struct.calcsize(form)
        if count * size > inline:
            source.seek(struct.unpack(order + ("Q" if big else "I"), field)[0])
            field = source.read(size)
        found[tag] = struct.unpack(form, field[:size])[0]
    return found


def _block_bytes(tags: dict[int, int]) -> int:
    width = tags.get(TILE_WIDTH, tags[WIDTH])
    height = tags[TILE_HEIGHT] if TILE_WIDTH in tags else min(tags[HEIGHT], tags.get(ROWS, tags[HEIGHT]))
    together = tags.get(SAMPLES, 1) if tags.get(PLANAR, 1) == 1 else 1
    # O GDAL expande a máscara de um bit a um byte por pixel.
    return width * height * together * max(1, (tags.get(BITS, 1) + 7) // 8)


def check_directories(source: BinaryIO) -> None:
    """Recusa o arquivo com bloco grande demais em qualquer nível reduzido ou máscara, ou com cadeia sem fim."""
    try:
        source.seek(0)
        head = source.read(16)
        order = {b"II": "<", b"MM": ">"}[head[:2]]
        big = {42: False, 43: True}[struct.unpack(order + "H", head[2:4])[0]]
        offset, = struct.unpack(order + ("Q" if big else "I"), head[8:16] if big else head[4:8])
        count_form, next_form, entry_size = (order + "Q", order + "Q", 20) if big else (order + "H", order + "I", 12)
        for _ in range(MAX_DIRECTORIES):
            source.seek(offset)
            count, = struct.unpack(count_form, source.read(struct.calcsize(count_form)))
            if count > MAX_TAGS:
                break
            size = count * entry_size
            directory = source.read(size + struct.calcsize(next_form))
            if _block_bytes(_values(source, order, directory[:size], big)) > MAX_BLOCK_BYTES:
                raise SourceRefused("Arquivo com blocos grandes demais")
            offset, = struct.unpack(next_form, directory[size:])
            if not offset:
                return
    except (KeyError, struct.error) as exc:
        raise SourceRefused("O arquivo não é um GeoTIFF legível") from exc
    raise SourceRefused("Arquivo com diretórios demais")
