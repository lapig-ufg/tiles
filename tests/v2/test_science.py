import os
import hashlib
import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from threading import Thread
from urllib.parse import quote, urlsplit

import httpx
import numpy as np
import pytest
from fastapi import HTTPException
from PIL import Image
from rasterio.io import MemoryFile
from rasterio.transform import from_bounds

from app.modules.bdc.service import BdcService, encode_image
from app.v2 import references
from app.v2.artifact_store import ArtifactStore
from app.v2.bdc_science import BdcScience, Remote
from app.v2.coverage import center
from app.v2.science_routes import resolution_key
from test_artifact_store import lose_notification, storage
from test_auth import bearer, token
from test_manifests import api, keys, make_page, mongo, provider, projection, settings


@contextmanager
def server(handler):
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as httpd:
        thread = Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            yield "http://127.0.0.1:" + str(httpd.server_port)
        finally:
            httpd.shutdown()
            thread.join()


@pytest.fixture
def origin():
    names = {
        "red": 13000,
        "green": 11000,
        "blue": 9000,
        "nir08": 14000,
        "swir16": 13500,
        "qa_pixel": 64,
        "cloud": 8,
        "scl": 4,
    }
    files = {}
    extent = 40075016.68557849 / 1024
    for name, value in names.items():
        with MemoryFile() as mem:
            with mem.open(
                driver="GTiff",
                width=512,
                height=512,
                count=1,
                dtype="uint16",
                crs="EPSG:3857",
                transform=from_bounds(0, -extent, extent, 0, 512, 512),
                tiled=True,
                compress="deflate",
            ) as ds:
                ds.write(np.full((512, 512), value, dtype="uint16"), 1)
            files[name] = mem.read()
    tags = {k: '"' + hashlib.sha256(v).hexdigest() + '"' for k, v in files.items()}
    assets = {
        k: {"type": "image/tiff", "href": "https://data.inpe.br/assets/" + k} for k in names if k != "cloud"
    }
    features = [
        {"id": "locally-clear", "assets": assets, "properties": {"eo:cloud_cover": 90, "datetime": "2024-01-10T13:20:00Z"}},
        {
            "id": "globally-clear",
            "assets": {
                **assets,
                "qa_pixel": dict(assets["qa_pixel"], href="https://data.inpe.br/assets/cloud"),
            },
            "properties": {"eo:cloud_cover": 0},
        },
    ]
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_HEAD(self):
            self.serve()

        def do_GET(self):
            self.serve()

        def serve(self):
            path = urlsplit(self.path).path
            requests.append((path, self.command, self.headers.get("If-Match")))
            if path.endswith("/search"):
                blob = json.dumps({"features": features, "numberMatched": len(features)}).encode()
                self.send_response(200)
            else:
                name = path.split("/")[-1]
                blob = files[name]
                total = len(blob)
                if self.headers.get("If-Match") not in (None, tags[name]):
                    self.send_error(412)
                    return
                span = self.headers.get("Range")
                if span:
                    low, high = map(int, span[6:].split("-"))
                    high = min(high, total - 1)
                    blob = blob[low : high + 1]
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {low}-{high}/{total}")
                else:
                    self.send_response(200)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("ETag", tags[name])
                self.send_header("Content-Type", "image/tiff")
            self.send_header("Content-Length", str(len(blob)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(blob)

    @contextmanager
    def admission():
        yield lambda: None

    with server(Handler) as url:

        class LocalTransport(httpx.BaseTransport):
            def __init__(self):
                self.http = httpx.HTTPTransport()

            def handle_request(self, request):
                assert request.url.host == "data.inpe.br"
                target = httpx.URL(url).copy_with(raw_path=request.url.raw_path)
                return self.http.handle_request(httpx.Request(request.method, target, headers=request.headers))

            def close(self):
                self.http.close()

        @contextmanager
        def remote(checkpoint, pins=None):
            with httpx.Client(transport=LocalTransport(), timeout=2) as client:
                yield Remote(client, "synthetic", admission, checkpoint, pins)

        source = BdcScience("unused", admission)
        source.fixture_url = url
        source.remote = remote
        yield source, features, requests, tags


def config():
    return {
        "source": "bdc",
        "initialYear": 2020,
        "finalYear": 2024,
        "configVersion": 1,
        "profile": "landsat-tvi-true",
        "profiles": ["landsat-tvi-agri", "landsat-tvi-true"],
        "zoomLevel": 10,
        "manifestPolicy": "configured-default-v2",
        "dispatchPolicy": "point-year-v1",
        "bdc": {
            "collection": "landsat-2",
            "selectionRevision": 1,
            "selectionStrategy": "local_cloud",
            "bufferRadiusM": 500,
            "periodPolicy": "tvi-seasonal-v1",
        },
    }


def install_snapshot(client, campaign, points):
    page = make_page(*points)
    path, manifest = projection(campaign, page)
    path = path.replace(campaign, quote(campaign, safe=""))
    assert client.put(path + "/pages/0", json=page).status_code == 200
    assert client.put(path, json=manifest).status_code == 200
    return path.rsplit("/", 1)[-1]


def link(client, campaign, point, snapshot, configuration=None):
    data = {"configuration": configuration or config(), "snapshotId": snapshot, "year": 2024, "period": "WET"}
    path = (
        "/api/v2/campaigns/" + quote(campaign, safe="") + "/points/" + quote(point, safe="") + "/resolutions/"
    )
    response = client.put(path + resolution_key(campaign, point, data), json=data)
    assert response.status_code == 200, response.text
    return response.json()


def test_scientific_reference(api, keys, storage, origin, monkeypatch):
    client, db = api
    client.headers.update(bearer(token(keys, scope="cache:write imagery:read")))
    campaign, point = "Área/points/%ç", "amostra/points/🛰/references/%"
    coord = {"index": 0, "pointId": point, "lon": 0.17, "lat": -0.17}
    snap = install_snapshot(client, campaign, [coord])
    source, features, calls, tags = origin
    runtime = client.app.state.science
    monkeypatch.setattr(runtime, "source", lambda _: source)
    store = ArtifactStore(db.artifacts, storage[1], "private-imagery")
    monkeypatch.setattr(runtime, "artifacts", lambda: store)
    with ThreadPoolExecutor(4) as pool:
        responses = list(pool.map(lambda _: link(client, campaign, point, snap), range(4)))
    assert all(r == responses[0] for r in responses) and not calls
    identity = responses[0]["referenceId"]
    assert responses[0]["state"] == "pending"
    with ThreadPoolExecutor(3) as pool:
        list(pool.map(lambda _: references.work(db, runtime, identity), range(3)))
    assert sum(path.endswith("/search") for path, _, _ in calls) == 1
    row = db.references.find_one({"_id": identity})
    frozen = json.loads(row["recipe"])
    assert frozen["acquisition"]["item"]["id"] == "locally-clear"
    assert row["state"] == "ready" and frozen["metrics"]["cloud_pct"] == 0
    before = len(calls)
    snap2 = install_snapshot(client, campaign, [coord, dict(coord, index=1, pointId="extra")])
    assert link(client, campaign, point, snap2)["referenceId"] == identity
    base = "/api/v2/campaigns/" + quote(campaign, safe="")
    path = base + "/references/" + identity + "/tiles/landsat-tvi-true/10/512/512.png"
    result = client.get(path)
    assert result.status_code == 200 and "no-store" in result.headers["cache-control"]
    assert result.headers["content-type"] == "image/png"
    assert len(calls) == before
    assert client.get(path.replace("landsat-tvi-true", "undefined")).status_code == 404
    assert client.get(path.replace("/512/512", "/10/10")).status_code == 404
    assert client.get(path.replace(quote(campaign, safe=""), "other")).status_code == 404
    hist = base + "/points/" + quote(point, safe="") + "/references/" + identity
    history = client.get(hist).json()
    assert history["acquisitionId"] == row["published"]["acquisitionId"]
    assert history["metadata"] == {"sceneDate": "2024-01-10", "localCloudPct": 0, "localUnusablePct": 0}
    assert "https://" not in json.dumps(history) and "assets" not in history
    assert client.get(hist.replace(quote(point, safe=""), "wrong")).status_code == 404
    assert len(calls) == before
    features.clear()
    with source.remote(lambda: None) as transport:
        pixels = BdcService("/unused").render_pixels(
            transport, frozen["acquisition"]["item"], frozen["profiles"]["landsat-tvi-true"], 512, 512, 10
        )
    np.testing.assert_array_equal(np.asarray(Image.open(BytesIO(result.content))), pixels)
    assert pixels[128, 128, 3] == 255 and len(set(pixels[128, 128, :3])) > 1
    assert result.content == encode_image(pixels, "png")
    revised = dict(
        config(), configVersion=2, zoomLevel=11, profile="landsat-tvi-agri", profiles=["landsat-tvi-agri"]
    )
    next_ref = link(client, campaign, point, snap2, revised)["referenceId"]
    assert next_ref != identity
    references.work(db, runtime, next_ref)
    second = db.references.find_one({"_id": next_ref})
    assert second["published"]["acquisitionId"] == row["published"]["acquisitionId"]
    assert client.get(hist).json()["configVersion"] == 1
    alt = path.replace("landsat-tvi-true", "landsat-tvi-agri")
    tags["nir08"] = '"changed"'
    assert client.get(alt).status_code == 503
    assert sum(path.endswith("/search") for path, _, _ in calls) == 1
    assert client.get(path).content == result.content


def test_missing_versus_unavailable(origin):
    source, features, calls, tags = origin
    features.clear()
    assert source.freeze(config(), {"lon": 0.17, "lat": -0.17}, 2024, "DRY", None, lambda: None) is None
    with source.remote(lambda: None) as remote:
        url = "https://data.inpe.br/assets/red"
        remote.request(url, "GET", "bytes=0-7")
        tags["red"] = '"changed"'
        with pytest.raises(HTTPException):
            remote.request(url, "GET", "bytes=8-14")


def test_minimal_admission_role(api, mongo, tmp_path, monkeypatch):
    from pymongo import MongoClient
    from pymongo.errors import OperationFailure
    from uuid import uuid4

    client, _ = api
    _, port = mongo
    runtime = client.app.state.science
    database = runtime.store.config.legacy_mongo_database
    user = "gate_" + uuid4().hex
    role = user + "_role"
    with MongoClient(f"mongodb://fixture:synthetic@127.0.0.1:{port}/admin") as admin:
        db = admin[database]
        db.command(
            "createRole",
            role,
            privileges=[
                {
                    "resource": {"db": database, "collection": "bdc_origin_leases"},
                    "actions": ["find", "insert", "update"],
                }
            ],
            roles=[],
        )
        db.command("createUser", user, pwd="synthetic", roles=[role])
        db.command("createUser", user + "_broad", pwd="synthetic", roles=["readWrite"])
    uri_file = tmp_path / "origin-uri"
    monkeypatch.setenv("TILES_V2_BDC_ADMISSION_URI_FILE", str(uri_file))
    monkeypatch.setenv("TILES_V2_BDC_TOKEN_FILE", str(tmp_path / "origin-token"))
    uri_file.write_text(f"mongodb://{user}_broad:synthetic@127.0.0.1:{port}/{database}")
    with pytest.raises(HTTPException):
        runtime.source("bdc")
    uri_file.write_text(f"mongodb://{user}:synthetic@127.0.0.1:{port}/{database}")
    bdc = runtime.source("bdc")
    with pytest.raises(RuntimeError):
        with bdc.admission():
            pass
    from app.modules.bdc.selection_jobs import OriginAdmission, OriginBusy
    from app.v2.science_runtime import background_traffic
    from app.modules.bdc.transport import RangeBridge
    from urllib.request import urlopen
    from urllib.error import HTTPError

    technical = runtime.bdc_client[database].bdc_origin_leases
    normal = OriginAdmission(technical)
    assert normal.provision_policy() == normal.provision_policy()
    with pytest.raises(OriginBusy):
        OriginAdmission(technical, slots=8).provision_policy()
    with pytest.raises(OriginBusy):
        with OriginAdmission(technical, slots=8).origin_admission():
            pass
    with bdc.admission() as check:
        check()
    # A vaga restante é exclusiva de inspeção, inclusive nas leituras feitas pela thread da ponte.
    (tmp_path / "origin-token").write_text("synthetic")
    original_client = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kw: original_client(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, headers={"ETag": '"fixture"'}))
        ),
    )
    with bdc.admission(background=True):
        traffic = background_traffic.set(True)
        try:
            with bdc.remote(lambda: None) as remote:
                with RangeBridge(remote) as bridge:
                    from urllib.request import Request

                    with pytest.raises(HTTPError) as busy:
                        urlopen(
                            Request(bridge.url("https://data.inpe.br/assets/fixture"), method="HEAD"), timeout=2
                        )
                    assert busy.value.code == 502 and isinstance(bridge.failures[0], OriginBusy)
        finally:
            background_traffic.reset(traffic)
        with bdc.admission(background=False):
            pass
    with bdc.admission() as valid:
        technical.update_one({"_id": "policy"}, {"$set": {"signature": "different"}})
        with pytest.raises(OriginBusy):
            valid()
    technical.update_one({"_id": "policy"}, {"$set": {"signature": normal.policy_signature()}})
    import sys

    args = [sys.executable, "-m", "app.v2.provision_admission", "bdc", "--uri-file", str(uri_file)]
    assert subprocess.check_output(args, text=True).strip() == normal.policy_signature()
    script = """import sys
from pymongo import MongoClient
from app.modules.bdc.selection_jobs import OriginAdmission, OriginBusy
with MongoClient(sys.stdin.read()) as client:
    gate=OriginAdmission(client.get_default_database().bdc_origin_leases, slots=8, require_policy=True)
    try:
        with gate.origin_admission(): pass
    except OriginBusy: sys.exit(0)
    sys.exit(1)"""
    subprocess.run(
        [sys.executable, "-c", script], input=uri_file.read_text(), text=True, check=True, timeout=10
    )
    for name in ("campaigns", "points", "bdc_selection_jobs", "campaignImageSelections"):
        with pytest.raises(OperationFailure) as rejected:
            runtime.bdc_client[database][name].find_one({})
        assert rejected.value.code == 13


def test_node_science_contract(api, keys, storage, origin, monkeypatch):
    client, db = api
    auth = token(keys, scope="cache:write imagery:read")
    client.headers.update(bearer(auth))
    campaign, point = "á/points/%", "p/points/ç/references/%2F"
    snap = install_snapshot(client, campaign, [{"index": 0, "pointId": point, "lon": 0.17, "lat": -0.17}])
    runtime = client.app.state.science
    monkeypatch.setattr(runtime, "source", lambda _: origin[0])
    monkeypatch.setattr(
        runtime, "artifacts", lambda: ArtifactStore(db.artifacts, storage[1], "private-imagery")
    )
    from app.v2.gee_catalog import publish
    from test_gee_science import projection as gee_projection

    publish(db, gee_projection())
    module = Path(os.getenv("TVI_IMAGERY_MODULE", Path(__file__).resolve().parents[3] / "tvi/src/api-v2/imagery")) / "client.js"
    if not module.exists():
        pytest.skip("Cliente TVI ausente no workspace")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_PUT(self):
            self.proxy()

        def do_GET(self):
            self.proxy()

        def proxy(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            response = client.request(
                self.command, self.path, content=raw, headers={"Authorization": self.headers["Authorization"]}
            )
            if self.command == "PUT" and response.is_success:
                references.work(db, runtime, response.json()["referenceId"])
            self.send_response(response.status_code)
            for name in ("Content-Type", "Cache-Control", "Content-Length"):
                self.send_header(name, response.headers[name])
            self.end_headers()
            self.wfile.write(response.content)

    script = """
const {createImageryClient}=require(process.argv[1]);
const opts=JSON.parse(require('fs').readFileSync(0,'utf8'));
const client=createImageryClient({origin:process.argv[2]}, {identity:{get:()=>opts.token}});
(async()=>{const r=await client.resolveReference(opts);
const historical=await client.getReference({...opts,referenceId:r.referenceId});
if(r.state!=='pending'||historical.state!=='ready')throw Error('estado');
const tile=await client.getTile({...opts,referenceId:r.referenceId,profile:opts.configuration.profile,z:10,x:512,y:512});
const chunks=[];for await(const c of tile)chunks.push(c);
if(Buffer.concat(chunks).length<50)throw Error('PNG');
await client.readGeeCapabilities();await client.readBdcCatalog();})().catch(e=>{console.error(e);process.exit(1)});
"""
    with server(Handler) as url:
        options = dict(
            token=auth,
            campaignId=campaign,
            pointId=point,
            snapshotId=snap,
            configuration=config(),
            year=2024,
            period="WET",
        )
        result = subprocess.run(
            ["node", "-e", script, str(module), url],
            input=json.dumps(options),
            text=True,
            timeout=30,
            capture_output=True,
        )
        assert result.returncode == 0, result.stderr


def test_sentinel_local_scl_and_baseline(origin):
    source, features, calls, tags = origin
    assets = features[0]["assets"]
    names = {
        "B04": "red",
        "B03": "green",
        "B02": "blue",
        "B11": "swir16",
        "B8A": "nir08",
        "B08": "nir08",
        "SCL": "scl",
    }
    clear = {name: assets[alias] for name, alias in names.items()}
    cloudy = dict(clear, SCL=features[1]["assets"]["qa_pixel"])
    features[:] = [
        {"id": "S2_TEST_N0400_CLEAR", "assets": clear, "properties": {"eo:cloud_cover": 91}},
        {"id": "S2_TEST_N0400_CLOUD", "assets": cloudy, "properties": {"eo:cloud_cover": 1}},
    ]
    cfg = config()
    cfg.update(profiles=["tvi-rgb", "tvi-green"], profile="tvi-rgb")
    cfg["bdc"].update(collection="S2_L2A-1", selectionStrategy="local_unusable")
    frozen = source.freeze(cfg, {"lon": 0.17, "lat": -0.17}, 2024, "WET", None, lambda: None)
    assert frozen["acquisition"]["item"]["id"] == "S2_TEST_N0400_CLEAR"
    assert frozen["metrics"]["unusable_pct"] == 0 and frozen["profiles"]["tvi-rgb"]["offset"] == -1000
    data = source.render(frozen, "tvi-rgb", 10, 512, 512, lambda: None)
    with source.remote(lambda: None) as remote:
        normal = BdcService("/unused").render_pixels(
            remote, features[0], frozen["profiles"]["tvi-rgb"], 512, 512, 10
        )
    assert data == encode_image(normal, "png") and normal[100, 100, 3] == 255


def test_unknown_gee_region_and_authorization(api, keys, monkeypatch):
    client, db = api
    runtime = client.app.state.science
    monkeypatch.setattr(runtime, "artifacts", lambda: pytest.fail("leitura antecipada do bucket"))
    identity = "b" * 64
    db.references.insert_one(
        {
            "_id": identity,
            "point": {"lon": 0, "lat": 0},
            "campaignId": "c",
            "pointId": "p",
            "state": "ready",
            "configuration": {"source": "gee", "profiles": ["rgb"], "zoomLevel": 10},
            "recipe": json.dumps({"acquisition": {"regions": {}}}),
        }
    )
    base = "/api/v2/campaigns/c/references/" + identity + "/tiles/rgb/11/1024/1024.png"
    assert client.get(base, headers={"If-None-Match": "*"}).status_code == 403
    client.headers.update(bearer(token(keys, scope="imagery:read")))
    response = client.get(base, headers={"If-None-Match": "*"})
    assert response.status_code == 409 and response.json()["detail"]["code"] == "derived_reference_required"
    assert "no-store" in response.headers["cache-control"]
    assert client.get(base.replace("/c/", "/different/")).status_code == 404


def test_whole_stac_budget(origin, monkeypatch):
    from app.v2 import bdc_science

    source, _, _, _ = origin
    monkeypatch.setattr(bdc_science, "CATALOG_BUDGET", 3000, raising=False)
    with source.remote(lambda: None) as remote:
        url = "https://data.inpe.br/bdc/stac/v1/search?part="
        remote.json(url + "1")
        with pytest.raises(HTTPException):
            for i in range(2, 8):
                remote.json(url + str(i))


def test_partitioned_candidates_refuse_partial_selection(monkeypatch):
    from app.v2 import bdc_science
    from app.modules.bdc.local_quality import compare_partitioned
    from urllib.parse import parse_qs

    def respond(request):
        dates = parse_qs(request.url.query.decode())["datetime"][0]
        same = dates[:10] == dates.split("/")[1][:10]
        item = {"id": dates[:10], "padding": "x" * 1800}
        return httpx.Response(
            200, json={"features": [item] if same else [], "numberMatched": 1 if same else 70}
        )

    @contextmanager
    def admission():
        yield lambda: None

    monkeypatch.setattr(bdc_science, "CATALOG_BUDGET", 3000)
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        remote = Remote(client, "synthetic", admission, lambda: None)
        with pytest.raises(HTTPException):
            compare_partitioned(remote, "landsat-2", 0, 0, 500, "2024-01-01", "2024-01-02")


@pytest.mark.parametrize("miss", [False, True])
def test_shared_acquisition_pending_until_first_publication(api, keys, storage, origin, monkeypatch, lose_notification, miss, caplog):
    from threading import Event

    client, db = api
    client.headers.update(bearer(token(keys, scope="cache:write imagery:read")))
    snap = install_snapshot(client, "shared", [dict(index=0, pointId="p", lat=-.17, lon=.17)])
    first = link(client, "shared", "p", snap)["referenceId"]
    second = link(client, "shared", "p", snap, dict(config(), configVersion=2, profile="landsat-tvi-agri"))["referenceId"]
    runtime = client.app.state.science
    source = origin[0]
    monkeypatch.setattr(runtime, "artifacts", lambda: ArtifactStore(db.artifacts, storage[1], "private-imagery"))
    monkeypatch.setattr(runtime, "source", lambda _: source)
    started, release = Event(), Event()
    select = source.select
    calls = []

    def slow(*args):
        calls.append(1)
        started.set()
        assert release.wait(15)
        return select(*args)

    monkeypatch.setattr(source, "select", slow)
    seen = lose_notification("bdc_acquisitions", "references", "result") if miss else []
    with ThreadPoolExecutor(1) as pool:
        selecting = pool.submit(references.work, db, runtime, first)
        try:
            assert started.wait(5)
            references.work(db, runtime, second)
            waiting = db.references.find_one({"_id": second})
            assert waiting["state"] == "pending" and waiting["waitingFor"]["collection"] == "bdc_acquisitions"
            assert waiting.get("attempts", 0) == 0
            if miss:
                db.references.update_one({"_id": second}, [{"$set": {"leaseUntil": {"$add": ["$$NOW", 300]}}}])
        finally:
            release.set()
        selecting.result(timeout=15)
    if miss:
        from time import monotonic, sleep
        assert seen == ["references", "cache_items"]
        assert db.references.find_one({"_id": second})["waitingFor"]["collection"] == "bdc_acquisitions"
        assert "notificação" in caplog.text and "conteúdo reservado" not in caplog.text
        deadline = monotonic() + 3
        while not db.references.find_one({"_id": second, "$expr": {"$lte": ["$leaseUntil", "$$NOW"]}}):
            assert monotonic() < deadline
            sleep(.02)
    else:
        assert "waitingFor" not in db.references.find_one({"_id": second})
    references.work(db, runtime, second)
    one, two = [db.references.find_one({"_id": key}) for key in (first, second)]
    assert one["published"]["acquisitionId"] == two["published"]["acquisitionId"] and len(calls) == 1


def test_derived_view_antimeridian_and_atomic_budget(api, keys):
    from concurrent.futures import ThreadPoolExecutor
    from app.v2 import references
    from app.v2.coverage import center

    client, db = api
    client.headers.update(bearer(token(keys, scope="imagery:read")))
    root = "f" * 64
    point = {"lon": 179.99, "lat": 0}
    db.references.insert_one({"_id": root, "campaignId": "c", "pointId": "p", "point": point, "state": "ready",
                              "year": 2024, "period": "DRY", "configuration": {"source": "gee", "zoomLevel": 10},
                              "recipe": json.dumps({"acquisition": {"regions": {}}})})
    x, y = center(point, 10)
    assert x == 1023
    path = f"/api/v2/campaigns/c/points/p/derivations/{root}"
    tiles = [[1023, y], [0, y]]
    data = {"zoom": 10, "tiles": tiles}
    assert client.put(path.replace("/p/", "/other/"), json=data).status_code == 404
    for bad in ([[1023, y], [1, y]], [[1023, y], [1023, y]], [[512, y]], [[1023, y], [0, y+1]]):
        assert client.put(path, json={**data, "tiles": bad}).status_code == 422
    for zoom in (9, 17):
        assert client.put(path, json={**data, "zoom": zoom}).status_code == 422
    assert client.put(path, json={**data, "tiles": [[(x+i) % 1024, y] for i in range(64)]}).status_code == 422
    assert db.derived_budgets.count_documents({}) == 0
    with ThreadPoolExecutor(max_workers=4) as pool:
        ids = list(pool.map(lambda _: references.derive(db, "c", "p", root, data)["referenceId"], range(8)))
    assert len(set(ids)) == 1
    charged = db.derived_budgets.find_one()
    assert charged["views"] == [ids[0]] and charged["lookups"] == 2
    db.derived_budgets.update_one({"_id": root}, {"$set": {"lookups": references.MAX_DERIVED_REGION_LOOKUPS}})
    denied = client.put(path, json={**data, "tiles": tiles + [[1, y]]})
    assert denied.status_code == 409 and denied.json()["detail"]["code"] == "derived_budget_exhausted"
    assert client.put(path, json={**data, "tiles": tiles[::-1]}).json()["referenceId"] == ids[0]
    assert db.references.count_documents({"rootId": root}) == 1


def test_root_tile_allows_replaying_admitted_two_row_view_after_budget_is_full(api, keys):
    from app.modules.bdc.catalog import tile_region
    from app.v2.coverage import center

    client, db = api
    client.headers.update(bearer(token(keys, scope="imagery:read")))
    root = "e" * 64
    point = {"lon": -50.2, "lat": -15.2}
    z = 18
    x, y = center(point, z)
    region, _ = tile_region(x, y, z)
    db.references.insert_one({"_id": root, "campaignId": "c", "pointId": "p", "point": point, "state": "ready",
                              "year": 2024, "period": "DRY", "configuration": {"source": "gee", "zoomLevel": z,
                              "profiles": ["rgb"]}, "recipe": json.dumps({"acquisition": {"regions": {region: {}}}})})
    path = f"/api/v2/campaigns/c/points/p/derivations/{root}"

    def view(width):
        return {"zoom": z, "tiles": [[xx, yy] for xx in range(x, x+width) for yy in (y, y+1)]}

    accepted = []
    for width in range(5, 21):
        result = client.put(path, json=view(width))
        assert result.status_code == 200
        accepted.append(result.json()["referenceId"])
    budget = db.derived_budgets.find_one({"_id": root})
    assert len(set(budget["views"])) == len(set(accepted)) == 16
    assert budget["lookups"] == 0
    response = client.get(f"/api/v2/campaigns/c/references/{root}/tiles/rgb/{z}/{x+4}/{y}.png")
    assert response.status_code == 409 and response.json()["detail"]["code"] == "derived_reference_required"
    replay = client.put(path, json=view(5))
    assert replay.status_code == 200 and replay.json()["referenceId"] == accepted[0]
    denied = client.put(path, json=view(21))
    assert denied.status_code == 409 and denied.json()["detail"]["code"] == "derived_budget_exhausted"
    assert db.derived_budgets.find_one({"_id": root}) == budget


def science_requests(client, campaign, snapshot):
    """Os dois pedidos que fixam a configuração de uma versão."""
    base = f"/api/v2/campaigns/{campaign}/points/p/"

    def resolution(configuration):
        data = {"configuration": configuration, "snapshotId": snapshot, "year": 2024, "period": "WET"}
        return client.put(base + "resolutions/" + resolution_key(campaign, "p", data), json=data)

    def series(configuration):
        return client.put(base + "series/landsat-ndvi", json={"configuration": configuration, "snapshotId": snapshot})

    return resolution, series


@pytest.mark.parametrize("first", [0, 1])
def test_only_publisher_pins_campaign_configuration(api, keys, first):
    client, db = api

    def scope(value):
        client.headers.update(bearer(token(keys, scope=value)))

    scope("cache:write imagery:read")
    snapshot = install_snapshot(client, "pinned", [{"index": 0, "pointId": "p", "lon": 0.17, "lat": -0.17}])
    requests = science_requests(client, "pinned", snapshot)

    scope("imagery:read")
    for request in requests:
        assert request(config()).status_code == 409
    assert not any(db[name].count_documents({}) for name in ("configurations", "references", "series", "resolutions"))

    scope("cache:write imagery:read")
    assert requests[first](config()).status_code == 200
    assert db.configurations.count_documents({}) == 1

    scope("imagery:read")
    for request in requests:
        assert request(config()).status_code == 200
        assert request(dict(config(), zoomLevel=11)).status_code == 409
    assert db.configurations.find_one({})["configuration"] == config()


def test_serie_que_falhou_volta_a_fila_no_novo_pedido(api, keys):
    client, db = api
    client.headers.update(bearer(token(keys, scope="cache:write imagery:read")))
    snapshot = install_snapshot(client, "retried", [{"index": 0, "pointId": "p", "lon": 0.17, "lat": -0.17}])
    series = science_requests(client, "retried", snapshot)[1]
    job = series(config()).json()["jobId"]
    db.series.update_one({"_id": job}, {"$set": {"state": "failed", "reason": "origin_unavailable", "attempts": 2},
                                        "$unset": {"slot": ""}})
    assert client.get(f"/api/v2/campaigns/retried/points/p/series/{job}").json()["state"] == "failed"
    again = series(config()).json()
    assert again["jobId"] == job and again["state"] == "pending" and "reason" not in again
    row = db.series.find_one({"_id": job})
    assert "slot" in row and "attempts" not in row and db.series.count_documents({}) == 1
    db.series.update_one({"_id": job}, {"$set": {"state": "ready", "traces": []}, "$unset": {"slot": ""}})
    assert series(config()).json()["state"] == "ready"
