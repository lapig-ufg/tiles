"""Leitura raster em processo reutilizado: mesmos pixels, sem vazar resposta entre leituras."""
import os
import signal
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np
import pytest
import rasterio
from morecantile import tms
from rasterio.transform import from_bounds
from rio_tiler.errors import TileOutsideBounds

from app.modules.stac import raster_pool, render
from app.modules.stac.errors import Unavailable

TILE = {'x': 100, 'y': 100, 'z': 8}


def cog(path, value, masked=False):
    bounds = tms.get('WebMercatorQuad').xy_bounds(100, 100, 8)
    data = (np.arange(65536, dtype='uint16').reshape(256, 256) // 7 + value).astype('uint16')
    if masked:
        data[:40] = 0
    with rasterio.open(path, 'w', driver='COG', count=1, dtype='uint16', crs='EPSG:3857', nodata=0,
                       transform=from_bounds(*bounds, 256, 256), width=256, height=256) as dst:
        dst.write(data, 1)
    return path.read_bytes()


@pytest.fixture
def server():
    files = {}

    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def _send(self, body):
            data = files.get(self.path)
            if data is None:
                self.send_response(404)
                self.send_header('Content-Length', '0')
                self.end_headers()
                return
            if callable(data):
                data = data()
            start, end, status = 0, len(data) - 1, 200
            if self.headers.get('Range'):
                first, last = self.headers['Range'].split('=')[1].split('-')
                start, end, status = int(first), min(int(last or end), end), 206
            self.send_response(status)
            self.send_header('Accept-Ranges', 'bytes')
            self.send_header('Content-Length', str(end - start + 1))
            if status == 206:
                self.send_header('Content-Range', f'bytes {start}-{end}/{len(data)}')
            self.end_headers()
            if body:
                self.wfile.write(data[start:end + 1])

        def do_GET(self):
            self._send(True)

        def do_HEAD(self):
            self._send(False)

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield files, f'http://127.0.0.1:{httpd.server_port}'
    httpd.shutdown()
    httpd.server_close()


@pytest.fixture
def pool(monkeypatch):
    fresh = raster_pool.RasterPool()
    monkeypatch.setattr(render, 'pool', fresh)
    yield fresh
    for worker in fresh._idle:
        worker.close()


def test_reutiliza_o_processo_e_devolve_os_mesmos_pixels(server, pool, tmp_path):
    files, origin = server
    pids = []
    for name, value, masked in (('a', 10, False), ('b', 900, True), ('c', 5000, False)):
        path = tmp_path / f'{name}.tif'
        files[f'/{name}.tif'] = cog(path, value, masked)
        remote = render._read(f'{origin}/{name}.tif', TILE)
        local = render._read_dataset(str(path), TILE)
        np.testing.assert_array_equal(np.ma.getmaskarray(remote), np.ma.getmaskarray(local))
        np.testing.assert_array_equal(remote.data, local.data)
        pids.append(pool._idle[0].process.pid)
    assert len(set(pids)) == 1


def test_mesma_url_com_outro_conteudo_nao_devolve_blocos_antigos(server, pool, tmp_path):
    files, origin = server
    files['/x.tif'] = cog(tmp_path / 'x1.tif', 10)
    before = render._read(f'{origin}/x.tif', TILE).data.copy()
    files['/x.tif'] = cog(tmp_path / 'x2.tif', 20000)
    after = render._read(f'{origin}/x.tif', TILE).data
    np.testing.assert_array_equal(after, before + 19990)


def test_falha_e_fora_da_area_nao_derrubam_o_processo(server, pool, tmp_path):
    files, origin = server
    files['/a.tif'] = cog(tmp_path / 'a.tif', 10)
    render._read(f'{origin}/a.tif', TILE)
    pid = pool._idle[0].process.pid
    with pytest.raises(Unavailable):
        render._read(f'{origin}/ausente.tif', TILE)
    with pytest.raises(TileOutsideBounds):
        render._read(f'{origin}/a.tif', {'x': 0, 'y': 0, 'z': 8})
    render._read(f'{origin}/a.tif', TILE)
    assert pool._idle[0].process.pid == pid


def test_processo_encerrado_enquanto_ocioso_e_substituido(server, pool, tmp_path):
    files, origin = server
    files['/a.tif'] = cog(tmp_path / 'a.tif', 10)
    expected = render._read(f'{origin}/a.tif', TILE).data.copy()
    dead = pool._idle[0].process
    os.kill(dead.pid, signal.SIGKILL)
    dead.wait()
    np.testing.assert_array_equal(render._read(f'{origin}/a.tif', TILE).data, expected)
    assert pool._idle[0].process.pid != dead.pid


def test_prazo_esgotado_descarta_o_processo(server, pool, tmp_path):
    files, origin = server
    data = cog(tmp_path / 'a.tif', 10)
    files['/a.tif'] = data
    render._read(f'{origin}/a.tif', TILE)
    slow = pool._idle[0].process
    release = threading.Event()

    def hold():
        release.wait(10)
        return data

    files['/lento.tif'] = hold
    with pytest.raises(TimeoutError):
        pool.read(f'{origin}/lento.tif', 100, 100, 8, timeout=0.5)
    release.set()
    assert slow.poll() is not None
    assert pool._idle == []


def test_processo_ocioso_encerra_sozinho(monkeypatch):
    monkeypatch.setattr(raster_pool, 'IDLE_SECONDS', 0.2)
    worker = raster_pool._Worker()
    try:
        assert worker.process.wait(timeout=20) == 0
    finally:
        worker.close()


def test_filho_nao_herda_processos_ociosos():
    marker = object()
    raster_pool.pool._idle.append(marker)
    try:
        read_end, write_end = os.pipe()
        pid = os.fork()
        if pid == 0:
            os.write(write_end, str(len(raster_pool.pool._idle)).encode())
            os._exit(0)
        os.waitpid(pid, 0)
        assert os.read(read_end, 8) == b'0'
        assert raster_pool.pool._idle == [marker]
    finally:
        raster_pool.pool._idle.remove(marker)
        os.close(read_end)
        os.close(write_end)
