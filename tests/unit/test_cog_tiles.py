import io
import re
import socket
import struct
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from types import SimpleNamespace

import fakeredis
import numpy as np
import pytest
import rasterio
import urllib3
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image
from rasterio.shutil import copy
from rasterio.warp import transform_bounds
from rio_tiler.constants import WEB_MERCATOR_TMS

from app.api import cache_presence
from app.modules.bdc import offline_tiles, selection_jobs
from app.modules.bdc.read_pool import read_pool
from app.modules.bdc.selection_jobs import OriginBusy
from app.modules.cog import router as cog
from app.modules.cog import directories, transport
from app.modules.cog.directories import check_directories
from app.modules.cog.tiles import ComposedTile, Renderer, tile_key
from app.modules.cog.transport import Headers, Origins, RemoteFile, SourceRefused, SourceUnavailable
from app.v2.gateway import SERVICE, Principal
from tests.test_bdc_offline_tiles import Storage

HOST = "https://acervo.exemplo.org"
Z = 13
X, Y, _ = WEB_MERCATOR_TMS.tile(-49.2, -16.6, Z)
CRS = "EPSG:32722"


def raster(path, value, crs=CRS, count=1, nodata=0, options=None):
    """Arquivo de 10 m que cobre a imagem pedida com folga, com blocos menores nos níveis reduzidos."""
    west, south, east, north = transform_bounds("EPSG:3857", crs, *WEB_MERCATOR_TMS.xy_bounds(X, Y, Z))
    side = 1400
    origin = rasterio.transform.from_origin((west + east) / 2 - side * 5, (south + north) / 2 + side * 5, 10, 10)
    rows, columns = np.indices((side, side))
    data = np.stack([value + band * 100 + rows // 8 + columns // 16 for band in range(count)]).astype("uint16")
    data[:, :300, :300] = nodata or 0
    plain = path.with_suffix(".plain")
    with rasterio.open(plain, "w", driver="GTiff", height=side, width=side, count=count, dtype="uint16", crs=crs,
                       transform=origin, nodata=nodata) as target:
        target.write(data)
    copy(plain, path, **(options or dict(driver="COG", COMPRESS="DEFLATE", BLOCKSIZE=512)))
    plain.unlink()
    return path


class Archive:
    """Armazenamento público que atende por intervalos, a partir de arquivos do disco."""

    def __init__(self, files):
        self.files = {f"{HOST}/{name}": path.read_bytes() for name, path in files.items()}
        self.requests, self.versions = [], {}
        self.status = self.active = self.peak = 0
        self.lock = threading.Lock()

    def request(self, method, url, headers, **options):
        assert options["redirect"] is False and "Authorization" not in headers
        with self.lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
        time.sleep(0.002)
        first, last = map(int, re.fullmatch(r"bytes=(\d+)-(\d+)", headers["Range"]).groups())
        with self.lock:
            self.active -= 1
            self.requests.append((url, first, last))
        body = self.files.get(url)
        if body is None or self.status:
            return urllib3.HTTPResponse(io.BytesIO(b"erro"), status=self.status or 404, preload_content=False)
        part = body[first:last + 1]
        return urllib3.HTTPResponse(io.BytesIO(part), status=206, preload_content=False, headers={
            "Content-Range": f"bytes {first}-{first + len(part) - 1}/{len(body)}",
            "ETag": self.versions.get(url, "v1")})


@pytest.fixture(scope="module")
def files(tmp_path_factory):
    root = tmp_path_factory.mktemp("acervo")
    return {
        "r.tif": raster(root / "r.tif", 300),
        "g.tif": raster(root / "g.tif", 500),
        "b.tif": raster(root / "b.tif", 700),
        "albers.tif": raster(root / "albers.tif", 300, crs="+proj=aea +lat_0=-12 +lon_0=-54 +lat_1=-2 +lat_2=-22 "
                                                           "+x_0=5000000 +y_0=10000000 +ellps=GRS80 +units=m"),
        "rgb.tif": raster(root / "rgb.tif", 300, count=3),
        "tiras.tif": raster(root / "tiras.tif", 300, options=dict(driver="GTiff", BLOCKYSIZE=1400)),
        "solto.tif": raster(root / "solto.tif", 300, crs=CRS),
        "texto.tif": _text(root / "texto.tif"),
        "vrt.tif": _text(root / "vrt.tif", '<VRTDataset rasterXSize="1" rasterYSize="1"></VRTDataset>'),
    }


def _text(path, content="<html>Página de erro</html>"):
    path.write_text(content)
    return path


@pytest.fixture
def archive(files, monkeypatch):
    # Os arquivos de teste cabem inteiros no começo que o serviço lê de uma vez.
    monkeypatch.setattr(transport, "HEADER_BYTES", 4096)
    monkeypatch.setattr(transport, "MIN_READ_BYTES", 1024)
    monkeypatch.setattr(transport, "MERGE_GAP_BYTES", 64)
    return Archive(files)


@pytest.fixture
def render(archive):
    return Renderer(Origins(archive)).render


def tile(*names, **change):
    names = names or ("r.tif", "g.tif", "b.tif")
    names = names * 3 if len(names) == 1 else names
    return ComposedTile(**{**dict(files=[f"{HOST}/{name}" for name in names], min=[0] * 3, max=[1000] * 3,
                                  z=Z, x=X, y=Y), **change})


def pixels(data):
    return np.asarray(Image.open(io.BytesIO(data))).astype(int)


def test_compoe_as_tres_bandas_na_posicao_certa(render, files):
    image = pixels(render(tile()))
    assert image.shape == (256, 256, 4) and (image[..., 3] == 255).all()
    bounds = WEB_MERCATOR_TMS.xy_bounds(X, Y, Z)
    for channel, name in enumerate(("r.tif", "g.tif", "b.tif")):
        with rasterio.open(files[name]) as source:
            for row, column in ((3, 5), (128, 128), (250, 40)):
                east = bounds.left + (column + .5) * (bounds.right - bounds.left) / 256
                north = bounds.top - (row + .5) * (bounds.top - bounds.bottom) / 256
                (px,), (py,) = rasterio.warp.transform("EPSG:3857", source.crs, [east], [north])
                value = int(next(source.sample([(px, py)]))[0])
                assert abs(image[row, column, channel] - value * 255 / 1000) <= 1


def test_le_cada_arquivo_em_poucos_pedidos_e_reaproveita_o_comeco(render, archive):
    render(tile())
    first = len(archive.requests)
    assert first <= 9 and archive.peak > 1
    render(tile(x=X + 1))
    assert not any(start == 0 for _, start, _ in archive.requests[first:])


def test_desconta_o_acrescimo_e_aplica_o_realce_de_cada_canal(render):
    plain = pixels(render(tile()))
    shifted = pixels(render(tile(offset=100, min=[-100] * 3, max=[900] * 3)))
    assert np.abs(plain - shifted).max() <= 1
    brighter = pixels(render(tile(gamma=2)))
    assert (brighter[..., :3] >= plain[..., :3]).all() and brighter[..., 0].mean() > plain[..., 0].mean()


def test_indice_usa_a_escala_de_cores_e_a_reflectancia_zero(render, archive):
    options = dict(index="NDVI", min=[-.2] * 3, max=[.9] * 3)
    image = pixels(render(tile("b.tif", "r.tif", "r.tif", **options)))
    assert (image[..., 1] > image[..., 2]).all()
    assert not any("g.tif" in url for url, _, _ in archive.requests)
    # Sem reflectância positiva nas duas bandas, o índice não tem significado.
    assert not pixels(render(tile("b.tif", "r.tif", "r.tif", bias=5000, **options)))[..., 3].any()


def test_arquivo_com_as_tres_bandas(render, archive):
    image = pixels(render(tile("rgb.tif", rgb=True)))
    assert (image[..., 1] - image[..., 0]).mean() == pytest.approx(25.5, abs=1)
    assert len({url for url, _, _ in archive.requests}) == 1


def test_projecao_sem_codigo_conhecido(render):
    assert (pixels(render(tile("albers.tif")))[..., 3] == 255).all()


def test_sem_dado_fica_transparente(render):
    assert not pixels(render(tile(x=X + 40)))[..., 3].any()
    masked = pixels(render(tile(nodata=450)))
    assert 0 < (masked[..., 3] == 0).sum() < 256 * 256


@pytest.mark.parametrize("name", ["texto.tif", "vrt.tif", "ausente.tif"])
def test_recusa_o_que_nao_e_geotiff(render, name):
    with pytest.raises(SourceRefused):
        render(tile(name))


def test_as_leituras_simultaneas_nao_se_misturam(render):
    expected = {name: render(tile(name)) for name in ("r.tif", "g.tif", "b.tif", "albers.tif")}
    with ThreadPoolExecutor(12) as pool:
        for name, found in [(name, pool.submit(render, tile(name))) for name in [*expected] * 8]:
            assert found.result() == expected[name]


def test_arquivo_trocado_no_meio_e_lido_de_novo(archive):
    renderer = Renderer(Origins(archive))
    before = renderer.render(tile("r.tif"))
    archive.files[f"{HOST}/r.tif"] = archive.files[f"{HOST}/g.tif"]
    archive.versions[f"{HOST}/r.tif"] = "v2"
    assert renderer.render(tile("r.tif")) == renderer.render(tile("g.tif")) != before


@pytest.mark.parametrize("status,error", [(403, SourceRefused), (302, SourceRefused), (200, SourceRefused),
                                          (500, SourceUnavailable), (429, OriginBusy), (503, OriginBusy)])
def test_traduz_a_recusa_da_origem(render, archive, status, error):
    archive.status = status
    with pytest.raises(error):
        render(tile())
    archive.status = 0
    assert pixels(render(tile()))[..., 3].all()


def test_limita_o_que_se_le_de_um_arquivo(archive, monkeypatch):
    monkeypatch.setattr(transport, "MAX_FILE_BYTES", 1000)
    with pytest.raises(SourceRefused):
        Renderer(Origins(archive)).render(tile())


def directories_of(*entries, big=False, last=0):
    """Diretórios TIFF encadeados, com as etiquetas dadas; ``last`` é o próximo do último."""
    head = struct.pack("<2sHHHQ", b"II", 43, 8, 0, 16) if big else struct.pack("<2sHI", b"II", 42, 8)
    sizes = [16 + 20 * len(tags) if big else 6 + 12 * len(tags) for tags in entries]
    body, at = b"", len(head)
    for size, tags in zip(sizes, entries):
        at += size
        following = last if tags is entries[-1] else at
        body += struct.pack("<Q" if big else "<H", len(tags))
        body += b"".join(struct.pack("<HHQQ" if big else "<HHII", tag, 4, 1, value) for tag, value in tags.items())
        body += struct.pack("<Q" if big else "<I", following)
    return io.BytesIO(head + body)


BLOCK = {256: 1000, 257: 1000, 258: 16, 277: 1, 322: 512, 323: 512}
MASK = {254: 4, 256: 65000, 257: 65000, 258: 1, 277: 1, 322: 65000, 323: 65000}


@pytest.mark.parametrize("big", [False, True])
def test_confere_os_blocos_de_todos_os_niveis_e_mascaras(big):
    check_directories(directories_of(BLOCK, {**BLOCK, 322: 256, 323: 256}, big=big))
    for unsafe in (MASK, {**BLOCK, 322: 60000, 323: 60000}, {**BLOCK, 277: 1000}, {256: 60000, 257: 60000, 258: 8}):
        with pytest.raises(SourceRefused):
            check_directories(directories_of(BLOCK, unsafe, big=big))
    # Bandas em blocos separados: abrir um não traz os demais.
    check_directories(directories_of({**BLOCK, 277: 1000, 284: 2}, big=big))


def test_recusa_diretorios_em_circulo_ou_cortados():
    with pytest.raises(SourceRefused):
        check_directories(directories_of(BLOCK, last=8))
    with pytest.raises(SourceRefused):
        check_directories(io.BytesIO(directories_of(BLOCK).getvalue()[:40]))


def test_bloco_grande_so_no_nivel_reduzido_nao_e_lido(tmp_path, archive, monkeypatch):
    with rasterio.Env(GDAL_TIFF_OVR_BLOCKSIZE=1024):
        path = raster(tmp_path / "nivel.tif", 300, options=dict(driver="GTiff", TILED="YES", BLOCKXSIZE=256,
                                                               BLOCKYSIZE=256))
        with rasterio.open(path, "r+") as target:
            target.build_overviews([2, 4])
    archive.files[f"{HOST}/nivel.tif"] = path.read_bytes()
    assert Renderer(Origins(archive)).render(tile("nivel.tif"))
    monkeypatch.setattr(directories, "MAX_BLOCK_BYTES", 1024 * 1024)
    with pytest.raises(SourceRefused):
        Renderer(Origins(archive)).render(tile("nivel.tif"))


class Dripping(io.BytesIO):
    """Corpo que chega aos poucos, sem nunca passar do prazo entre um recebimento e outro."""

    def read1(self, size=-1):
        time.sleep(0.01)
        return super().read1(1)


def test_a_leitura_tem_prazo_total(monkeypatch):
    class Slow:
        def request(self, method, url, headers, **options):
            return urllib3.HTTPResponse(Dripping(b"x" * 1000), status=206, preload_content=False,
                                        headers={"Content-Range": "bytes 0-999/1000"})

    monkeypatch.setattr(transport, "FILE_SECONDS", 0.1)
    started = time.monotonic()
    with ThreadPoolExecutor(1) as pool, pytest.raises(SourceUnavailable):
        RemoteFile(f"{HOST}/r.tif", Origins(Slow()), Headers(), pool)
    assert time.monotonic() - started < 1


def test_o_cabecalho_da_resposta_tem_prazo_total(monkeypatch):
    monkeypatch.setattr(transport, "ANSWER_SECONDS", 0.2)
    ours, theirs = socket.socketpair()
    stop = threading.Event()

    def drip():
        try:
            theirs.sendall(b"HTTP/1.1 200 OK\r\nX-Longo: ")
            while not stop.wait(0.02):
                theirs.sendall(b"x")
        except OSError:
            pass

    connection = transport.PublicConnection("acervo.exemplo.org")
    connection.sock = ours
    with ThreadPoolExecutor(1) as pool:
        pool.submit(drip)
        try:
            connection.request("GET", "/")
            started = time.monotonic()
            with pytest.raises(urllib3.exceptions.ReadTimeoutError):
                connection.getresponse()
            assert time.monotonic() - started < 2
        finally:
            stop.set()
            ours.close()
            theirs.close()


def test_recusa_de_uma_autorizacao_nao_vale_para_quem_espera(archive):
    headers, entered, answer = Headers(), threading.Event(), threading.Event()

    def refused():
        entered.set()
        answer.wait(5)
        raise SourceRefused("A origem respondeu HTTP 403")

    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(headers.get, "a", refused)
        entered.wait(5)
        second = pool.submit(headers.get, "a", lambda: "começo")
        time.sleep(0.05)
        answer.set()
        assert second.result(5) == "começo"
        with pytest.raises(SourceRefused):
            first.result(5)


def test_a_falha_de_um_arquivo_espera_as_leituras_em_curso(archive):
    del archive.files[f"{HOST}/r.tif"]
    original = archive.request

    def slow(method, url, headers, **options):
        if not url.endswith("r.tif"):
            time.sleep(0.05)
        return original(method, url, headers, **options)

    archive.request = slow
    meter = transport.Meter()
    with pytest.raises(SourceRefused):
        Renderer(Origins(archive)).render(tile(), meter=meter)
    received = meter.bytes
    time.sleep(0.3)
    assert received > 0 and meter.bytes == received and archive.active == 0


def test_as_leituras_de_uma_origem_respeitam_as_vagas(archive, monkeypatch):
    monkeypatch.setattr(transport, "OTHER_CONNECTIONS", 2)
    render = Renderer(Origins(archive)).render
    with ThreadPoolExecutor(6) as pool:
        list(pool.map(render, [tile(x=X + at) for at in range(-1, 2)] * 2))
    assert archive.peak == 2


def test_no_inpe_uma_leitura_por_vez_sob_a_vaga_comum(archive, monkeypatch):
    leases = []

    class Store:
        @contextmanager
        def origin_admission(self, *, background):
            leases.append(background)
            yield None

    @contextmanager
    def store():
        yield Store()

    monkeypatch.setattr(selection_jobs, "selection_store", store)
    archive.files = {url.replace("acervo.exemplo.org", "data.inpe.br"): body for url, body in archive.files.items()}
    wanted = ComposedTile(**{**tile().model_dump(), "files": [f"https://data.inpe.br/{name}.tif" for name in "rgb"]})
    Renderer(Origins(archive)).render(wanted, background=True)
    assert leases == [True] and archive.peak == 1


@pytest.mark.parametrize("url", [
    "http://acervo.org/a.tif", "https://u:s@acervo.org/a.tif", "https://acervo.org:8443/a.tif", "file:///etc/passwd",
    "https:///a.tif", "https://acervo.org/a.tif#x", "https://acervo.org/a b.tif", "https://acervo.org:x/a.tif",
    "/vsicurl/https://acervo.org/a.tif", "https://acervo.org/" + "a" * 2100,
])
def test_recusa_enderecos_que_nao_sao_de_arquivo_publico(url):
    with pytest.raises(ValueError):
        ComposedTile(**{**tile().model_dump(), "files": [url] * 3})


@pytest.mark.parametrize("address", ["127.0.0.1", "10.0.0.8", "169.254.169.254", "192.168.1.4", "::1", "fd00::1",
                                     "::ffff:10.0.0.8", "100.64.0.1", "0.0.0.0", "224.0.0.1"])
def test_nao_conecta_a_rede_interna_mesmo_por_nome_publico(address, monkeypatch):
    connected = []
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **options: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("52.1.1.1", 443)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 443))])
    monkeypatch.setattr(socket, "create_connection", lambda *args, **options: connected.append(args))
    with pytest.raises(SourceRefused):
        Origins().read(f"{HOST}/r.tif", 0, 10)
    assert not connected


def test_conecta_ao_endereco_conferido_e_nao_ao_nome(monkeypatch):
    connected = []

    def connect(address, timeout=None):
        connected.append(address)
        raise OSError("sem rota")

    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **options: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("52.1.1.1", 443))])
    monkeypatch.setattr(socket, "create_connection", connect)
    with pytest.raises(SourceUnavailable):
        Origins().read(f"{HOST}/r.tif", 0, 10)
    assert connected == [("52.1.1.1", 443)]


def test_o_comeco_do_arquivo_tem_validade_e_quantidade(archive):
    now = [0]
    headers = Headers(entries=1, ttl=60, clock=lambda: now[0])
    origins = Origins(archive)
    with ThreadPoolExecutor(1) as pool:
        def opened(name):
            RemoteFile(f"{HOST}/{name}", origins, headers, pool)
            return len(archive.requests)
        assert [opened("r.tif"), opened("r.tif")] == [1, 1]
        now[0] = 61
        assert opened("r.tif") == 2
        assert [opened("g.tif"), opened("r.tif")] == [3, 4]


@pytest.fixture
def service(archive, tmp_path, monkeypatch):
    cache = offline_tiles.SyncTileCache()
    cache.redis, cache.s3 = fakeredis.FakeRedis(), Storage(tmp_path)

    @contextmanager
    def factory():
        yield cache

    renderer = Renderer(Origins(archive))
    monkeypatch.setattr(offline_tiles, "SyncTileCache", factory)
    monkeypatch.setattr(cache_presence, "read_pool", read_pool)
    monkeypatch.setattr(cog, "renderer", lambda: renderer)
    app = FastAPI()
    app.include_router(cog.router, prefix="/api/cog")
    app.include_router(cache_presence.router, prefix="/api/cache")

    @app.middleware("http")
    async def gateway(request, call_next):
        if caller := request.headers.get("x-test-caller"):
            request.scope.setdefault("state", {})["principal"] = Principal(
                "tvi-api", caller, caller == "admin", caller == "service")
        return await call_next(request)

    with TestClient(app) as client:
        client.storage = cache.s3

        def ask(wanted=None, caller="service", refresh=False, **extra):
            headers = {"X-Test-Caller": caller} if caller else {}
            body = {**(wanted or tile()).model_dump(), **extra}
            return client.post("/api/cog/tile", json=body,
                               headers={**headers, **({"X-Tile-Refresh": "1"} if refresh else {})})
        client.ask = ask
        yield client


def test_guarda_a_imagem_e_a_serve_sem_voltar_a_origem(service, archive):
    assert service.ask(stored=True).status_code == 204
    first = service.ask(background=True)
    assert (first.status_code, first.headers["x-cache"], first.headers["x-shared-cache"]) == (200, "MISS", "STORED")
    requests = len(archive.requests)
    for extra in ({}, {"stored": True}):
        again = service.ask(**extra)
        assert (again.content, again.headers["x-cache"]) == (first.content, "HIT")
    assert len(archive.requests) == requests
    renewed = service.ask(refresh=True)
    assert renewed.headers["x-tile-refreshed"] == "1" and service.storage.uploads == 2


def test_so_a_conta_de_servico(service):
    assert [service.ask(caller=caller).status_code for caller in (None, "user", "admin")] == [404, 403, 403]
    assert SERVICE["POST"].fullmatch("cog/tile")


def test_cena_sem_dado_na_area_nao_e_guardada(service):
    response = service.ask(tile(x=X + 40))
    assert response.headers["x-tile-status"] == "no_data" and service.storage.uploads == 0


@pytest.mark.parametrize("name,status", [("texto.tif", 422), ("ausente.tif", 422)])
def test_arquivo_sem_leitura(service, name, status):
    assert service.ask(tile(name)).status_code == status


@pytest.mark.parametrize("status,expected", [(500, 502), (503, 503)])
def test_origem_fora_do_ar_nao_guarda_nada(service, archive, status, expected):
    archive.status = status
    response = service.ask()
    assert response.status_code == expected and service.storage.uploads == 0
    assert "exemplo" not in response.text


@pytest.mark.parametrize("change", [
    {"min": [5, 5, 5], "max": [5, 9, 9]}, {"z": 25}, {"z": 7}, {"gamma": 0}, {"files": [f"{HOST}/r.tif"]},
    {"index": "EVI"}, {"outro": 1}, {"max": [1, 2]},
])
def test_recusa_pedido_invalido(service, archive, change):
    assert service.ask(**change).status_code == 422
    assert archive.requests == []


def test_presenca_usa_a_mesma_chave(service):
    def presence(**item):
        body = {"items": [{"id": "a", "path": "cog/tile", **item}]}
        response = service.post("/api/cache/presence", json=body, headers={"X-Test-Caller": "service"})
        return response.json()["items"][0]["state"]

    wanted = tile().model_dump()
    assert presence(tile=wanted) == "absent"
    service.ask()
    assert presence(tile=wanted) == "present"
    assert presence(tile={**wanted, "gamma": 1.5}) == "absent"
    assert presence(tile={**wanted, "z": 40}) == "unsupported"
    assert presence(tile=wanted, path="cog/outra") == "unsupported"


def test_a_chave_muda_com_tudo_que_muda_a_imagem():
    changes = [{}, {"gamma": 1.1}, {"offset": 1}, {"bias": 1}, {"nodata": 0}, {"index": "NDVI"}, {"rgb": True},
               {"x": X + 1}, {"min": [1, 0, 0]}, {"max": [900] * 3}]
    assert len({tile_key(tile(**change)) for change in changes}) == len(changes)
    assert tile_key(tile()) == tile_key(cog.TileRequest(**tile().model_dump(), background=True).composed())


def test_o_preparo_deixa_vagas_para_quem_inspeciona():
    admission = cog.Admission(2, wait=0.01)
    with admission.enter(background=True):
        with pytest.raises(OriginBusy):
            with admission.enter(background=True):
                pass
        with admission.enter(background=False):
            with pytest.raises(OriginBusy):
                with admission.enter(background=False):
                    pass
    with admission.enter(background=True):
        pass


def signed(signature, *names):
    return [f"{HOST}/{name}?sig={signature}" for name in names or ("r.tif", "g.tif", "b.tif")]


def test_le_com_a_assinatura_e_guarda_pelo_endereco_original(service, archive):
    archive.files = {f"{url}?sig=1": data for url, data in archive.files.items()}
    first = service.ask(signed=signed(1))
    assert first.status_code == 200 and first.headers["x-cache"] == "MISS"
    read = sum(last - first + 1 for _, first, last in archive.requests)
    assert 0 < int(first.headers["x-source-bytes"]) <= read
    archive.files.clear()
    for extra in ({"signed": signed(2)}, {}, {"stored": True}):
        found = service.ask(**extra)
        assert found.content == first.content and found.headers["x-cache"] == "HIT"
        assert found.headers["x-source-bytes"] == "0"


def test_o_comeco_do_arquivo_serve_a_outra_assinatura(service, archive):
    originals = archive.files
    archive.files = {f"{url}?sig={at}": data for url, data in originals.items() for at in (1, 2)}
    service.ask(signed=signed(1))
    archive.requests.clear()
    assert service.ask(tile(x=X + 1), signed=signed(2)).status_code == 200
    assert archive.requests and all("sig=2" in url and first > 0 for url, first, _ in archive.requests)


def test_a_falha_informa_o_que_ja_foi_lido_e_nao_mostra_a_assinatura(service, archive, monkeypatch):
    archive.files = {f"{url}?sig=segredo": data for url, data in archive.files.items()}
    archive.files.pop(f"{HOST}/b.tif?sig=segredo")
    messages = []
    monkeypatch.setattr(cog.logger, "warning", lambda *args: messages.append(str(args)))
    refused = service.ask(signed=signed("segredo"))
    assert refused.status_code == 422 and int(refused.headers["x-source-bytes"]) > 0
    assert "segredo" not in refused.text + "".join(messages)


def test_a_composicao_que_quebra_informa_o_que_ja_foi_lido(service, archive, monkeypatch):
    archive.files = {f"{url}?sig=segredo": data for url, data in archive.files.items()}
    render, address = cog.renderer().render, signed("segredo")[0]

    def broken(*args):
        render(*args)
        raise ValueError(f"defeito em {address}")

    messages = []
    sink = cog.logger.add(messages.append, diagnose=True)
    monkeypatch.setattr(cog, "renderer", lambda: SimpleNamespace(render=broken))
    try:
        failed = service.ask(signed=signed("segredo"))
    finally:
        cog.logger.remove(sink)
    assert failed.status_code == 500 and int(failed.headers["x-source-bytes"]) > 0
    assert "defeito" not in failed.text
    assert "defeito" in "".join(messages) and "segredo" not in "".join(messages)


@pytest.mark.parametrize("change", [
    [f"{HOST}/r.tif?sig=1"] * 3,
    [f"https://outro.exemplo.org/{name}.tif?sig=1" for name in "rgb"],
    [f"{HOST}/{name}.tif?sig=1" for name in "rg"],
    [f"{HOST}/{name}.tif?sig={'x' * 9000}" for name in "rgb"],
])
def test_recusa_assinatura_de_outro_arquivo(service, archive, change):
    refused = service.ask(signed=change)
    assert refused.status_code == 422 and refused.json()["detail"][0]["loc"]
    assert "sig=" not in refused.text
    assert not archive.requests


def test_o_formato_pedido_nao_muda_a_chave_e_o_tipo_acompanha_a_imagem(service, archive, monkeypatch):
    noise = np.random.default_rng(5).normal(0, 6, (256, 256, 3))
    rgba = np.dstack([(120 + noise).astype("uint8"), np.full((256, 256), 255, "uint8")])
    monkeypatch.setattr("app.modules.cog.tiles.visualize", lambda *args, **options: rgba)
    first = service.ask(format="jpeg")
    assert (first.status_code, first.headers["content-type"]) == (200, "image/jpeg")
    assert first.headers["x-shared-cache"] == "STORED" and "x-tile-status" not in first.headers
    requests = len(archive.requests)
    for extra in ({}, {"stored": True}, {"format": "jpeg"}):
        again = service.ask(**extra)
        assert (again.content, again.headers["content-type"]) == (first.content, "image/jpeg")
    assert len(archive.requests) == requests
    renewed = service.ask(refresh=True)
    assert renewed.headers["content-type"] == "image/png" and len(service.storage.metadata) == 1
    assert service.ask(tile(index="NDVI", x=X + 1), format="jpeg").headers["content-type"] == "image/png"
    assert service.ask(format="webp").status_code == 422
