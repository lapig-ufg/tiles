import copy

import ee
import pytest
from ee.apitestcase import GetAlgorithms

from app.models.vis_params import VisParamDocument
from app.modules.bdc.catalog import tile_region
from app.v2 import gee_catalog
from app.v2.coverage import window
from app.v2.gee_science import GeeScience
from app.visualization.catalog_config import landsat_visualization
from app.visualization.landsat_image import build_landsat_best, ordered_landsat_images
from test_gee_science import projection
from test_artifact_store import storage
from test_manifests import api, keys, mongo, provider, settings


@pytest.fixture
def sdk(monkeypatch):
    ee.Reset()
    monkeypatch.setattr(ee.data, "_install_cloud_api_resource", lambda: None)
    monkeypatch.setattr(ee.data, "getAlgorithms", GetAlgorithms)
    monkeypatch.setattr(ee.deprecation, "_FetchDataCatalogStac", lambda *args, **kw: None)
    ee.Initialize(None, "")
    yield
    ee.Reset()


@pytest.mark.parametrize("sensor,profile", [("landsat", "rgb"), ("sentinel-2", "s2-rgb")])
def test_geohash_boundary_and_versioned_recipes(api, sdk, monkeypatch, sensor, profile):
    _, db = api
    payload = projection()
    gee_catalog.publish(db, payload)
    source = GeeScience("/unused", "/unused", lambda: gee_catalog.load(db))
    monkeypatch.setattr(source, "initialize", lambda: None)
    point = {"lat": 0.0001, "lon": -0.0001}
    zoom = 13
    config = {"sensor": sensor, "profiles": [profile], "profile": profile, "zoomLevel": zoom}
    candidates = []
    expressions = []
    collection = "LANDSAT/LC08/C02/T1_L2" if sensor == "landsat" else "COPERNICUS/S2_HARMONIZED"
    bands = ["SR_B4", "SR_B3", "SR_B2"] if sensor == "landsat" else ["B4", "B3", "B2"]

    def feature_info(image):
        expressions.append(image.serialize())
        number = len(candidates)
        features = [
            {"id": collection + f"/incomplete{number}", "version": 2, "bands": [{"id": "B4"}]},
            {"id": collection + f"/valid{number}", "version": 81, "bands": [{"id": b} for b in bands]},
        ]
        candidates.append(features)
        return {"features": features}

    monkeypatch.setattr(ee.Number, "getInfo", lambda *args: 2)
    monkeypatch.setattr(ee.ImageCollection, "getInfo", feature_info)
    frozen = source.freeze(config, point, 2024, "WET", None, lambda: None)
    regions = frozen["acquisition"]["regions"]
    cells = {}
    for tile in window(point, zoom):
        key, bounds = tile_region(tile["x"], tile["y"], zoom)
        cells.setdefault(key, (tile, bounds))
    assert len(regions) == len(expressions) == len(cells) >= 2
    assert set(regions) == set(cells)
    changed = copy.deepcopy(payload)
    changed["revision"] = 2
    changed["profiles"][0]["satellite_configs"][0]["vis_params"]["min"] = [0.05, 0.05, 0.05]
    gee_catalog.publish(db, changed)
    captures = []

    class Fetcher:
        def fetch_tile(self, x, y, z):
            return (x, y, z)

    def mapid(parameters):
        captures.append(parameters)
        return {"tile_fetcher": Fetcher()}

    monkeypatch.setattr(ee.data, "getMapId", mapid)
    for i, (key, (tile, bounds)) in enumerate(cells.items()):
        if sensor == "landsat":
            original = ordered_landsat_images(
                ee.Geometry.BBox(*bounds), {"dtStart": "2024-01-01", "dtEnd": "2024-04-30"}, collection
            )
        else:
            original = (
                ee.ImageCollection(collection)
                .filterDate("2024-01-01", "2024-04-30")
                .filterBounds(ee.Geometry.BBox(*bounds))
                .sort("CLOUDY_PIXEL_PERCENTAGE", False)
            )
        assert original.limit(513).serialize() == expressions[i]
        assert source.render(frozen, profile, zoom, tile["x"], tile["y"], lambda: None) == (
            tile["x"],
            tile["y"],
            zoom,
        )
        scenes = regions[key]["scenes"]
        if sensor == "landsat":
            assert scenes == [{"id": candidates[i][1]["id"], "version": 81}]
            doc = payload["profiles"][0]
            vis = landsat_visualization(VisParamDocument(**doc, _id="rgb"), collection)
            expected = ee.Image(
                build_landsat_best(ee.ImageCollection.fromImages([ee.Image(scenes[0]["id"], 81)]), vis)
            )
        else:
            assert scenes == [{"id": c["id"], "version": c["version"]} for c in candidates[i]]
            expected = (
                ee.ImageCollection.fromImages([ee.Image(s["id"], s["version"]) for s in scenes])
                .select(*bands)
                .mosaic()
            )
        assert expected.serialize() == captures[-1]["image"].serialize()
        assert '"version"' in captures[-1]["image"].serialize()
    assert frozen["catalogRevision"] == 1 and len(expressions) == len(cells)
    monkeypatch.setattr(ee.ImageCollection, "getInfo", lambda _: {"features": []})
    monkeypatch.setattr(ee.Number, "getInfo", lambda _: 0)
    assert source.freeze(config, point, 2024, "DRY", None, lambda: None) is None
    monkeypatch.setattr(ee.Number, "getInfo", lambda _: 1)
    from fastapi import HTTPException

    with pytest.raises(HTTPException):
        source.freeze(config, point, 2024, "DRY", None, lambda: None)


def test_worker_gee_reference_and_png(api, keys, sdk, monkeypatch, storage):
    import json
    import subprocess
    import time
    from http.server import BaseHTTPRequestHandler
    from threading import Event

    import httpx
    import redis
    from app.core.gee_admission import AdmissionLimits, RedisAdmission, provision_policy
    from app.v2 import preparation, worker
    from app.v2.artifact_store import ArtifactStore
    from app.v2.gee_science import PrivateGeeTransport
    from test_artifact_store import docker, png
    from test_auth import bearer, token
    from test_science import install_snapshot, server

    client, db = api
    app = client.app.state.science
    client.headers.update(bearer(token(keys, scope="cache:write imagery:read")))
    snapshot = install_snapshot(client, "gee", [dict(index=0, pointId="sample", lat=.17, lon=-.17)])
    conf = dict(source="gee", sensor="landsat", initialYear=2024, finalYear=2024, configVersion=1,
                profile="rgb", profiles=["rgb"], zoomLevel=10, manifestPolicy="configured-default-v2",
                dispatchPolicy="point-year-v1")
    cmd = dict(campaignId="gee", runId="run", kind="generate", snapshotId=snapshot, configuration=conf,
               expectedConfigVersion=1)
    assert client.put("/api/v2/campaigns/gee/cache/runs/run", json=cmd).status_code == 200
    preparation.advance(db, db.runs.find_one())
    gee_catalog.publish(db, projection())
    source = GeeScience("unused", "unused", lambda: gee_catalog.load(db))
    monkeypatch.setattr(source, "initialize", lambda: None)
    monkeypatch.setattr(app, "source", lambda _: source)
    monkeypatch.setattr(app, "artifacts", lambda: ArtifactStore(db.artifacts, storage[1], "private-imagery"))
    image = png()
    container = docker("run", "-d", "--rm", "-p", "127.0.0.1::6379", "valkey/valkey:8.1.11")
    try:
        conn = redis.Redis(port=int(docker("port", container, "6379/tcp").rsplit(":", 1)[1]), decode_responses=True)
        for _ in range(100):
            try:
                if conn.ping():
                    break
            except redis.ConnectionError:
                time.sleep(.05)
        limits = AdmissionLimits()
        provision_policy(conn, limits)
        coordination = RedisAdmission(conn, limits, require_policy=True)
        transport = PrivateGeeTransport("local-project", coordination)
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                for active in coordination._keys("local-project")[::5]:
                    assert conn.zcard(active.replace(":active", ":active_bg")) > 0
                seen.append(self.path)
                body = image if self.path.startswith("/tiles/") else b"1" if self.path == "/size" else json.dumps(
                    {"features": [{"id": "LANDSAT/LC08/C02/T1_L2/local", "bands": [{"id": b} for b in ("SR_B4", "SR_B3", "SR_B2")],
                                   "version": 5}]}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        base = "https://earthengine.googleapis.com"
        class Fetcher:
            def fetch_tile(self, x, y, z):
                return transport.request(f"{base}/tiles/{z}/{x}/{y}")[1]

        with server(Handler) as local:
            send = httpx.HTTPTransport.handle_request
            def local_request(self, request):
                assert request.url.host == "earthengine.googleapis.com"
                return send(self, httpx.Request(request.method, httpx.URL(local).copy_with(raw_path=request.url.raw_path)))
            monkeypatch.setattr(httpx.HTTPTransport, "handle_request", local_request)
            monkeypatch.setattr(ee.Number, "getInfo", lambda _: int(transport.request(base + "/size")[1]))
            monkeypatch.setattr(ee.ImageCollection, "getInfo", lambda _: json.loads(transport.request(base + "/catalog")[1]))
            monkeypatch.setattr(ee.data, "getMapId", lambda _: {"tile_fetcher": Fetcher()})
            row = worker.claim(db, ["gee"])
            worker.process_item(db, app, row, Event())
            assert db.cache_items.find_one({"_id": row["_id"]})["state"] == "ready"
            path = f'/api/v2/campaigns/gee/references/{row["referenceId"]}/tiles/rgb/{row["z"]}/{row["x"]}/{row["y"]}.png'
            assert client.get(path).content == image
            assert "/catalog" in seen and sum(path.startswith("/tiles/") for path in seen) >= 1
            while pending := db.runs.find_one({"preparation": "pending"}):
                preparation.advance(db, pending)
            while item := worker.claim(db, ["gee"]):
                worker.process_item(db, app, item, Event())
            from app.v2.manifest_store import status
            complete = status(db, "gee", snapshot, 1)
            assert complete["completedPoints"] == 1 and complete["firstIncompletePoint"] is None
            assert complete["counts"]["ready"] == complete["total"] > 1
            coverage = {(r["x"], r["y"]) for r in db.cache_items.find({"referenceId": row["referenceId"]})}
            xs, ys = zip(*coverage)
            accepted = set()
            for x in range(min(xs) - 1, max(xs) + 2):
                for y in range(min(ys) - 1, max(ys) + 2):
                    tile_path = f'/api/v2/campaigns/gee/references/{row["referenceId"]}/tiles/rgb/{row["z"]}/{x}/{y}.png'
                    response = client.get(tile_path)
                    if response.status_code == 200:
                        assert response.content == image
                        accepted.add((x, y))
                    else:
                        assert response.status_code == 404 or (response.status_code == 409 and response.json()["detail"]["code"] == "derived_reference_required")
            assert accepted == coverage

            from app.v2 import references
            from app.v2.coverage import center
            root_id = row["referenceId"]
            root_recipe = db.references.find_one({"_id": root_id})["recipe"]
            cx, cy = center({"lat": .17, "lon": -.17}, 10)
            route = f"/api/v2/campaigns/gee/points/sample/derivations/{root_id}"
            coords = [[cx + offset, cy] for offset in range(8)]
            view = {"zoom": 10, "tiles": coords}
            outer = f"/api/v2/campaigns/gee/references/{root_id}/tiles/rgb/10/{cx+7}/{cy}.png"
            assert client.get(outer).json()["detail"]["code"] == "derived_reference_required"
            child = client.put(route, json=view)
            assert child.status_code == 200, child.text
            child_id = child.json()["referenceId"]
            assert child_id != root_id and child.json()["rootId"] == root_id
            assert client.put(route, json={**view, "tiles": coords[::-1]}).json() == child.json()
            assert db.derived_budgets.find_one()["views"] == [child_id]
            count_before = seen.count("/catalog")
            references.work(db, app, child_id, background=True)
            derived = db.references.find_one({"_id": child_id})
            assert derived["state"] == "ready" and derived["derivedTiles"] == coords
            assert db.references.find_one({"_id": root_id})["recipe"] == root_recipe
            actual = json.loads(derived["recipe"])
            original = json.loads(root_recipe)
            inherited = original["acquisition"]["regions"]
            regions = actual["acquisition"]["regions"]
            assert seen.count("/catalog") - count_before == len(regions.keys() - inherited.keys()) > 0
            for name in regions.keys() & inherited.keys():
                assert regions[name] == inherited[name]
            assert actual["profiles"] == original["profiles"]
            assert client.put(route.replace(root_id, child_id), json=view).status_code == 409
            assert client.put(route, json={**view, "tiles": [[cx+7, cy]]}).status_code == 422
            assert client.get(f"/api/v2/campaigns/gee/references/{child_id}/tiles/rgb/10/{cx}/{cy}.png").content == image
            assert client.get(f"/api/v2/campaigns/gee/references/{child_id}/tiles/rgb/10/{cx}/{cy+1}.png").status_code == 404

            key = dict(reference=row["referenceId"], profile=row["profile"], z=row["z"], x=row["x"], y=row["y"])
            saved = db.artifacts.find_one({"_id": key})
            storage[0].delete_object(Bucket="private-imagery", Key=saved["objectKey"], VersionId=saved["version"])
            requests_before = len(seen)
            assert client.get(path).status_code == 503
            assert len(seen) == requests_before
            assert client.put("/api/v2/campaigns/gee/cache/runs/regenerate",
                              json=dict(cmd, runId="regenerate", kind="regenerate")).status_code == 200
            while pending := db.runs.find_one({"preparation": "pending"}):
                preparation.advance(db, pending)
            assert db.cache_items.count_documents({}) == complete["total"]
            while item := worker.claim(db, ["gee"]):
                worker.process_item(db, app, item, Event())
            recovered = status(db, "gee", snapshot, 1)
            assert recovered["counts"]["failed"] == 1 and recovered["completedPoints"] == 0
            assert db.artifacts.find_one({"_id": key})["version"] == saved["version"]
            assert requests_before == len(seen)

        conn.close()
    finally:
        subprocess.run(["docker", "rm", "-f", container], check=True, stdout=subprocess.DEVNULL)
