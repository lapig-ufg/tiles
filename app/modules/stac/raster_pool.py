"""Processos de leitura raster reutilizados entre bandas.

A leitura continua fora do processo principal, porque o GDAL pode reter o GIL enquanto
aguarda o servidor HTTP local de blocos. O que muda é não abrir um interpretador por banda:
importar rasterio e rio-tiler custa bem mais do que ler a quadrícula.
"""
from __future__ import annotations

import json
import os
import select
import subprocess
import sys
import threading
import time

OK, FAILED, OUTSIDE = 0, 1, 2
PAYLOAD_BYTES = 139264  # 256 × 256 × uint16 + máscara de 1 bit por pixel

# Um processo ocioso por processo da aplicação, por pouco tempo: as bandas de um tile são
# lidas em sequência, e a API tem vários processos dividindo o limite de memória do contêiner.
IDLE_PROCESSES = 1
IDLE_SECONDS = 15
READS_PER_PROCESS = 1000


class RasterReadError(Exception):
    pass


class _Gone(Exception):
    """O processo encerrou antes de responder."""


class _Worker:
    def __init__(self):
        self.reads = 0
        self.process = subprocess.Popen(
            [sys.executable, '-m', 'app.modules.stac.raster_worker', str(IDLE_SECONDS)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0,
        )

    def read(self, request: bytes, deadline: float) -> tuple[int, bytes]:
        self.reads += 1
        try:
            self.process.stdin.write(request)
        except OSError:
            raise _Gone() from None
        status = self._receive(1, deadline)[0]
        return status, self._receive(PAYLOAD_BYTES, deadline) if status == OK else b''

    def _receive(self, size, deadline):
        fd = self.process.stdout.fileno()
        poller = select.poll()
        poller.register(fd, select.POLLIN | select.POLLHUP)
        chunks, received = [], 0
        while received < size:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not poller.poll(remaining * 1000):
                raise TimeoutError
            chunk = os.read(fd, size - received)
            if not chunk:
                raise _Gone()
            chunks.append(chunk)
            received += len(chunk)
        return b''.join(chunks)

    def close(self):
        self.process.kill()
        self.process.stdin.close()
        self.process.stdout.close()
        self.process.wait()


class RasterPool:
    def __init__(self):
        self._reset()

    def _reset(self):
        self._lock = threading.Lock()
        self._idle: list[_Worker] = []

    def read(self, source: str, x: int, y: int, z: int, timeout: float) -> tuple[int, bytes]:
        request = json.dumps([source, int(x), int(y), int(z)]).encode() + b'\n'
        deadline = time.monotonic() + timeout
        while True:
            with self._lock:
                worker = self._idle.pop() if self._idle else None
            reused = worker is not None
            worker = worker or _Worker()
            try:
                result = worker.read(request, deadline)
            except _Gone:
                worker.close()
                # Um processo reutilizado pode ter encerrado por ociosidade; um novo, não.
                if reused:
                    continue
                raise RasterReadError('Processo de leitura encerrado') from None
            except BaseException:
                # Prazo esgotado ou interrupção: a resposta pendente não pode ficar para
                # a próxima leitura.
                worker.close()
                raise
            self._release(worker)
            return result

    def _release(self, worker):
        if worker.reads < READS_PER_PROCESS:
            with self._lock:
                if len(self._idle) < IDLE_PROCESSES:
                    self._idle.append(worker)
                    return
        worker.close()


pool = RasterPool()
# Os processos ociosos pertencem a quem os abriu; um filho (Celery prefork) começa sem nenhum.
os.register_at_fork(after_in_child=pool._reset)
