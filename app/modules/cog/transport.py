"""Leitura por intervalos de arquivos em acervos públicos, sem seguir redirecionamentos."""
from __future__ import annotations

import ipaddress
import math
import re
import socket
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable, Iterator, Sequence
from concurrent.futures import FIRST_EXCEPTION, Future, ThreadPoolExecutor, wait
from contextlib import contextmanager
from dataclasses import dataclass
from urllib.parse import urlsplit

import urllib3
from urllib3.connection import HTTPSConnection
from urllib3.connectionpool import HTTPSConnectionPool

from app.modules.bdc.selection_jobs import OriginBusy

INPE = "data.inpe.br"
INPE_CONNECTIONS = 1
STORAGE_CONNECTIONS = 24
OTHER_CONNECTIONS = 8
STORAGE = (".amazonaws.com", ".blob.core.windows.net", "storage.googleapis.com")
WAIT_SECONDS = 20
TIMEOUT = urllib3.Timeout(connect=5, read=20)
# O prazo acima recomeça a cada recebimento: sozinho, deixaria uma origem lenta prender a vaga sem fim.
ANSWER_SECONDS = 25
FILE_SECONDS = 60
MAX_URL_LENGTH = 2048
# A autorização temporária da AWS acrescenta de um a três mil caracteres ao endereço.
MAX_SIGNED_LENGTH = 8192


class SourceRefused(ValueError):
    """O arquivo não pode ser lido, e repetir o pedido daria no mesmo."""


class SourceUnavailable(RuntimeError):
    """A origem não respondeu como devia desta vez."""


class SourceChanged(SourceUnavailable):
    """O arquivo mudou entre uma leitura e outra."""


def public_address(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return ip.is_global and not ip.is_multicast


class PublicConnection(HTTPSConnection):
    def _new_conn(self) -> socket.socket:
        # Conferir o nome antes deixaria uma segunda resolução, feita na conexão, levar a outro endereço.
        try:
            found = socket.getaddrinfo(self._dns_host, self.port, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise urllib3.exceptions.NewConnectionError(self, "Nome não resolvido") from exc
        addresses = list(dict.fromkeys(entry[4][0] for entry in found))
        if not addresses or not all(public_address(address) for address in addresses):
            raise SourceRefused("Endereço de origem não permitido")
        failure = None
        for address in addresses:
            try:
                connection = socket.create_connection((address, self.port), self.timeout)
            except OSError as exc:
                failure = exc
            else:
                connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                return connection
        raise urllib3.exceptions.NewConnectionError(self, "Origem sem conexão") from failure


    def getresponse(self):
        late = threading.Event()
        timer = threading.Timer(ANSWER_SECONDS, _interrupt, (self.sock, late))
        timer.daemon = True
        timer.start()
        try:
            response = super().getresponse()
        finally:
            timer.cancel()
        # O cabeçalho interrompido no meio seria entregue como se estivesse completo.
        if late.is_set():
            response.close()
            raise urllib3.exceptions.ReadTimeoutError(None, self.host, "A origem demorou demais")
        return response


def _interrupt(connected: socket.socket, late: threading.Event) -> None:
    late.set()
    try:
        connected.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


class PublicPool(HTTPSConnectionPool):
    ConnectionCls = PublicConnection


def _pools() -> urllib3.PoolManager:
    pools = urllib3.PoolManager(num_pools=32, maxsize=STORAGE_CONNECTIONS, retries=False, timeout=TIMEOUT)
    pools.pool_classes_by_scheme = {"https": PublicPool}
    return pools


def validate_url(url: str, limit: int = MAX_URL_LENGTH) -> str:
    """Devolve o servidor da URL, que precisa ser HTTPS, sem credenciais nem porta própria."""
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError as exc:
        raise SourceRefused("Endereço de arquivo inválido") from exc
    if (
        len(url) > limit or parsed.scheme != "https" or not parsed.hostname
        or parsed.username is not None or parsed.password is not None
        or port not in (None, 443) or parsed.fragment or re.search(r"[\s\\]", url)
    ):
        raise SourceRefused("Endereço de arquivo inválido")
    return parsed.hostname.lower()


def connections_for(host: str) -> int:
    if host == INPE:
        return INPE_CONNECTIONS
    return STORAGE_CONNECTIONS if host.endswith(STORAGE) else OTHER_CONNECTIONS


@dataclass(frozen=True, slots=True)
class Slice:
    body: bytes
    total: int
    version: str


class Origins:
    """Conexões com os acervos e as vagas de leitura de cada um, comuns a todo o processo."""

    def __init__(self, pools: urllib3.PoolManager | None = None) -> None:
        self._http = pools or _pools()
        self._slots: dict[str, threading.BoundedSemaphore] = {}
        self._lock = threading.Lock()

    def _slot(self, host: str) -> threading.BoundedSemaphore:
        with self._lock:
            return self._slots.setdefault(host, threading.BoundedSemaphore(connections_for(host)))

    def read(self, url: str, start: int, end: int, until: float = math.inf) -> Slice:
        """Bytes de ``start`` a ``end``, inclusive, até o instante ``until``; o fim do arquivo encurta a resposta."""
        slot = self._slot(validate_url(url, MAX_SIGNED_LENGTH))
        if not slot.acquire(timeout=WAIT_SECONDS):
            raise OriginBusy("Leituras em andamento na origem")
        try:
            return self._read(url, start, end, until)
        except urllib3.exceptions.HTTPError as exc:
            raise SourceUnavailable("A origem não respondeu") from exc
        finally:
            slot.release()

    def _read(self, url: str, start: int, end: int, until: float) -> Slice:
        if time.monotonic() > until:
            raise SourceUnavailable("A origem demorou demais")
        response = self._http.request(
            "GET", url, redirect=False, preload_content=False, decode_content=False,
            headers={"Range": f"bytes={start}-{end}", "Accept-Encoding": "identity", "User-Agent": "tiles"},
        )
        whole = False
        try:
            if response.status in (429, 503):
                raise OriginBusy("A origem pediu para aguardar")
            if response.status >= 500:
                raise SourceUnavailable(f"A origem respondeu HTTP {response.status}")
            if response.status != 206:
                raise SourceRefused(f"A origem respondeu HTTP {response.status}")
            described = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", response.headers.get("Content-Range", ""))
            if described is None:
                raise SourceRefused("A origem não informa o trecho enviado")
            first, last, total = map(int, described.groups())
            if first != start or last != min(end, total - 1):
                raise SourceUnavailable("A origem enviou outro trecho")
            size = last - first + 1
            body = bytearray()
            while len(body) <= size and (part := response.read1(size + 1 - len(body))):
                body += part
                if time.monotonic() > until:
                    raise SourceUnavailable("A origem demorou demais")
            if len(body) != size:
                raise SourceUnavailable("A origem enviou um trecho incompleto")
            whole = True
            return Slice(bytes(body), total, response.headers.get("ETag") or response.headers.get("Last-Modified") or "")
        finally:
            if whole:
                response.release_conn()
            else:
                # O resto do corpo não foi lido: a conexão não serve para outro pedido.
                response.close()


HEADER_BYTES = 64 * 1024
MIN_READ_BYTES = 32 * 1024
MERGE_GAP_BYTES = 16 * 1024
MAX_FILE_BYTES = 48 * 1024 * 1024


class Headers:
    """Começo dos arquivos abertos há pouco: as imagens vizinhas da mesma cena partem dele."""

    def __init__(self, entries: int = 512, ttl: float = 3600, clock: Callable[[], float] = time.monotonic) -> None:
        self._entries, self._ttl, self._clock = entries, ttl, clock
        self._found: OrderedDict[str, tuple[float, Future]] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, url: str, load: Callable[[], Slice]) -> Slice:
        with self._lock:
            entry = self._found.get(url)
            mine = entry is None or entry[0] <= self._clock()
            if mine:
                entry = self._found[url] = (self._clock() + self._ttl, Future())
                self._found.move_to_end(url)
                while len(self._found) > self._entries:
                    self._found.popitem(last=False)
        pending = entry[1]
        if mine:
            try:
                pending.set_result(load())
            except BaseException as exc:
                self._forget(url, pending)
                pending.set_exception(exc)
                raise
        try:
            return pending.result(timeout=FILE_SECONDS)
        except SourceRefused:
            # A recusa pode ser da autorização de quem leu primeiro, e cada pedido traz a sua.
            return load()
        except TimeoutError as exc:
            raise SourceUnavailable("A origem demorou demais") from exc

    def _forget(self, url: str, pending: Future) -> None:
        with self._lock:
            if (entry := self._found.get(url)) and entry[1] is pending:
                del self._found[url]

    def discard(self, url: str) -> None:
        with self._lock:
            self._found.pop(url, None)


def gather(pool: ThreadPoolExecutor, work: Callable, items: Iterable) -> list:
    """Resultados na ordem dos itens; na falha de um, espera os que já começaram e desiste dos demais."""
    pending = [pool.submit(work, item) for item in items]
    wait(pending, return_when=FIRST_EXCEPTION)
    started = [task for task in pending if not task.cancel()]
    wait(started)
    for task in started:
        task.result()
    return [task.result() for task in pending]


class Meter:
    """Bytes recebidos da origem para compor uma imagem: é o que um acervo pago cobra."""

    def __init__(self) -> None:
        self.bytes = 0
        self._lock = threading.Lock()

    def add(self, size: int) -> None:
        with self._lock:
            self.bytes += size


class RemoteFile:
    """
    Arquivo remoto para o GDAL, que o lê em sequência; ``fetch`` traz antes, em paralelo, o que ele pedirá.

    ``address`` é o endereço com autorização de leitura, quando o acervo a exige; ``url`` identifica o arquivo.
    """

    def __init__(self, url: str, origins: Origins, headers: Headers, ranges: ThreadPoolExecutor,
                 address: str | None = None, meter: Meter | None = None) -> None:
        self.url, self._origins, self._ranges = url, origins, ranges
        self._address, self._meter = address or url, meter or Meter()
        self._until = time.monotonic() + FILE_SECONDS
        header = headers.get(url, lambda: self._receive(0, HEADER_BYTES - 1))
        self.size, self._version = header.total, header.version
        self._parts: list[tuple[int, bytes]] = [(0, header.body)]
        self._received = 0
        self._position = 0
        self.failure: Exception | None = None

    def _held(self, start: int, size: int) -> bytes | None:
        for first, body in self._parts:
            if first <= start and start + size <= first + len(body):
                return body[start - first:start - first + size]
        return None

    def _receive(self, start: int, end: int) -> Slice:
        found = self._origins.read(self._address, start, end, self._until)
        self._meter.add(len(found.body))
        return found

    def _load(self, start: int, end: int) -> tuple[int, bytes]:
        found = self._receive(start, end)
        if (found.total, found.version) != (self.size, self._version):
            raise SourceChanged("O arquivo mudou durante a leitura")
        return start, found.body

    def _reserve(self, size: int) -> None:
        self._received += size
        if self._received > MAX_FILE_BYTES:
            raise SourceRefused("Leitura acima do limite por arquivo")

    def fetch(self, blocks: Sequence[tuple[int, int]]) -> None:
        """Traz os blocos ``(início, tamanho)`` que faltam, juntando os vizinhos."""
        merged: list[list[int]] = []
        for start, size in sorted(set(blocks)):
            if size <= 0 or start < 0 or start + size > self.size or self._held(start, size) is not None:
                continue
            if merged and start - merged[-1][1] <= MERGE_GAP_BYTES:
                merged[-1][1] = max(merged[-1][1], start + size)
            else:
                merged.append([start, start + size])
        for start, end in merged:
            self._reserve(end - start)
        self._parts.extend(gather(self._ranges, lambda part: self._load(part[0], part[1] - 1), merged))

    def read(self, size: int = -1) -> bytes:
        start = self._position
        size = max(0, self.size - start if size < 0 else min(size, self.size - start))
        if size == 0:
            return b""
        body = self._held(start, size)
        if body is None:
            end = min(self.size, start + max(size, MIN_READ_BYTES))
            try:
                self._reserve(end - start)
                self._parts.append(self._load(start, end - 1))
            except Exception as exc:
                # O GDAL troca qualquer exceção por um erro genérico de leitura.
                self.failure = exc
                raise
            body = self._parts[-1][1][:size]
        self._position = start + size
        return body

    def seek(self, offset: int, whence: int = 0) -> int:
        self._position = offset + {0: 0, 1: self._position, 2: self.size}[whence]
        return self._position

    def tell(self) -> int:
        return self._position

    def close(self) -> None:
        pass

    def __enter__(self) -> "RemoteFile":
        return self

    def __exit__(self, *_: object) -> None:
        pass


@contextmanager
def origin_lease(urls: Sequence[str], background: bool) -> Iterator[int]:
    """Quantos arquivos ler ao mesmo tempo. No INPE, a vaga é a mesma de todas as réplicas do serviço."""
    if INPE not in map(validate_url, urls):
        yield 3
        return
    from app.modules.bdc.selection_jobs import selection_store

    with selection_store() as store, store.origin_admission(background=background):
        yield 1
