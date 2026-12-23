import math

import pytest
from PIL import Image

from app.modules.inspace.window import EARTH_RADIUS, WORLD, Window


def tile_of(lon, lat, zoom):
    count = 2 ** zoom
    return (int((lon + 180) / 360 * count),
            int((1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * count))


def gradient(size):
    image = Image.new('RGBA', (size, size))
    image.putdata([(x % 256, y % 256, (x // 256) * 16 + y // 256, 255) for y in range(size) for x in range(size)])
    return image


@pytest.mark.parametrize('lat', [0, 60, -33.5])
def test_janela_mede_duas_meias_janelas_no_terreno(lat):
    window = Window.around(-49, lat, 4000, 30)
    side = (window.right - window.left) * math.cos(math.radians(lat))
    assert side == pytest.approx(8000)
    assert window.top - window.bottom == pytest.approx(window.right - window.left)
    assert (window.left + window.right) / 2 == pytest.approx(EARTH_RADIUS * math.radians(-49))


@pytest.mark.parametrize('half_window, scale, size', [
    (250, 30, 256), (3840, 30, 256), (3841, 30, 512), (7680, 30, 512), (7681, 30, 1024),
    (1280, 10, 256), (2560, 10, 512), (5120, 10, 1024), (40_000, 10, 1024), (40_000, 30, 1024),
])
def test_miniatura_tem_o_menor_tamanho_que_comporta_os_pixels_nativos(half_window, scale, size):
    assert Window.around(0, 0, half_window, scale).size == size


def test_ponto_fica_no_centro_da_peca_que_o_contem():
    lon, lat, zoom = -49.27, -16.68, 13
    window = Window.around(lon, lat, 4000, 30)
    thumbnail = Image.new('RGBA', (window.size, window.size), (0, 0, 0, 255))
    center = window.size // 2
    for dx in (-1, 0):
        for dy in (-1, 0):
            thumbnail.putpixel((center + dx, center + dy), (255, 0, 0, 255))
    x, y = tile_of(lon, lat, zoom)
    piece = window.crop(thumbnail, x, y, zoom)
    span = WORLD / 2 ** zoom
    px = (EARTH_RADIUS * math.radians(lon) - (x * span - WORLD / 2)) / span * 256
    py = (WORLD / 2 - y * span - EARTH_RADIUS * math.asinh(math.tan(math.radians(lat)))) / span * 256
    assert piece.getpixel((int(px), int(py)))[0] == 255
    assert piece.getpixel(((int(px) + 128) % 256, int(py)))[0] == 0


def test_pecas_vizinhas_continuam_uma_na_outra():
    window = Window.around(-49.27, -16.68, 4000, 30)
    thumbnail = gradient(window.size)
    x, y = tile_of(-49.27, -16.68, 13)
    joined = Image.new('RGBA', (512, 256))
    joined.paste(window.crop(thumbnail, x, y, 13), (0, 0))
    joined.paste(window.crop(thumbnail, x + 1, y, 13), (256, 0))
    parent_left = window.crop(thumbnail, x // 2, y // 2, 12)
    assert joined.getpixel((255, 100))[:3] != (0, 0, 0)
    step = joined.getpixel((256, 100))[0] - joined.getpixel((255, 100))[0]
    assert step % 256 in (0, 1, 2)
    assert parent_left is not None


def test_fora_da_miniatura_a_peca_fica_transparente():
    window = Window.around(-49.27, -16.68, 250, 30)
    x, y = tile_of(-49.27, -16.68, 13)
    piece = window.crop(Image.new('RGBA', (window.size, window.size), (9, 9, 9, 255)), x, y, 13)
    alpha = piece.getchannel('A')
    assert alpha.getextrema() == (0, 255)
    assert sum(alpha.histogram()[1:]) < 256 * 256 / 20


def test_peca_sem_intersecao_nao_e_recortada():
    window = Window.around(-49.27, -16.68, 4000, 30)
    x, y = tile_of(-49.27, -16.68, 13)
    assert window.intersects(x, y, 13)
    assert not window.intersects(x + 3, y, 13) and not window.intersects(x, y - 3, 13)
    assert window.crop(Image.new('RGBA', (window.size, window.size)), x + 3, y, 13) is None


@pytest.mark.parametrize('lon', [179.999, -179.999])
def test_janela_atravessa_o_antimeridiano(lon):
    window = Window.around(lon, 0, 4000, 30)
    last = 2 ** 13 - 1
    assert window.intersects(0, 4096, 13) and window.intersects(last, 4096, 13)
    assert not window.intersects(2, 4096, 13) and not window.intersects(last - 2, 4096, 13)
    thumbnail = Image.new('RGBA', (window.size, window.size), (7, 7, 7, 255))
    west, east = window.crop(thumbnail, last, 4096, 13), window.crop(thumbnail, 0, 4096, 13)
    assert west.getpixel((255, 10))[3] == 255 and west.getpixel((0, 10))[3] == 0
    assert east.getpixel((0, 10))[3] == 255 and east.getpixel((255, 10))[3] == 0
