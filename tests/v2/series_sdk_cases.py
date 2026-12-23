import hashlib
import json
import subprocess
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace

import ee
import httpx
import pytest
from ee.apitestcase import UsingCloudApi
from redis import Redis

from app.core.gee_admission import POLICY_KEY, RedisAdmission, configured_limits, policy_signature
from app.v2 import series
from app.v2.gee_science import PrivateGeeTransport
from gee_sdk_cases import sdk
from test_auth import bearer, token
from test_manifests import api, keys, mongo, point, provider, settings
from test_science import config, install_snapshot, server

DIGESTS = {
    "landsat-ndvi": "e31dc8b011ad83ad5ab9986e24f1530b9ac6c83ea0b7e6b337bb231d648183bc",
    "landsat-ndwi": "1b9d40ebcf348b2d8a588f57da44bafaffef62e04e598ff5f61eee9aaea7fa35",
    "modis-ndvi": "a12d8e046fbcd77b5d8d99a1bd892820853ae31e27131b58a1e2779b2513a48c",
    "modis-ndwi": "ed7478bbb837005e01af59154f56ae0fc31859f0bd1c6c2799630eaaf8759330",
}


@pytest.fixture(scope="module")
def valkey():
    container = subprocess.check_output(["docker", "run", "-d", "--rm", "-p", "127.0.0.1::6379",
                                         "valkey/valkey:7-alpine"], text=True).strip()
    try:
        port = subprocess.check_output(["docker", "port", container, "6379"], text=True).strip().split(":")[-1]
        with Redis(host="127.0.0.1", port=int(port), decode_responses=True) as client:
            yield client
    finally:
        subprocess.run(["docker", "rm", "-f", container], check=True, capture_output=True)


@pytest.mark.parametrize("product", DIGESTS)
def test_series_sdk_http_equivalence(api, sdk, valkey, keys, monkeypatch, product):
    from app.modules import timeseries_expressions as expressions
    from app.modules.timeseries_data import apply_smoothing, build_ndwi_plotly_response, build_plotly_response
    from app.utils.smoothing.config import DEFAULT_METHOD, Satellite

    client, db = api
    snapshot = install_snapshot(client, "alpha", [point(0, "point")])
    configuration = dict(config(), initialYear=1988, finalYear=2026)
    data = dict(configuration=configuration, snapshotId=snapshot)
    base = "/api/v2/campaigns/alpha/points/point/series/"
    client.headers.update(bearer(token(keys, scope="cache:write imagery:read")))
    assert client.put(base + product, json={**data, "lat": 9}).status_code == 422
    assert client.put(base.replace("/point/", "/other/") + product, json=data).status_code == 404
    intent = client.put(base + product, json=data)
    assert intent.status_code == 200, intent.text
    job = intent.json()["jobId"]
    assert client.put(base + product, json=data).json()["jobId"] == job
    assert db.series.count_documents({}) == 1

    build = getattr(expressions, product.replace("-", "_"))
    index, rainfall = build(-50.11111, -12, "1988-01-01", "2027-01-01")
    expression = ee.Dictionary({"index": index, "rainfall": rainfall})
    assert hashlib.sha256(expression.serialize().encode()).hexdigest() == DIGESTS[product]
    band = product.split("-")[1].upper()
    times = [946684800000, 946771200000, 946857600000, 946944000000]
    payload = {"index": [["time", band], [times[2], 0.75], [times[0], 0.25], [times[0], 0.75],
                         [times[1], -0.5], [times[3], 1], [times[1], None]],
               "rainfall": [["time", "precipitation"], [times[0], 2.5], [times[0], 4.5]]}
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            calls.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            body = json.dumps({"result": payload}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    limits = configured_limits()
    valkey.set(POLICY_KEY, policy_signature(limits))
    admission = RedisAdmission(valkey, limits, require_policy=True)
    transport = PrivateGeeTransport("synthetic-project", admission)
    runtime = SimpleNamespace(source=lambda name: SimpleNamespace(initialize=lambda: None))
    with server(Handler) as local, UsingCloudApi(mock_http=transport):
        original = httpx.Client.stream

        @contextmanager
        def route(self, method, url, **kw):
            assert str(url).startswith("https://earthengine.googleapis.com/") and "value:compute" in str(url)
            with original(self, method, local, **kw) as response:
                yield response

        monkeypatch.setattr(httpx.Client, "stream", route)
        start = monotonic()
        assert series.advance(db, runtime, Event())
        elapsed = monotonic() - start
        assert len(calls) == 1 and "expression" in calls[0], db.series.find_one()
        print(f"{product}: {elapsed:.3f} s")
    actual = client.get(base + job).json()
    assert actual["state"] == "ready"
    dates = ["2000-01-01", "2000-01-02", "2000-01-03", "2000-01-04"]
    values = [0.5, -0.5, 0.75, 1]
    if product == "landsat-ndvi":
        dates.pop(1)
        values.pop(1)
    smoothed = apply_smoothing(dates, values, Satellite(product.split("-")[0]), DEFAULT_METHOD)
    response = build_plotly_response if band == "NDVI" else build_ndwi_plotly_response
    assert actual["traces"] == response(dates, values, smoothed, dates[:1], [7], DEFAULT_METHOD)
    assert client.get(base.replace("/alpha/", "/beta/") + job).status_code == 404
    db.revocations.insert_one({"_id": {"campaignId": "alpha", "confirmation": "test"}, "kind": "points", "ids": ["point"]})
    assert client.get(base + job).status_code == 404
