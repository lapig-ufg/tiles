import re
import struct
from threading import Barrier, Thread

import numpy as np
import pytest
import rasterio
from rasterio.enums import Resampling
from rasterio.shutil import copy
from rasterio.transform import from_bounds
from rio_tiler.io import Reader

from app.modules.bdc import service
from app.modules.bdc.transport import ServicePaused

ITEM = {'assets': {'visual': {'href': 'https://data.inpe.br/bdc/visual.tif', 'type': 'image/tiff'}}}
PROFILE = dict(bands=['visual'], native_rgb=True, ndvi=False, scale=1, offset=0,
               min=[0, 0, 0], max=[255, 255, 255], gamma=1)


@pytest.fixture(scope='module')
def spread_raster(tmp_path_factory):
    """Arquivo em que o índice da primeira redução fica longe do começo, como nos CBERS WFI do INPE."""
    folder = tmp_path_factory.mktemp('raster')
    side = 1024
    pixels = np.random.default_rng(7).integers(1, 255, (3, side, side), 'uint8')
    with rasterio.open(folder / 'plain.tif', 'w', driver='GTiff', width=side, height=side, count=3, dtype='uint8',
                       photometric='RGB', tiled=True, blockxsize=256, blockysize=256, crs='EPSG:3857',
                       transform=from_bounds(0, -40000, 40000, 0, side, side)) as target:
        target.write(pixels)
        target.build_overviews([2, 4, 8], Resampling.nearest)
    copy(folder / 'plain.tif', folder / 'cog.tif', driver='GTiff', COPY_SRC_OVERVIEWS='YES', TILED='YES',
         BLOCKXSIZE=256, BLOCKYSIZE=256, PHOTOMETRIC='RGB')
    data = bytearray((folder / 'cog.tif').read_bytes())
    first = struct.unpack('<I', data[4:8])[0]
    link = first + 2 + struct.unpack('<H', data[first:first + 2])[0] * 12
    second = struct.unpack('<I', data[link:link + 4])[0]
    length = 6 + struct.unpack('<H', data[second:second + 2])[0] * 12
    data[link:link + 4] = struct.pack('<I', len(data))
    data += data[second:second + length]
    path = folder / 'spread.tif'
    path.write_bytes(data)
    return path


class Remote:
    def __init__(self, path, failure=None):
        self.data = path.read_bytes()
        self.failure = failure
        self.ranges = []

    def request(self, url, method='GET', byte_range=None):
        headers = {'Content-Type': 'image/tiff', 'Accept-Ranges': 'bytes', 'Content-Length': str(len(self.data))}
        if method == 'HEAD':
            return dict(status=200, headers=headers), b''
        start, end = map(int, re.fullmatch(r'bytes=(\d+)-(\d+)', byte_range).groups())
        self.ranges.append((start, end))
        if self.failure and start >= 32768:
            raise self.failure
        body = self.data[start:end + 1]
        headers.update({'Content-Length': str(len(body)),
                        'Content-Range': f'bytes {start}-{start + len(body) - 1}/{len(self.data)}'})
        return dict(status=206, headers=headers), body


@pytest.fixture(autouse=True)
def short_wait(monkeypatch):
    monkeypatch.setattr(service, 'GDAL_OPTIONS', dict(service.GDAL_OPTIONS, GDAL_HTTP_TIMEOUT=1))


def test_reads_the_reduced_image_when_its_index_is_far_from_the_start(spread_raster):
    remote = Remote(spread_raster)

    image = service.render_pixels(remote, ITEM, PROFILE, 512, 512, 10)

    with Reader(str(spread_raster)) as reader:
        expected = reader.tile(512, 512, 10, tilesize=256, resampling_method='nearest', reproject_method='nearest')
    assert np.array_equal(np.moveaxis(image[..., :3], -1, 0)[:, expected.mask > 0], expected.data[:, expected.mask > 0])
    assert np.array_equal(image[..., 3], expected.mask)
    assert sum(end - start + 1 for start, end in remote.ranges) < len(remote.data) / 2


def test_two_people_read_at_the_same_time(spread_raster):
    together = Barrier(2)
    images = []

    class Slow(Remote):
        def request(self, *args):
            if not self.ranges:
                together.wait(5)
            return super().request(*args)

    def render():
        images.append(service.render_pixels(Slow(spread_raster), ITEM, PROFILE, 512, 512, 10))

    people = [Thread(target=render) for _ in range(2)]
    for person in people:
        person.start()
    for person in people:
        person.join(30)
    assert len(images) == 2 and np.array_equal(*images)


def test_failed_read_of_the_index_is_not_hidden_by_a_full_resolution_image(spread_raster):
    with pytest.raises(ServicePaused, match='HTTP 429'):
        service.render_pixels(Remote(spread_raster, ServicePaused('HTTP 429')), ITEM, PROFILE, 512, 512, 10)
