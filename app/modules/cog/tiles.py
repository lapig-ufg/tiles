"""Imagem 256 x 256 composta a partir dos arquivos de uma cena de qualquer acervo público."""
from __future__ import annotations

import io
import math
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Annotated, Literal

import numpy as np
import rasterio
from PIL import Image
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator
from rasterio.errors import RasterioError
from rasterio.warp import transform
from rasterio.windows import Window
from rio_tiler.constants import WEB_MERCATOR_TMS

from app.modules.bdc.transport import digest
from app.modules.bdc.visualization import PALETTE, visualize

from .transport import (
    MAX_URL_LENGTH, Headers, Meter, Origins, RemoteFile, SourceChanged, SourceRefused, SourceUnavailable, origin_lease,
    validate_url,
)

RENDER_VERSION = 1
SIZE = 256
MAX_WINDOW_PIXELS = 2048 ** 2
MAX_BLOCK_PIXELS = 4096 ** 2
GDAL = dict(GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR", GDAL_CACHEMAX=64 * 1024 * 1024)


def _public(url: str) -> str:
    validate_url(url)
    return url


FileUrl = Annotated[str, Field(max_length=MAX_URL_LENGTH), AfterValidator(_public)]
Limits = Annotated[list[float], Field(min_length=3, max_length=3)]


class ComposedTile(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    files: Annotated[list[FileUrl], Field(min_length=3, max_length=3)]
    min: Limits
    max: Limits
    gamma: float = Field(1.0, gt=0, le=10)
    index: Literal["NDVI"] | None = None
    rgb: bool = False
    bias: float = 0.0
    offset: float = 0.0
    nodata: float | None = None
    z: int = Field(ge=6, le=18)
    x: int = Field(ge=0)
    y: int = Field(ge=0)

    @model_validator(mode="after")
    def _consistent(self) -> "ComposedTile":
        if any(high <= low for low, high in zip(self.min, self.max)):
            raise ValueError("Intervalo inválido")
        if max(self.x, self.y) >= 2 ** self.z:
            raise ValueError("Posição fora da grade")
        return self

    def bands(self) -> list[tuple[str, int]]:
        """Arquivos a ler e a banda de cada um, na ordem dos canais."""
        if self.rgb:
            return [(self.files[0], band) for band in (1, 2, 3)]
        return [(url, 1) for url in (self.files[:2] if self.index else self.files)]


def tile_key(tile: ComposedTile) -> str:
    described = {name: getattr(tile, name) for name in sorted(ComposedTile.model_fields)}
    return "cog/" + digest([RENDER_VERSION, PALETTE, described]) + ".png"


def _centers(tile: ComposedTile, crs) -> tuple[np.ndarray, np.ndarray]:
    bounds = WEB_MERCATOR_TMS.xy_bounds(tile.x, tile.y, tile.z)
    rows, columns = np.indices((SIZE, SIZE))
    east = bounds.left + (columns + 0.5) * (bounds.right - bounds.left) / SIZE
    north = bounds.top - (rows + 0.5) * (bounds.top - bounds.bottom) / SIZE
    return tuple(np.asarray(axis) for axis in transform("EPSG:3857", crs, east.ravel(), north.ravel()))


def _level(source, east: np.ndarray, north: np.ndarray, band: int) -> int | None:
    """Nível reduzido de resolução mais próxima da tela, como na leitura feita pelo navegador."""
    middle = SIZE * SIZE // 2 + SIZE // 2
    across = math.hypot(east[middle + 1] - east[middle], north[middle + 1] - north[middle])
    pixel = math.hypot(source.transform.a, source.transform.d)
    if not (math.isfinite(across) and across > 0 and pixel > 0):
        return None
    wanted = math.log(across / pixel)
    levels = [1, *source.overviews(band)]
    nearest = min(range(len(levels)), key=lambda at: abs(math.log(levels[at]) - wanted))
    return nearest - 1 if nearest else None


def _open(remote: RemoteFile, level: int | None = None):
    name = f"{id(remote):x}.tif"

    def opener(path: str, mode: str = "rb", **_: object) -> RemoteFile:
        # O GDAL também procura arquivos auxiliares ao lado do original.
        if path != name or "w" in mode:
            raise FileNotFoundError(path)
        remote.seek(0)
        return remote

    options = {} if level is None else {"overview_level": level}
    return rasterio.open(name, opener=opener, driver="GTiff", **options)


def _blocks(source, window: Window, band: int) -> list[tuple[int, int]]:
    height, width = source.block_shapes[band - 1]
    found = []
    for row in range(window.row_off // height, (window.row_off + window.height - 1) // height + 1):
        for column in range(window.col_off // width, (window.col_off + window.width - 1) // width + 1):
            place = [source.get_tag_item(f"BLOCK_{name}_{column}_{row}", "TIFF", bidx=band)
                     for name in ("OFFSET", "SIZE")]
            if all(place):
                found.append((int(place[0]), int(place[1])))
    return found


def _read(source, remote: RemoteFile, bands: list[int], east: np.ndarray, north: np.ndarray) -> np.ma.MaskedArray:
    found = np.ma.masked_all((len(bands), SIZE * SIZE), dtype=np.float64)
    inverse = ~source.transform
    columns = inverse.a * east + inverse.b * north + inverse.c
    rows = inverse.d * east + inverse.e * north + inverse.f
    finite = np.isfinite(rows) & np.isfinite(columns)
    rows, columns = (np.floor(np.where(finite, axis, -1)) for axis in (rows, columns))
    inside = finite & (rows >= 0) & (rows < source.height) & (columns >= 0) & (columns < source.width)
    if not inside.any():
        return found
    rows, columns = rows[inside].astype(np.int64), columns[inside].astype(np.int64)
    top, left = int(rows.min()), int(columns.min())
    window = Window(left, top, int(columns.max()) - left + 1, int(rows.max()) - top + 1)
    if window.width * window.height > MAX_WINDOW_PIXELS:
        raise SourceRefused("Arquivo sem níveis reduzidos adequados")
    remote.fetch([part for band in bands for part in _blocks(source, window, band)])
    found[:, inside] = source.read(bands, window=window, masked=True)[:, rows - top, columns - left]
    return found


def _sample(remote: RemoteFile, tile: ComposedTile, bands: list[int]) -> np.ma.MaskedArray:
    with rasterio.Env(**GDAL):
        with _open(remote) as source:
            if source.crs is None or source.count < max(bands):
                raise SourceRefused("Arquivo sem projeção ou sem a banda pedida")
            if max(height * width for height, width in source.block_shapes) > MAX_BLOCK_PIXELS:
                raise SourceRefused("Arquivo sem blocos internos")
            east, north = _centers(tile, source.crs)
            level = _level(source, east, north, bands[0])
            found = _read(source, remote, bands, east, north) if level is None else None
        # Um arquivo por vez: o rasterio 1.4.3 falha ao fechar um sobre o outro com o mesmo leitor.
        if found is None:
            with _open(remote, level) as source:
                found = _read(source, remote, bands, east, north)
    if tile.nodata is not None:
        found = np.ma.masked_equal(found, tile.nodata, copy=False)
    return found.reshape(len(bands), SIZE, SIZE)


class Renderer:
    def __init__(self, origins: Origins | None = None) -> None:
        self.origins = origins or Origins()
        self.headers = Headers()
        # Filas separadas: a leitura de um arquivo espera pela leitura dos próprios trechos.
        self._files = ThreadPoolExecutor(24, thread_name_prefix="cog-file")
        self._ranges = ThreadPoolExecutor(48, thread_name_prefix="cog-range")

    def _file(self, url: str, tile: ComposedTile, bands: list[int], address: str, meter: Meter) -> np.ma.MaskedArray:
        for last in (False, True):
            remote = None
            try:
                remote = RemoteFile(url, self.origins, self.headers, self._ranges, address, meter)
                return _sample(remote, tile, bands)
            except SourceChanged:
                self.headers.discard(url)
                if last:
                    raise
            except RasterioError as exc:
                failure = remote.failure if remote else None
                if isinstance(failure, SourceChanged) and not last:
                    self.headers.discard(url)
                    continue
                if failure is not None:
                    raise failure from exc
                raise SourceRefused("O arquivo não é um GeoTIFF legível") from exc
        raise SourceUnavailable("O arquivo mudou durante a leitura")

    def render(self, tile: ComposedTile, background: bool = False, signed: list[str] | None = None,
               meter: Meter | None = None) -> bytes:
        """PNG da imagem; todo transparente quando a cena não tem dados na área."""
        meter = meter or Meter()
        addresses = dict(zip(tile.files, signed or tile.files))
        files: dict[str, list[int]] = {}
        for url, band in tile.bands():
            files.setdefault(url, [])
            if band not in files[url]:
                files[url].append(band)
        with origin_lease(tile.files, background) as parallel:
            read: Callable = lambda item: self._file(item[0], tile, item[1], addresses[item[0]], meter)
            found = map(read, files.items()) if parallel == 1 else self._files.map(read, files.items())
            read_bands = {(url, band): layer
                          for (url, bands), layers in zip(files.items(), found)
                          for band, layer in zip(bands, layers)}
        layers = np.ma.stack([read_bands[place] for place in tile.bands()])
        zero = tile.offset + (tile.bias if tile.index else 0)
        limits = 1 if tile.index else 3
        rgba = visualize(layers.filled(np.nan) - zero, ~np.ma.getmaskarray(layers).any(axis=0),
                         tile.min[:limits], tile.max[:limits], tile.gamma, ndvi=bool(tile.index))
        output = io.BytesIO()
        Image.fromarray(rgba, "RGBA").save(output, "PNG", compress_level=6)
        return output.getvalue()


_renderer: Renderer | None = None
_creation = threading.Lock()


def renderer() -> Renderer:
    global _renderer
    with _creation:
        if _renderer is None:
            _renderer = Renderer()
        return _renderer
