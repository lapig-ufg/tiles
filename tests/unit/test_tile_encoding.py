import io

import numpy as np
import pytest
from PIL import Image

from app.modules.bdc.encoding import content_type, encode_tile


def detailed(alpha=255):
    """Textura suave com ruído fino, como a de uma cena: o PNG não a comprime bem."""
    rows, columns = np.indices((256, 256))
    base = 110 + 50 * np.sin(rows / 23) + 40 * np.cos(columns / 31)
    noise = np.random.default_rng(7).normal(0, 6, (256, 256, 3))
    rgb = (base[..., None] + noise + (20, 0, -20)).clip(0, 255).astype('uint8')
    return np.dstack([rgb, np.full((256, 256), alpha, 'uint8')])


def opened(data):
    return Image.open(io.BytesIO(data))


def plain_png(rgba):
    output = io.BytesIO()
    Image.fromarray(rgba).save(output, 'PNG')
    return output.getvalue()


def test_sem_pedido_de_jpeg_os_bytes_sao_os_do_png_de_sempre():
    rgba = detailed()
    assert encode_tile(rgba) == plain_png(rgba)
    assert content_type(encode_tile(rgba)) == 'image/png'


def test_imagem_detalhada_sai_menor_e_com_a_cor_completa():
    rgba = detailed()
    data = encode_tile(rgba, 'jpeg')
    image = opened(data)
    assert content_type(data) == 'image/jpeg'
    assert (image.format, image.mode, image.size) == ('JPEG', 'RGB', (256, 256))
    assert all(sampling[1:3] == (1, 1) for sampling in image.layer)
    assert len(data) <= .7 * len(plain_png(rgba))
    assert np.abs(np.asarray(image, int) - rgba[..., :3]).mean() < 5


def test_um_pixel_sem_dado_mantem_o_png():
    rgba = detailed()
    rgba[40, 50] = 0
    data = encode_tile(rgba, 'jpeg')
    assert data == plain_png(rgba)
    assert opened(data).getpixel((50, 40)) == (0, 0, 0, 0)


def test_indice_mantem_o_png():
    rgba = detailed()
    assert encode_tile(rgba, 'jpeg', index=True) == plain_png(rgba)


def test_jpeg_que_economiza_pouco_da_lugar_ao_png():
    rgba = np.zeros((256, 256, 4), 'uint8')
    rgba[..., 3] = 255
    rgba[:128, :, 0] = 200
    assert content_type(encode_tile(rgba, 'jpeg')) == 'image/png'


@pytest.mark.parametrize('level', [0, 1, 254, 255])
def test_imagem_uniforme_nos_extremos_nunca_vira_jpeg(level):
    rgba = np.full((256, 256, 4), level, 'uint8')
    rgba[..., 3] = 255
    assert encode_tile(rgba, 'jpeg') == plain_png(rgba)


@pytest.mark.parametrize('level,step', [(0, 1), (255, -1)])
def test_detalhe_que_o_jpeg_apagaria_mantem_o_png(level, step):
    rgba = np.full((256, 256, 4), 255, 'uint8')
    faint = np.random.default_rng(3).random((256, 256, 3)) < .01
    rgba[..., :3] = np.where(faint, level + step, level)
    whole = plain_png(rgba)
    flat = io.BytesIO()
    Image.fromarray(rgba[..., :3]).save(flat, 'JPEG', quality=90, subsampling=0)
    assert opened(flat.getvalue()).getextrema() == ((level, level),) * 3
    assert len(flat.getvalue()) < .7 * len(whole)
    assert encode_tile(rgba, 'jpeg') == whole


def test_formato_desconhecido_e_recusado():
    with pytest.raises(ValueError):
        encode_tile(detailed(), 'webp')
