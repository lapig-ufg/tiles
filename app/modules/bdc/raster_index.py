from contextlib import suppress

import rasterio
from rasterio.errors import RasterioIOError


def load_index(path):
    """Traz para a memória do GDAL o índice das imagens reduzidas e devolve o próprio endereço.

    No rasterio 1.4.3, ``overviews`` e a consulta da máscara leem esse índice sem liberar o GIL. A
    ``RangeBridge`` responde em outra linha de execução do mesmo processo e nunca teria a vez: tudo
    pararia até o tempo limite do GDAL. A abertura libera o GIL, e ``OVERVIEW_LEVEL`` faz o GDAL ler
    o índice inteiro ali. Dispensável quando o rasterio liberar o GIL nas duas consultas.
    """
    # O arquivo sem imagens reduzidas recusa o nível; qualquer outra falha se repete na abertura de fato.
    with suppress(RasterioIOError):
        rasterio.open(path, OVERVIEW_LEVEL=0).close()
    return path
