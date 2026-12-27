import os
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from app.v2 import preparation, references, worker
from app.v2.artifact_store import ArtifactStore
from app.v2.coverage import center, window
from app.v2.manifest_store import status
from test_artifact_store import storage
from test_manifests import api, bearer, keys, mongo, provider, settings, token
from test_science import config, install_snapshot, link, origin


def bootstrap(api, keys):
    client, db = api
    client.headers.update(bearer(token(keys, scope="cache:read cache:write imagery:read")))
    point = dict(index=7, pointId="a", lon=0.17, lat=-0.17)
    snapshot = install_snapshot(client, "campaign", [point])
    configuration = dict(config(), initialYear=2024)
    body = dict(
        campaignId="campaign",
        snapshotId=snapshot,
        configuration=configuration,
        kind="generate",
        expectedConfigVersion=1,
        runId="run",
    )
    path = "/api/v2/campaigns/campaign/cache/runs/run"
    for _ in range(2):
        assert client.put(path, json=body).status_code == 200
    return client, db, point, snapshot, configuration


def test_restart_and_dispatch(api, keys):
    client, db, point, snap, config = bootstrap(api, keys)
    previous = db.runs.find_one()
    preparation.advance(db, previous)
    preparation.advance(db, previous)
    assert db.cache_items.count_documents({}) == preparation.PAGE_SIZE
    assert status(db, "campaign", snap, 1)["total"] is None
    while row := db.runs.find_one({"preparation": "pending"}):
        preparation.advance(db, row)
    expected = {(t["z"], t["x"], t["y"]) for t in window(point, config["zoomLevel"])}
    for period in preparation.PERIODS:
        actual = list(db.cache_items.find({"period": period}))
        assert {(r["z"], r["x"], r["y"]) for r in actual} == expected
        assert {r["profile"] for r in actual} == {config["profile"]}
    linked = link(client, "campaign", "a", snap, config)
    assert db.cache_items.find_one({"period": "WET"})["referenceId"] == linked["referenceId"]
    expected_count = len(expected) * 2
    assert db.run_items.count_documents({}) == expected_count
    progress = status(db, "campaign", snap, 1)
    assert progress["total"] == expected_count and progress["firstIncompletePoint"] == {
        "index": 7,
        "pointId": "a",
    }
    with ThreadPoolExecutor(4) as pool:
        rows = list(pool.map(lambda _: worker.claim(db, ["bdc"]), range(4)))
    ordered = list(db.cache_items.find().sort(worker.ORDER).limit(4))
    assert sorted(row["itemId"] for row in rows) == sorted(row["itemId"] for row in ordered)
    db.cache_items.update_one({"_id": ordered[0]["_id"]}, {"$set": {"availableAt": preparation.EPOCH}})
    reclaimed = worker.claim(db, ["bdc"])
    assert reclaimed["_id"] == ordered[0]["_id"] and reclaimed["owner"] != ordered[0]["owner"]


def test_worker_scientific_png(api, keys, storage, origin, monkeypatch):
    client, db, point, snap, config = bootstrap(api, keys)
    runtime = client.app.state.science
    source = origin[0]
    monkeypatch.setattr(runtime, "source", lambda _: source)
    monkeypatch.setattr(
        runtime, "artifacts", lambda: ArtifactStore(db.artifacts, storage[1], "private-imagery")
    )
    while row := db.runs.find_one({"preparation": "pending"}):
        preparation.advance(db, row)
    x, y = center(point, config["zoomLevel"])
    db.cache_items.update_many({"$nor": [{"x": x, "y": y}]}, {"$set": {"state": "invalid"}})
    row = worker.claim(db, ["bdc"])
    worker.process_item(db, runtime, row, Event())
    assert db.cache_items.find_one({"_id": row["_id"]})["state"] == "ready"
    result = client.get(
        f"/api/v2/campaigns/campaign/references/{row['referenceId']}/tiles/{row['profile']}/10/{x}/{y}.png"
    )
    assert result.is_success and result.content.startswith(b"\x89PNG")
    origin[1].clear()
    row = worker.claim(db, ["bdc"])
    worker.process_item(db, runtime, row, Event())
    assert db.cache_items.find_one({"_id": row["_id"]})["state"] == "absent"
    progress = status(db, "campaign", snap, 1)
    assert (
        progress["completedPoints"] == 0 and progress["counts"]["ready"] == progress["counts"]["absent"] == 1
    )


def test_worker_process_and_node(api, keys, storage, origin, tmp_path, monkeypatch, mongo, settings):
    import json
    import os
    import subprocess
    import sys
    from dataclasses import replace
    from http.server import BaseHTTPRequestHandler
    from pathlib import Path
    from uuid import uuid4

    from pymongo import MongoClient
    from app.modules.bdc.selection_jobs import OriginAdmission
    from test_science import server

    client, db = api
    token_value = token(keys, scope="cache:read cache:write imagery:read")
    runtime = client.app.state.science
    runtime.store.config = replace(runtime.store.config, s3_bucket="private-imagery")
    user = "origin_" + uuid4().hex
    with MongoClient(f"mongodb://fixture:synthetic@127.0.0.1:{mongo[1]}/admin") as admin:
        authority = admin[runtime.store.config.legacy_mongo_database]
        authority.command(
            "createRole",
            user,
            privileges=[
                dict(
                    resource=dict(db=authority.name, collection="bdc_origin_leases"),
                    actions=["find", "insert", "update"],
                )
            ],
            roles=[],
        )
        authority.command("createUser", user, pwd="synthetic", roles=[user])
    (tmp_path / "gate").write_text(f"mongodb://{user}:synthetic@127.0.0.1:{mongo[1]}/{authority.name}")
    (tmp_path / "token").write_text("synthetic")
    Path(settings["TILES_V2_S3_ACCESS_KEY_FILE"]).write_text("receiver")
    Path(settings["TILES_V2_S3_SECRET_KEY_FILE"]).write_text("synthetic-password")
    settings.update(
        TILES_V2_S3_BUCKET="private-imagery",
        TILES_V2_S3_ENDPOINT=storage[3],
        TILES_V2_BDC_ADMISSION_URI_FILE=str(tmp_path / "gate"),
        TILES_V2_BDC_TOKEN_FILE=str(tmp_path / "token"),
    )
    for k, v in settings.items():
        monkeypatch.setenv(k, v)
    runtime.source("bdc")
    OriginAdmission(runtime.bdc_client[authority.name].bdc_origin_leases).provision_policy()
    directory = Path(__file__).resolve().parent
    modules = Path(os.getenv("TVI_IMAGERY_MODULE", directory.parents[2] / "tvi/src/api-v2/imagery"))
    if not (modules / "client.js").exists():
        pytest.skip("Cliente TVI ausente no workspace")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def proxy(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            response = client.request(
                self.command,
                self.path,
                content=body,
                headers={"Authorization": self.headers["Authorization"]},
            )
            self.send_response(response.status_code)
            for key in ("Content-Type", "Cache-Control", "Content-Length"):
                self.send_header(key, response.headers[key])
            self.end_headers()
            self.wfile.write(response.content)

        do_GET = do_PUT = proxy

    script = """
const p=process.argv[1], o=JSON.parse(require('node:fs').readFileSync(0,'utf8'));
const client=require(p+'/client').createImageryClient({origin:process.argv[2]},{identity:{get:()=>o.token}});
const {pageDigest,snapshotDigest}=require(p+'/snapshot');
(async()=>{
const point={pointId:'local',index:2,lat:-.17,lon:.17}, campaignId='worker', pts=[point];
const page={points:pts,pageDigest:pageDigest(pts)}, manifest={pointCount:1,pageDigests:[page.pageDigest]};
const snapshotId=snapshotDigest(campaignId,manifest);
await client.putSnapshotPage(campaignId,snapshotId,0,page);await client.confirmSnapshot(campaignId,snapshotId,manifest);
const cmd={campaignId,snapshotId,runId:'process',kind:'generate',expectedConfigVersion:1,configuration:o.configuration};
await client.createRun(cmd);await client.createRun(cmd);
const opts={campaignId,snapshotId,pointId:point.pointId,configuration:o.configuration,year:2024,period:'WET'};
const r=await client.resolveReference(opts);
const deadline=Date.now()+40000;
while(Date.now()<deadline){
 const h=await client.getReference({...opts,referenceId:r.referenceId});
 const s=await client.getStatus(campaignId,{snapshotId,configVersion:1});
 if(h.state==='ready' && s.total>1 && s.counts.ready>0){
 const stream=await client.getTile({...opts,referenceId:r.referenceId,profile:o.configuration.profile,z:10,x:512,y:512});
 const chunks=[];for await(const c of stream)chunks.push(c);
 if(Buffer.concat(chunks).subarray(1,4).toString()!=='PNG')throw Error('formato');
 return;
 }
 await new Promise(resolve=>setTimeout(resolve,100));
}
throw Error('prazo');
})().catch(e=>{console.error(e);process.exit(1)});
"""
    env = dict(os.environ, PYTHONPATH=os.pathsep.join((str(directory.parents[1]), os.environ["PYTHONPATH"])))

    def start():
        return subprocess.Popen(
            [sys.executable, str(directory / "worker_process.py"), origin[0].fixture_url], env=env
        )

    worker_process = start()
    try:
        with server(Handler) as url:
            result = subprocess.run(
                ["node", "-e", script, str(modules), url],
                input=json.dumps(dict(token=token_value, configuration=dict(config(), initialYear=2024))),
                text=True,
                capture_output=True,
                timeout=50,
            )
            assert result.returncode == 0, result.stderr
        assert client.get("/api/v2/imagery/readiness", headers=bearer(token_value)).json()["sources"]["bdc"]
        old = db.references.find_one({"period": "WET"}, {"published": 1})
        db.worker_health.update_many({}, {"$set": {"sources.bdc": False}})
        assert not client.get("/api/v2/imagery/readiness", headers=bearer(token_value)).json()["sources"][
            "bdc"
        ]
        worker_process.kill()
        worker_process.wait(timeout=5)
        worker_process = start()
        from time import monotonic, sleep

        deadline = monotonic() + 15
        while db.worker_health.count_documents({}) < 2:
            assert monotonic() < deadline and worker_process.poll() is None
            sleep(0.05)
        assert db.references.find_one({"_id": old["_id"]}, {"published": 1}) == old
    finally:
        worker_process.terminate()
        worker_process.wait(timeout=20)
    assert worker_process.returncode == 0
    assert db.runs.count_documents({}) == 1 and db.worker_health.count_documents({}) <= 1


def test_transient_origin_failures_are_retried():
    import ee
    import httpx
    import requests
    from fastapi import HTTPException

    from botocore.exceptions import ClientError, EndpointConnectionError

    from app.core.gee_admission import GoogleAdmissionError
    from app.v2.artifact_store import storage_failure, unavailable

    def http_error(status):
        response = requests.Response()
        response.status_code = status
        return requests.HTTPError(response=response)

    def s3_error(status):
        return ClientError({"Error": {"Code": "x"}, "ResponseMetadata": {"HTTPStatusCode": status}}, "GetObject")

    transient = [storage_failure(EndpointConnectionError(endpoint_url="http://s3.test")),
                 storage_failure(s3_error(503)), ee.EEException("Too many concurrent aggregations"), http_error(503), http_error(429),
                 httpx.RemoteProtocolError("closed"), requests.ConnectionError(),
                 GoogleAdmissionError(2, "project_restricted")]
    assert all(references.retry_delay(error) for error in transient)
    definitive = [unavailable(), storage_failure(s3_error(404)), storage_failure(s3_error(403)), http_error(404), HTTPException(422), HTTPException(503), ValueError()]
    assert not any(references.retry_delay(error) for error in definitive)


def test_retry_cancel_regeneration_and_stale_owner(api, keys, monkeypatch):
    from fastapi import HTTPException
    from datetime import datetime, timezone

    client, db, point, snap, config = bootstrap(api, keys)
    preparation.advance(db, db.runs.find_one())
    row = worker.claim(db, ["bdc"])
    db.references.update_one({"_id": row["referenceId"]}, {"$set": {"state": "ready"}})
    runtime = client.app.state.science
    attempts = []

    def unavailable(*args):
        attempts.append(True)
        raise HTTPException(503, "Origem temporariamente indisponível", headers={"Retry-After": "12"})

    monkeypatch.setattr(references, "tile", unavailable)
    for attempt in range(1, 4):
        owner = dict(row, owner=f"attempt-{attempt}")
        db.cache_items.update_one(
            {"_id": row["_id"]},
            {
                "$set": {
                    "owner": owner["owner"],
                    "state": "running",
                    "availableAt": datetime(2099, 1, 1, tzinfo=timezone.utc),
                }
            },
        )
        owner["attempts"] = attempt - 1
        worker.process_item(db, runtime, owner, Event())
        after = db.cache_items.find_one({"_id": row["_id"]})
        assert after["attempts"] == attempt and "owner" not in after
        assert after["state"] == ("failed" if attempt == 3 else "pending")
        if attempt < 3:
            assert (
                after["availableAt"] - datetime.now(timezone.utc).replace(tzinfo=None)
            ).total_seconds() >= 10
    assert len(attempts) == 3
    command = dict(
        campaignId="campaign",
        runId="retry",
        kind="retry",
        targetRunId="run",
        expectedConfigVersion=1,
        itemIds=[row["itemId"]],
    )
    assert client.put("/api/v2/campaigns/campaign/cache/runs/retry", json=command).is_success
    retry = db.runs.find_one({"command.runId": "retry"})
    preparation.advance(db, retry)
    assert db.cache_items.find_one({"_id": row["_id"]})["state"] == "pending"
    stop = Event()
    stop.set()
    item = worker.claim(db, ["bdc"])
    worker.process_item(db, runtime, item, stop)
    assert len(attempts) == 3 and db.cache_items.find_one({"_id": item["_id"]})["state"] == "pending"

    def invalid(*args):
        raise HTTPException(409, "Configuração incompatível")

    monkeypatch.setattr(references, "tile", invalid)
    next_item = worker.claim(db, ["bdc"])
    worker.process_item(db, runtime, next_item, Event())
    record = db.cache_items.find_one({"_id": next_item["_id"]})
    assert record["state"] == "failed" and record["reason"] == "invalid_configuration"
    preparation.advance(db, retry)
    assert db.cache_items.find_one({"_id": next_item["_id"]})["state"] == "failed"
    other = worker.claim(db, ["bdc"])
    assert other["itemId"] != next_item["itemId"]
    db.cache_items.update_one({"_id": other["_id"]}, {"$set": {"owner": "successor"}})
    worker.process_item(db, runtime, other, Event())
    assert db.cache_items.find_one({"_id": other["_id"]})["owner"] == "successor"


def test_image_copies_only_runtime_sources():
    from pathlib import Path, PurePosixPath
    import fnmatch

    root = Path(__file__).resolve().parents[2]
    ignore = (root / "docker/v2/Dockerfile.dockerignore").read_text().splitlines()
    assert ignore[0] == "**"
    rules = [r.removeprefix("!") for r in ignore[1:]]
    assert len(rules) == len(set(rules)) and all(r.startswith("!") for r in ignore[1:])
    for path in rules:
        assert not PurePosixPath(path).is_absolute() and not (root / path).is_dir()
        assert list(root.glob(path))
    dockerfile = (root / "docker/v2/Dockerfile").read_text().splitlines()
    sources = {
        source
        for line in dockerfile
        if line.startswith("COPY ") and "--from=" not in line
        for source in line.split()[1:-1]
    }
    assert sources == set(rules)
    forbidden = (
        "app/.service-accounts/gee.json",
        "app/README.md",
        ".env",
        "docs/evidencia.md",
        "tests/v2/test_worker.py",
        "app/v2/.env",
        "app/core/credentials.json",
        "config/keys.pem",
    )
    assert not any(fnmatch.fnmatchcase(name, rule) for name in forbidden for rule in rules)


def test_consumers_claim_only_enabled_sources(api, keys, monkeypatch, tmp_path):
    from time import monotonic, sleep

    client, db, point, snap, config = bootstrap(api, keys)
    store = client.app.state.manifest_store
    linked = link(client, "campaign", "a", snap, config)
    gee_config = {**config, "source": "gee", "sensor": "landsat", "configVersion": 2}
    del gee_config["bdc"]
    gee_ref = link(client, "campaign", "a", snap, gee_config)
    calls = []

    class Local:
        def __init__(self, name):
            self.name = name

        def source(self, name):
            calls.append((self.name, name))
            assert name == self.name
            return self

        def select(self, *args):
            return None

        def freeze(self, *args):
            return None

    def until(check):
        deadline = monotonic() + 12
        while not check():
            assert monotonic() < deadline
            sleep(0.05)

    monkeypatch.setattr(
        worker,
        "local_capabilities",
        lambda _, science: {"sources": {name: name == science.name for name in ("gee", "bdc")}},
    )
    monkeypatch.setattr(worker, "HEARTBEAT", tmp_path / "worker-health")
    stop_gee, stop_bdc = Event(), Event()
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(worker.run, store, Local("gee"), stop_gee, 1)
        try:
            until(lambda: db.references.find_one({"_id": gee_ref["referenceId"], "state": "no_image"}))
            until(lambda: db.cache_items.count_documents({"source": "bdc"}) > 0)
            assert not db.cache_items.count_documents({"state": {"$ne": "pending"}})
            assert db.references.find_one({"_id": linked["referenceId"]})["state"] == "pending"
            second = pool.submit(worker.run, store, Local("bdc"), stop_bdc, 1)
            until(lambda: db.cache_items.count_documents({"state": "absent"}) > 0)
            until(lambda: db.references.find_one({"_id": linked["referenceId"], "state": "no_image"}))
        finally:
            stop_gee.set()
            stop_bdc.set()
        first.result()
        second.result()
    assert calls and all(owner == source for owner, source in calls)


def test_dead_thread_causes_unsuccessful_process_exit(api, settings):
    import os
    import subprocess
    import sys

    script = """
from app.v2 import entrypoint, worker
worker.run_loop = lambda *_: None
raise SystemExit(entrypoint.main())
"""
    result = subprocess.run(
        [sys.executable, "-c", script, "worker"],
        env={**os.environ, **settings},
        capture_output=True,
        timeout=20,
    )
    assert result.returncode != 0 and "thread do consumidor".encode() in result.stderr


def test_saturation_exhaustion_retains_correct_reason(api, keys, monkeypatch):
    from fastapi import HTTPException
    from app.modules.bdc.selection_jobs import OriginSaturated
    from unittest.mock import Mock
    import pytest

    client, db, point, snap, config = bootstrap(api, keys)
    ref = link(client, "campaign", "a", snap, config)
    source = Mock()
    source.select.side_effect = OriginSaturated("capacidade")
    runtime = client.app.state.science
    monkeypatch.setattr(runtime, "source", lambda _: source)
    for _ in range(3):
        with pytest.raises(HTTPException):
            references.work(db, runtime, ref["referenceId"])
        db.references.update_one({"_id": ref["referenceId"]}, {"$set": {"leaseUntil": preparation.EPOCH}})
    final = db.references.find_one({"_id": ref["referenceId"]})
    assert final["state"] == "failed" and final["attempts"] == 3 and final["reason"] == "admission_saturated"


def test_indisponibilidade_esgotada_volta_a_fila_depois_do_intervalo(api, keys, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from unittest.mock import Mock

    import pytest
    from fastapi import HTTPException

    client, db, point, snap, config = bootstrap(api, keys)
    identity = link(client, "campaign", "a", snap, config)["referenceId"]
    source = Mock()
    source.select.side_effect = HTTPException(503, headers={"Retry-After": "5"})
    runtime = client.app.state.science
    monkeypatch.setattr(runtime, "source", lambda _: source)
    for _ in range(references.MAX_ATTEMPTS):
        with pytest.raises(HTTPException):
            references.work(db, runtime, identity)
        db.references.update_one({"_id": identity}, {"$set": {"leaseUntil": preparation.EPOCH}})
    link(client, "campaign", "a", snap, config)
    assert db.references.find_one({"_id": identity})["state"] == "failed"
    db.references.update_one({"_id": identity}, {"$set": {
        "reopenAt": datetime.now(timezone.utc) - timedelta(seconds=1)}})
    link(client, "campaign", "a", snap, config)
    reopened = db.references.find_one({"_id": identity})
    assert reopened["state"] == "pending" and reopened["attempts"] == 0 and "reopenAt" not in reopened


def test_erro_inesperado_nao_encerra_o_consumidor():
    from threading import Event

    stop = Event()
    calls = []

    def action():
        calls.append(True)
        if len(calls) == 2:
            stop.set()
        raise KeyError("campo ausente")

    stop.wait = lambda _: None
    worker.run_loop(action, stop)
    assert len(calls) == 2


def test_item_que_derruba_o_consumidor_deixa_de_ser_retomado(api, keys):
    client, db, point, snap, config = bootstrap(api, keys)
    preparation.advance(db, db.runs.find_one())
    first = worker.claim(db, ["bdc"])
    for attempt in range(1, worker.MAX_ATTEMPTS):
        db.cache_items.update_one({"_id": first["_id"]}, {"$set": {"availableAt": preparation.EPOCH}})
        resumed = worker.claim(db, ["bdc"])
        assert resumed["_id"] == first["_id"] and resumed["attempts"] == attempt
    db.cache_items.update_one({"_id": first["_id"]}, {"$set": {"availableAt": preparation.EPOCH}})
    following = worker.claim(db, ["bdc"])
    assert following is None or following["_id"] != first["_id"]
    record = db.cache_items.find_one({"_id": first["_id"]})
    assert record["state"] == "failed" and record["reason"] == "consumer_interrupted"
    assert record["settledId"] and "owner" not in record


def test_referencia_que_derruba_o_consumidor_deixa_de_ser_retomada(api, keys, monkeypatch):
    client, db, point, snap, config = bootstrap(api, keys)
    identity = link(client, "campaign", "a", snap, config)["referenceId"]
    runtime = client.app.state.science
    monkeypatch.setattr(runtime, "source", lambda _: pytest.fail("a referência não deve ser processada"))
    db.references.update_one({"_id": identity}, {"$set": {
        "state": "running", "owner": "interrompido", "leaseUntil": preparation.EPOCH,
        "attempts": worker.MAX_ATTEMPTS - 1}})
    references.work(db, runtime, identity)
    record = db.references.find_one({"_id": identity})
    assert record["state"] == "failed" and record["reason"] == "consumer_interrupted"
    assert record["attempts"] == worker.MAX_ATTEMPTS and record["failureId"] and "owner" not in record


def test_preparacao_que_sempre_falha_nao_impede_as_demais(api, keys, monkeypatch, tmp_path):
    from time import monotonic, sleep

    from fastapi import HTTPException

    client, db, point, snap, config = bootstrap(api, keys)
    stuck = db.runs.find_one()
    body = dict(campaignId="campaign", snapshotId=snap, configuration=config, kind="generate",
                expectedConfigVersion=1, runId="second")
    assert client.put("/api/v2/campaigns/campaign/cache/runs/second", json=body).status_code == 200
    healthy = db.runs.find_one({"_id": {"$ne": stuck["_id"]}})
    db.runs.delete_many({})
    db.runs.insert_one(dict(stuck, _id=dict(stuck["_id"], runId="a")))
    db.runs.insert_one(dict(healthy, _id=dict(healthy["_id"], runId="b")))
    original = preparation.advance

    def advance(database, run):
        if run["_id"]["runId"] == "a":
            raise HTTPException(503, "Página de pontos ausente")
        return original(database, run)

    monkeypatch.setattr(preparation, "advance", advance)
    monkeypatch.setattr(worker, "local_capabilities", lambda *_: {"sources": {"gee": False, "bdc": False}})
    monkeypatch.setattr(worker, "HEARTBEAT", tmp_path / "worker-health")
    stop = Event()
    with ThreadPoolExecutor(1) as pool:
        running = pool.submit(worker.run, client.app.state.manifest_store, None, stop, 1)
        try:
            deadline = monotonic() + 15
            while db.runs.find_one({"_id.runId": "b"})["preparation"] != "complete":
                assert monotonic() < deadline
                sleep(0.05)
        finally:
            stop.set()
        running.result()
    assert db.runs.find_one({"_id.runId": "a"})["preparation"] == "pending"
