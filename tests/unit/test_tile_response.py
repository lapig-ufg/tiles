"""O tile pronto sai em um único envio e só ele pode ficar no navegador."""
import asyncio

from app.core.tile_response import TILE_CACHE_CONTROL, tile_png_response


def _enviar(response):
    mensagens = []

    async def send(message):
        mensagens.append(message)

    asyncio.run(response({"type": "http", "method": "GET", "headers": []}, None, send))
    return mensagens


def test_png_com_quebras_de_linha_sai_em_um_unico_bloco():
    png = b"\x89PNG\r\n\x1a\n" + b"\n" * 500
    inicio, *corpos = _enviar(tile_png_response(png))
    assert inicio["status"] == 200
    assert [c["body"] for c in corpos] == [png]
    headers = dict(inicio["headers"])
    assert headers[b"content-type"] == b"image/png"
    assert headers[b"content-length"] == str(len(png)).encode()
    assert headers[b"cache-control"] == TILE_CACHE_CONTROL.encode()


def test_cabecalhos_extras_sao_preservados():
    response = tile_png_response(b"png", headers={"X-Cache": "HIT", "X-Image-Id": "LC08"})
    assert response.headers["x-cache"] == "HIT"
    assert response.headers["x-image-id"] == "LC08"
    assert response.headers["cache-control"] == TILE_CACHE_CONTROL
