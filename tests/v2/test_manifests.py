import json
import os
import subprocess
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from pymongo import MongoClient
from pymongo.errors import OperationFailure

from app.v2 import manifest_contract as contract
from app.v2.config import V2Config
from app.v2.main import V2Dependencies, create_app
from test_auth import bearer, keys, provider, settings, token


@pytest.fixture(scope="module")
def mongo():
    container = subprocess.check_output([
        "docker", "run", "-d", "--rm", "-p", "127.0.0.1::27017", "mongo:4.4.29", "--auth"
    ], text=True).strip()
    try:
        port = subprocess.check_output(["docker", "port", container, "27017/tcp"], text=True).strip().split(":")[-1]
        for _ in range(80):
            ping = subprocess.run(["docker", "exec", container, "mongo", "--quiet", "--eval", "db.runCommand({ping:1}).ok"],
                                  capture_output=True)
            if ping.returncode == 0:
                break
            time.sleep(.1)
        # A exceção localhost do MongoDB só permite criar o primeiro usuário em admin.
        subprocess.run(["docker", "exec", container, "mongo", "--quiet", "admin", "--eval",
                        "db.createUser({user:'fixture',pwd:'synthetic',roles:['userAdminAnyDatabase']})"], check=True)
        yield container, port
    finally:
        # A remoção forçada não leva os volumes anônimos da imagem, mesmo com --rm.
        subprocess.run(["docker", "rm", "-fv", container], check=True, stdout=subprocess.DEVNULL)


@pytest.fixture
def api(mongo, settings, keys, provider):
    container, port = mongo
    name = "imagery_" + uuid.uuid4().hex
    with MongoClient(f"mongodb://fixture:synthetic@127.0.0.1:{port}/admin") as admin:
        admin[name].command("createUser", "receiver", pwd="synthetic", roles=["readWrite"])
    uri = f"mongodb://receiver:synthetic@127.0.0.1:{port}/{name}?authSource={name}"
    settings["TILES_V2_MONGO_DATABASE"] = name
    Path(settings["TILES_V2_MONGO_URI_FILE"]).write_text(uri)
    app = create_app(V2Config.from_env(settings), V2Dependencies(oidc_transport=httpx.MockTransport(provider.respond)))
    with TestClient(app) as client, MongoClient(uri) as connection:
        client.headers.update(bearer(token(keys, scope="cache:read cache:write")))
        yield client, connection[name]


def make_page(*points):
    tuples = [[p[k] for k in ("index", "pointId", "lon", "lat")] for p in points]
    return dict(points=list(points), pageDigest=contract.fingerprint(["tvi-points-page-v1", tuples]))


def point(index, name):
    return dict(index=index, pointId=name, lon=-50.11111, lat=-12)


def projection(campaign, *pages, count=None):
    digests = [page["pageDigest"] for page in pages]
    count = sum(len(page["points"]) for page in pages) if count is None else count
    snapshot = contract.fingerprint(["tvi-points-v1", campaign, count, digests])
    return f"/api/v2/campaigns/{campaign}/snapshots/{snapshot}", dict(pointCount=count, pageDigests=digests)


def test_real_node_contract(api, keys):
    client, db = api
    module = Path(os.getenv("TVI_IMAGERY_MODULE", Path(__file__).resolve().parents[3] / "tvi/src/api-v2/imagery"))
    if not (module / "client.js").exists():
        pytest.skip("Cliente TVI ausente no workspace")
    script = """
const p=process.argv[1], {createImageryClient}=require(p+'/client'), {pageDigest,snapshotDigest}=require(p+'/snapshot');
const campaignId='Área/🌎', runId='run-1', calls=[];
const points=[{index:0,pointId:'ç/🌎',lon:-0,lat:1e-7},{index:Number.MAX_SAFE_INTEGER,pointId:'x',lon:0.000001,lat:-12.3456789012345}];
const page={points,pageDigest:pageDigest(points)}, manifest={pointCount:2,pageDigests:[page.pageDigest]};
const snapshotId=snapshotDigest(campaignId,manifest), base={campaignId,snapshotId,runId};
const client=createImageryClient({origin:'http://test'},{identity:{get:()=> 'test'}, transport:async (url,opts)=>{
  calls.push({url:new URL(url).pathname,method:opts.method,body:opts.body});
  if (new URL(url).pathname.includes('/revocations/')) return Response.json({campaignId,confirmation:'a'.repeat(64),state:'revoked'});
  return Response.json({...base,index:0,state:'ready',itemIds:[],configVersion:1,preparation:'incomplete',total:null,
    counts:Object.fromEntries(['pending','running','ready','failed','invalid','absent'].map(k=>[k,0]))});
}});
const configuration={source:'bdc',initialYear:2000,finalYear:2020,profile:'rgb',profiles:['rgb','nir'],configVersion:1,
zoomLevel:12,manifestPolicy:'configured-default-v2',dispatchPolicy:'point-year-v1',
bdc:{selectionRevision:1,collection:'landsat-2',selectionStrategy:'local_cloud',bufferRadiusM:100,periodPolicy:'tvi-seasonal-v1'}};
(async()=>{await client.putSnapshotPage(campaignId,snapshotId,0,page);await client.confirmSnapshot(campaignId,snapshotId,manifest);
await client.createRun({...base,kind:'generate',expectedConfigVersion:1,configuration});await client.getRun(campaignId,runId);
await client.getRun(campaignId,runId,{itemIds:['missing']});await client.getStatus(campaignId,{snapshotId,configVersion:1});
await client.revokeResources(campaignId,'a'.repeat(64),{kind:'points',ids:['ç/🌎'],expectedVersion:1});
console.log(JSON.stringify(calls))})().catch(e=>{console.error(e);process.exit(1)});
"""
    calls = json.loads(subprocess.check_output(["node", "-e", script, str(module)], text=True))
    for call in calls[:-1]:
        for _ in range(2):
            response = client.request(call["method"], call["url"], content=call.get("body"))
            assert response.status_code == 200, response.text
            assert response.json()["campaignId"] == "Área/🌎"
            assert response.headers["cache-control"] == "no-store"
    assert db.runs.count_documents({}) == 1
    assert db.runs.find_one()["configuration"]["profiles"] == ["nir", "rgb"]
    assert response.json()["preparation"] == "incomplete" and response.json()["total"] is None
    revoke = calls[-1]
    for _ in range(2):
        response = client.request(revoke["method"], revoke["url"], content=revoke["body"])
        assert response.json() == dict(campaignId="Área/🌎", confirmation="a" * 64, state="revoked")
    with pytest.raises(OperationFailure):
        db.client.archive.points.find_one()
    client.headers.update(bearer(token(keys, scope="imagery:read")))
    readiness = client.get("/api/v2/imagery/readiness")
    assert readiness.status_code == 503 and readiness.json()["snapshotImport"] is True
    assert readiness.json()["historicalReferences"] is False
    client.headers.update(bearer(token(keys, scope="cache:read")))
    assert client.put(calls[0]["url"], content=calls[0]["body"]).status_code == 403
    assert client.put(revoke["url"], content=revoke["body"]).status_code == 403
    client.headers.update(bearer(token(keys, scope="cache:write")))
    assert client.get(calls[3]["url"]).status_code == 403


def test_manifest_atomicity(api):
    client, db = api
    first, second = make_page(point(0, "a")), make_page(point(1, "b"))
    path, manifest = projection("c", first, second)
    assert client.put(path, json=manifest).status_code == 503
    assert client.put(path + "/pages/1", json=second).status_code == 200
    assert client.put(path + "/pages/1", json=first).status_code == 409
    assert client.put(path, json=manifest).status_code == 503
    assert client.put(path + "/pages/0", json=first).status_code == 200
    with ThreadPoolExecutor(6) as pool:
        responses = list(pool.map(lambda _: client.put(path, json=manifest).status_code, range(6)))
        assert 200 in responses and set(responses) <= {200, 503}
    assert client.put(path, json=manifest).status_code == 200
    assert client.put(path + "/pages/2", json=first).status_code == 409
    for pages in [(first, make_page(point(1, "a"))), (second, first), (first, second)]:
        invalid, doc = projection("x", *pages, count=3 if pages == (first, second) else 2)
        for i, page in enumerate(pages):
            assert client.put(invalid + "/pages/" + str(i), json=page).status_code == 200
        assert client.put(invalid, json=doc).status_code == 409
    assert db.snapshots.count_documents({"state": "ready"}) == 1
    assert client.put(path, content=b" " * (320 * 1024 + 1)).status_code == 413
    assert client.put(path, content=b'{"pointCount":0,"pointCount":1}').status_code == 422


def test_run_scope_retry_and_counts(api):
    client, db = api
    path, manifest = projection("c")
    snapshot = path.split("/")[-1]
    runs = "/api/v2/campaigns/c/cache/runs/"
    config = dict(source="gee", sensor="landsat", initialYear=1990, finalYear=1991, profile="rgb", profiles=["rgb"],
                  configVersion=2, zoomLevel=10, manifestPolicy="configured-default-v2", dispatchPolicy="point-year-v1")
    command = dict(campaignId="c", runId="a", kind="generate", expectedConfigVersion=2, snapshotId=snapshot, configuration=config)
    assert client.put(runs+"a", json=command).status_code == 503
    assert client.put(path, json=manifest).status_code == 200
    for run in ("a", "b"):
        assert client.put(runs+run, json=dict(command, runId=run)).status_code == 200
    assert client.put(runs+"a", json=dict(command, kind="regenerate")).status_code == 409
    scope = dict(campaignId="c", configVersion=2, snapshotId=snapshot)
    ids = [str(i) for i in range(100)]
    db.cache_items.insert_many([dict(scope, itemId=i, state="failed") for i in ids])
    db.run_items.insert_many([dict(campaignId="c", runId=r, itemId=i) for r in ("a","b") for i in ids])
    db.run_items.insert_one(dict(campaignId="other", runId="a", itemId="foreign"))
    db.cache_items.insert_one(dict(scope, configVersion=3, itemId="foreign", state="ready"))
    retry = dict(campaignId="c", runId="retry", kind="retry", expectedConfigVersion=2, targetRunId="a", itemIds=ids)
    assert client.put(runs+"retry", json=dict(retry, targetRunId="unknown")).status_code == 409
    assert client.put(runs+"retry", json=dict(retry, itemIds=ids + ["foreign"])).status_code == 422
    assert client.put(runs+"retry", json=dict(retry, itemIds=["1","foreign"])).status_code == 409
    assert client.get(runs+"retry").status_code == 404
    assert client.post(runs+"a/items/lookup", json={"itemIds":["1","foreign"]}).json()["itemIds"] == ["1"]
    assert client.put(runs+"retry", json=retry).status_code == 200
    assert client.put(runs+"retry", json=dict(retry,itemIds=list(reversed(ids)))).status_code == 200
    counts = client.get(f"/api/v2/campaigns/c/cache/status/{snapshot}/2").json()["counts"]
    assert counts == dict(failed=100, ready=0, running=0, invalid=0, absent=0, pending=0)


def test_unavailable_and_wrong_authsource(settings, keys, provider):
    from app.v2.manifest_store import Store
    from fastapi import HTTPException
    for uri in ("mongodb://a:b@127.0.0.1:1/imagery_v2?authSource=archive", "mongodb://a:b@127.0.0.1:1/imagery_v2"):
        Path(settings["TILES_V2_MONGO_URI_FILE"]).write_text(uri)
        config = V2Config.from_env(settings)
        with pytest.raises(HTTPException) as exc:
            Store(config).connect()
        assert exc.value.status_code == 503


@pytest.mark.parametrize("value", [-1, 2**53, True, 0.5])
def test_invalid_point_index(value):
    with pytest.raises(contract.HTTPException):
        contract.page(dict(pageDigest="0"*64, points=[point(value, "p")]))


@pytest.mark.parametrize("name", ["", ".", "..", "a\x7fb", "\ud800", "á"*128])
def test_invalid_point_id(name):
    with pytest.raises(contract.HTTPException):
        contract.page(dict(pageDigest="0"*64, points=[point(0, name)]))


def test_resume_after_page_content_write(api):
    client, db = api
    data = make_page(point(0, "p"))
    path, manifest = projection("resume", data)
    db.point_pages.insert_one({"_id": {"campaignId": "resume", "digest": data["pageDigest"]}, "points": data["points"]})
    assert client.put(path + "/pages/0", json=data).status_code == 200
    assert client.put(path, json=manifest).status_code == 200
    assert client.get(path.replace("/snapshots/", "/cache/status/") + "/1").status_code == 200


def test_confirm_and_extra_page_race(api):
    client, db = api
    page, extra = make_page(point(0, "p")), make_page(point(1, "extra"))
    path, manifest = projection("race", page)
    assert client.put(path+"/pages/0", json=page).status_code == 200
    with ThreadPoolExecutor(2) as pool:
        confirm = pool.submit(client.put, path, json=manifest)
        upload = pool.submit(client.put, path+"/pages/1", json=extra)
        result = (confirm.result().status_code, upload.result().status_code)
    assert result in ((200, 409), (409, 200))
    assert db.snapshots.find_one()["state"] == ("ready" if result[0] == 200 else "uploading")


def test_mongo_outage_after_connection(api, mongo):
    client, db = api
    path, manifest = projection("outage")
    assert client.put(path, json=manifest).status_code == 200
    subprocess.run(["docker", "pause", mongo[0]], check=True)
    try:
        response = client.put(path, json=manifest)
        assert response.status_code == 503
        assert "mongo" not in response.text
    finally:
        subprocess.run(["docker", "unpause", mongo[0]], check=True)
    assert client.put(path, json=manifest).status_code == 200


def test_confirmation_admission_keeps_other_campaign_readable(api, monkeypatch, provider):
    from threading import Event
    from app.v2 import manifest_store

    client, db = api
    other, empty = projection("other")
    assert client.put(other, json=empty).status_code == 200
    page = make_page(point(1, "p"))
    path, manifest = projection("slow", page)
    competing, other_manifest = projection("competing", page)
    for url in (path, competing):
        assert client.put(url+"/pages/0", json=page).status_code == 200
    started, resume = Event(), Event()
    scans = []
    original = manifest_store.validate_pages

    def delayed(db, campaign, data, renew):
        scans.append(campaign)
        started.set()
        assert resume.wait(6)
        return original(db, campaign, data, renew)

    monkeypatch.setattr(manifest_store, "validate_pages", delayed)
    replica = create_app(client.app.state.config, V2Dependencies(oidc_transport=httpx.MockTransport(provider.respond)))
    with TestClient(replica, headers=client.headers) as second, ThreadPoolExecutor(1) as pool:
        first = pool.submit(client.put, path, json=manifest)
        assert started.wait(3)
        try:
            for url, body in ((path, manifest), (competing, other_manifest)):
                response = second.put(url, json=body)
                assert response.status_code == 503 and response.headers["retry-after"] == "2"
            assert second.get(other.replace("/snapshots/", "/cache/status/") + "/1").status_code == 200
            assert scans == ["slow"]
        finally:
            resume.set()
        assert first.result().status_code == 200
    assert client.put(path, json=manifest).status_code == 200
    assert scans == ["slow"]
    assert client.put(competing, json=other_manifest).status_code == 200


def test_confirmation_renewal_and_abandoned_slot(api, monkeypatch):
    from app.v2 import manifest_store
    from fastapi import HTTPException

    _, db = api
    monkeypatch.setattr(manifest_store, "RENEW_SECONDS", 0)
    with manifest_store.confirmation_slot(db) as first:
        before = db.confirmation_slots.find_one()
        first()
        assert db.confirmation_slots.find_one()["expiresAt"] >= before["expiresAt"]
        db.confirmation_slots.update_one({}, [{"$set": {"expiresAt": "$$NOW"}}])
        with manifest_store.confirmation_slot(db) as successor:
            with pytest.raises(HTTPException) as lost:
                first(force=True)
            assert lost.value.status_code == 503
            successor(force=True)
            assert db.confirmation_slots.find_one()["owner"] != before["owner"]


def test_received_limit_is_atomic_and_replay_free(api, monkeypatch):
    client, db = api
    monkeypatch.setattr(contract, "MAX_POINTS", 2)
    pages = [make_page(point(i, str(i))) for i in range(3)]
    base, _ = projection("capped", *pages)
    assert client.put(base+"/pages/0", json=pages[0]).status_code == 200
    assert client.put(base+"/pages/0", json=pages[0]).status_code == 200
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda i: client.put(base+f"/pages/{i}", json=pages[i]).status_code, [1, 2]))
    assert sorted(results) == [200, 409]
    snapshot = db.snapshots.find_one()
    assert snapshot["receivedPoints"] == 2 and len(snapshot["pages"]) == 2
    monkeypatch.setattr(contract, "MAX_PAGE_POINTS", 1)
    path, impossible = projection("impossible", pages[0], count=2)
    assert client.put(path, json=impossible).status_code == 422


def test_resumes_upload_in_previous_counter_format(api):
    client, db = api
    pages = [make_page(point(i, str(i))) for i in range(2)]
    path, manifest = projection("prior", *pages)
    assert client.put(path + "/pages/0", json=pages[0]).status_code == 200
    db.snapshots.update_one({}, {"$unset": {"receivedPoints": ""}})
    assert client.put(path + "/pages/1", json=pages[1]).status_code == 200
    assert db.snapshots.find_one()["receivedPoints"] == 2
    assert client.put(path, json=manifest).status_code == 200


def test_permanent_duplicate_id_conflict_is_remembered(api, monkeypatch):
    from app.v2 import manifest_store

    client, db = api
    pages = [make_page(point(i, "same")) for i in range(2)]
    path, manifest = projection("duplicate", *pages)
    for index, data in enumerate(pages):
        assert client.put(path+f"/pages/{index}", json=data).status_code == 200
    assert client.put(path, json=manifest).status_code == 409
    assert db.snapshots.find_one()["state"] == "invalid"
    monkeypatch.setattr(manifest_store, "validate_pages", lambda *_: pytest.fail("Varredura repetida"))
    assert client.put(path, json=manifest).status_code == 409


def test_commands_and_status_distinguish_terminal_and_temporary_snapshots(api):
    client, db = api
    pages = [make_page(point(i, "duplicate")) for i in range(2)]
    path, manifest = projection("states", *pages)
    snapshot = path.split("/")[-1]
    base = "/api/v2/campaigns/states/cache"
    configuration = dict(source="gee", sensor="landsat", initialYear=1990, finalYear=1991,
                         profile="rgb", profiles=["rgb"], configVersion=1, zoomLevel=10,
                         manifestPolicy="configured-default-v2", dispatchPolicy="point-year-v1")

    def verify(expected):
        for kind in ("generate", "regenerate"):
            command = dict(campaignId="states", runId=kind, kind=kind, snapshotId=snapshot,
                           expectedConfigVersion=1, configuration=configuration)
            assert client.put(base+"/runs/"+kind, json=command).status_code == expected
        assert client.get(base+f"/status/{snapshot}/1").status_code == expected
        assert db.runs.count_documents({}) == 0

    verify(503)
    for index, data in enumerate(pages):
        assert client.put(path+f"/pages/{index}", json=data).status_code == 200
    verify(503)
    assert client.put(path, json=manifest).status_code == 409
    verify(409)

    ready, empty = projection("states")
    assert client.put(ready, json=empty).status_code == 200
    accepted = dict(campaignId="states", runId="accepted", kind="generate", snapshotId=ready.split("/")[-1],
                    expectedConfigVersion=1, configuration=configuration)
    assert client.put(base+"/runs/accepted", json=accepted).status_code == 200
    db.snapshots.delete_one({"_id": {"campaignId": "states", "snapshotId": accepted["snapshotId"]}})
    assert client.put(base+"/runs/accepted", json=accepted).status_code == 200
    assert db.runs.count_documents({}) == 1


def test_revocation_fences_old_runs_and_point_access_but_preserves_shared_storage(api):
    from app.v2 import references, worker
    from app.v2.preparation import EPOCH
    from app.v2.revocations import revoked
    from fastapi import HTTPException

    client, db = api
    url = "/api/v2/campaigns/alpha/revocations/" + "a" * 64
    body = {"kind": "points", "ids": ["p"], "expectedVersion": 2}
    db.references.insert_many([{"_id": "ref", "campaignId": "alpha", "pointId": "p", "state": "ready"},
                               {"_id": "other", "campaignId": "alpha", "pointId": "q", "state": "ready"}])
    db.artifacts.insert_one({"_id": "shared", "version": "immutable"})
    item = dict(campaignId="alpha", configVersion=2, pointId="p", source="bdc", availableAt=EPOCH)
    db.cache_items.insert_one(dict(item, _id="active", state="running", owner="worker"))
    db.runs.insert_one(dict(_id={"campaignId": "alpha", "runId": "run"}, preparation="pending", configVersion=2))
    assert client.put(url, json=body).status_code == client.put(url, json=body).status_code == 200
    assert client.put(url, json={**body, "ids": ["q"]}).status_code == 409
    assert revoked(db, "alpha", "p") and not revoked(db, "alpha", "q") and not revoked(db, "beta", "p")
    assert db.cache_items.update_one({"_id": "active", "owner": "worker"}, {"$set": {"state": "ready"}}).matched_count == 0
    assert db.runs.find_one()["preparation"] == "revoked"
    db.cache_items.insert_one(dict(item, _id="late", itemId="late", state="pending"))
    assert worker.claim(db, ["bdc"]) is None
    assert db.cache_items.find_one({"_id": "late"})["state"] == "revoked"
    assert db.artifacts.find_one({"_id": "shared"})["version"] == "immutable"
    with pytest.raises(HTTPException) as denied:
        references.history(db, "alpha", "p", "ref")
    assert denied.value.status_code == 404
    assert references.history(db, "alpha", "q", "other")["state"] == "ready"
