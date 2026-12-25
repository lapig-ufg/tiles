import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from time import monotonic, sleep

import boto3
import httpx
import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from fastapi import HTTPException
from PIL import Image

from app.v2.artifact_store import ArtifactStore
from test_manifests import api, keys, mongo, provider, settings


def docker(*args):
    return subprocess.check_output(["docker", *args], text=True).strip()


@pytest.fixture(scope="module")
def storage():
    container = docker(
        "run",
        "-d",
        "--rm",
        "-p",
        "127.0.0.1::9000",
        "-e",
        "MINIO_ROOT_USER=synthetic",
        "-e",
        "MINIO_ROOT_PASSWORD=synthetic-password",
        "minio/minio:latest",
        "server",
        "/data",
    )
    try:
        url = "http://" + docker("port", container, "9000/tcp")

        def client(user):
            return boto3.client(
                "s3",
                endpoint_url=url,
                aws_access_key_id=user,
                aws_secret_access_key="synthetic-password",
                region_name="us-east-1",
            )

        root = client("synthetic")
        deadline = monotonic() + 15
        while True:
            try:
                root.list_buckets()
                break
            except (ClientError, EndpointConnectionError):
                if monotonic() >= deadline:
                    raise
                sleep(0.1)
        for bucket in ("private-imagery", "legacy-imagery"):
            root.create_bucket(Bucket=bucket)
        root.put_bucket_versioning(Bucket="private-imagery", VersioningConfiguration={"Status": "Enabled"})
        policy = {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Principal": {"AWS": ["*"]},
                    "Action": ["s3:GetObject"],
                    "Resource": ["arn:aws:s3:::legacy-imagery/*"],
                }
            ],
        }
        root.put_bucket_policy(Bucket="legacy-imagery", Policy=json.dumps(policy))
        root.put_object(Bucket="legacy-imagery", Key="public", Body=b"legacy")

        def mc(command):
            return docker(
                "run",
                "--rm",
                "--network",
                "container:" + container,
                "--entrypoint",
                "/bin/sh",
                "minio/mc:latest",
                "-ec",
                "mc alias set local http://localhost:9000 synthetic synthetic-password >/dev/null\n" + command,
            )

        for user, bucket in (("receiver", "private-imagery"), ("legacy-reader", "legacy-imagery")):
            permissions = {
                "Version": "2012-10-17",
                "Statement": [
                    {
                        "Effect": "Allow",
                        "Action": ["s3:ListBucket", "s3:GetBucketVersioning", "s3:GetBucketPolicy"],
                        "Resource": ["arn:aws:s3:::" + bucket],
                    },
                    {
                        "Effect": "Allow",
                        "Action": ["s3:GetObject", "s3:GetObjectVersion"]
                        + (["s3:PutObject"] if user == "receiver" else []),
                        "Resource": ["arn:aws:s3:::" + bucket + "/*"],
                    },
                ],
            }
            mc(
                "mc admin user add local "
                + user
                + " synthetic-password\n"
                + "echo '"
                + json.dumps(permissions)
                + "' >/tmp/policy.json\nmc admin policy create local "
                + user
                + " /tmp/policy.json\nmc admin policy attach local "
                + user
                + " --user "
                + user
            )
        yield root, client("receiver"), client("legacy-reader"), url
    finally:
        # A remoção forçada não leva os volumes anônimos da imagem, mesmo com --rm.
        docker("rm", "-fv", container)


def png():
    output = BytesIO()
    Image.new("RGBA", (256, 256), (33, 92, 103, 255)).save(output, format="PNG")
    return output.getvalue()


def test_private_artifact_identity(api, storage):
    _, db = api
    root, receiver, legacy, url = storage
    store = ArtifactStore(db.artifacts, receiver, "private-imagery")
    data = png()
    with ThreadPoolExecutor(4) as pool:
        assert list(pool.map(lambda _: store.get_or_create("fixture", lambda: data), range(8))) == [data] * 8
    record = db.artifacts.find_one({"_id": "fixture"})
    assert store.get_or_create("fixture", lambda: pytest.fail("origem em HIT")) == data
    assert httpx.get(url + "/legacy-imagery/public").content == b"legacy"
    assert legacy.get_object(Bucket="legacy-imagery", Key="public")["Body"].read() == b"legacy"
    assert httpx.get(url + "/private-imagery/" + record["objectKey"]).status_code == 403
    with pytest.raises(ClientError) as refused:
        legacy.get_object(Bucket="private-imagery", Key=record["objectKey"], VersionId=record["version"])
    assert refused.value.response["ResponseMetadata"]["HTTPStatusCode"] == 403
    root.delete_object(Bucket="private-imagery", Key=record["objectKey"], VersionId=record["version"])
    with pytest.raises(HTTPException) as missing:
        store.get_or_create("fixture", lambda: pytest.fail("recriação de histórico"))
    assert missing.value.status_code == 503


def test_recovers_after_object_upload_and_rejects_corruption(api, storage, monkeypatch):
    _, db = api
    root, receiver, _, _ = storage
    store = ArtifactStore(db.artifacts, receiver, "private-imagery")
    original = store.read

    def interrupted(record, checkpoint):
        raise OSError("interrupção sintética após gravação")

    monkeypatch.setattr(store, "read", interrupted)
    data = png()
    with pytest.raises(HTTPException):
        store.get_or_create("interrupted", lambda: data)
    record = db.artifacts.find_one({"_id": "interrupted"})
    assert "version" not in record and "owner" not in record
    uploaded = root.head_object(Bucket="private-imagery", Key=record["objectKey"])
    monkeypatch.setattr(store, "read", original)
    assert store.get_or_create("interrupted", lambda: pytest.fail("recomputação desnecessária")) == data
    record = db.artifacts.find_one({"_id": "interrupted"})
    assert record["version"] == uploaded["VersionId"]
    db.artifacts.update_one({"_id": "interrupted"}, {"$set": {"sha256": "0" * 64}})
    with pytest.raises(HTTPException):
        store.get_or_create("interrupted", lambda: pytest.fail("substituição de conteúdo"))


def test_rejects_undecodable_png_before_reserving_identity(api, storage):
    import struct
    import zlib

    _, db = api
    store = ArtifactStore(db.artifacts, storage[1], "private-imagery")

    def chunk(tag, body):
        return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", zlib.crc32(tag + body))

    data = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 256, 256, 8, 6, 0, 0, 0))
        + chunk(b"IDAT", b"invalid-deflate")
        + chunk(b"IEND", b"")
    )
    with pytest.raises(HTTPException):
        store.get_or_create("corrupt", lambda: data)
    row = db.artifacts.find_one({"_id": "corrupt"})
    assert "sha256" not in row and "version" not in row


def test_renews_artifact_lease_during_render(api, storage, monkeypatch):
    from threading import Event
    from datetime import datetime, timedelta, timezone
    from app.v2 import artifact_store

    _, db = api
    monkeypatch.setattr(artifact_store, "ARTIFACT_LEASE_MS", 750, raising=False)
    monkeypatch.setattr(artifact_store, "ARTIFACT_RENEW_SECONDS", 0.04, raising=False)
    store = ArtifactStore(db.artifacts, storage[1], "private-imagery")

    def render():
        initial = db.artifacts.find_one({"_id": "slow"})
        assert initial["leaseUntil"] - datetime.now(timezone.utc).replace(tzinfo=None) < timedelta(seconds=2)
        renewed = Event()
        for _ in range(20):
            if db.artifacts.find_one({"_id": "slow"})["leaseUntil"] > initial["leaseUntil"]:
                renewed.set()
                break
            renewed.wait(0.03)
        assert renewed.is_set()
        from time import sleep

        remaining = (initial["leaseUntil"] - datetime.now(timezone.utc).replace(tzinfo=None)).total_seconds()
        sleep(max(0, remaining) + 0.02)
        assert db.artifacts.find_one({"_id": "slow"})["leaseUntil"] > datetime.now(timezone.utc).replace(
            tzinfo=None
        )
        return png()

    assert store.get_or_create("slow", render) == png()


def test_expired_artifact_owner_cannot_publish_after_takeover(api, storage):
    from datetime import datetime, timezone

    _, db = api
    store = ArtifactStore(db.artifacts, storage[1], "private-imagery")

    def stale_render():
        db.artifacts.update_one(
            {"_id": "resumed"}, {"$set": {"leaseUntil": datetime(1970, 1, 1, tzinfo=timezone.utc)}}
        )
        assert store.get_or_create("resumed", png) == png()
        return png()

    with pytest.raises(HTTPException):
        store.get_or_create("resumed", stale_render)
    assert store.get_or_create("resumed", lambda: pytest.fail("origem após retomada")) == png()


@pytest.fixture
def lose_notification(monkeypatch):
    from pymongo.collection import Collection
    from pymongo.errors import AutoReconnect

    def install(source, destination, published_field):
        original = Collection.update_many
        inspected = []

        def update(collection, query, change, *args, **kwargs):
            marker = query.get("waitingFor", {})
            if marker.get("collection") == source and collection.database[source].find_one(
                {"_id": marker["key"], published_field: {"$exists": True}}, {"_id": 1}
            ):
                inspected.append(collection.name)
                if collection.name == destination and inspected.count(destination) == 1:
                    raise AutoReconnect("conteúdo reservado de diagnóstico")
            return original(collection, query, change, *args, **kwargs)

        monkeypatch.setattr(Collection, "update_many", update)
        return inspected
    return install


@pytest.mark.parametrize("miss", [False, True])
def test_slow_interactive_tile_defers_background_without_failure(api, storage, monkeypatch, lose_notification, miss, caplog):
    from threading import Event
    from app.v2 import worker
    from app.v2 import preparation

    client, db = api
    runtime = client.app.state.science
    store = ArtifactStore(db.artifacts, storage[1], "private-imagery")
    coord = dict(z=10, x=512, y=512)
    key = dict(reference="shared", profile="rgb", **coord)
    db.references.insert_one({"_id": "shared", "state": "ready"})
    db.cache_items.insert_one(dict(itemId="tile", campaignId="c", pointId="p", configVersion=1, referenceId="shared", source="bdc", profile="rgb",
                                   state="pending", availableAt=preparation.EPOCH, attempts=2, **coord))
    started, release = Event(), Event()

    def interactive_render():
        started.set()
        assert release.wait(18)
        return png()

    def same_artifact(*args):
        return store.get_or_create(key, lambda: pytest.fail("segunda renderização"), args[-1])

    monkeypatch.setattr(worker.references, "tile", same_artifact)
    seen = lose_notification("artifacts", "cache_items", "version") if miss else []
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(store.get_or_create, key, interactive_render)
        try:
            assert started.wait(5)
            worker.process_item(db, runtime, worker.claim(db, ["bdc"]), Event())
            item = db.cache_items.find_one()
            assert item["state"] == "pending" and item["attempts"] == 2
            assert item["waitingFor"]["collection"] == "artifacts" and worker.claim(db, ["bdc"]) is None
            if miss:
                db.cache_items.update_one({"_id": item["_id"]}, [{"$set": {"availableAt": {"$add": ["$$NOW", 300]}}}])
        finally:
            release.set()
        assert future.result(timeout=10) == png()
    if miss:
        assert seen == ["references", "cache_items"]
        assert db.cache_items.find_one()["waitingFor"]["collection"] == "artifacts"
        assert "notificação" in caplog.text and "conteúdo reservado" not in caplog.text
    deadline = monotonic() + 3
    while not (resumed := worker.claim(db, ["bdc"])):
        assert monotonic() < deadline
        sleep(.02)
    worker.process_item(db, runtime, resumed, Event())
    assert db.cache_items.find_one()["state"] == "ready" and db.artifacts.count_documents({}) == 1


def test_expired_dependency_resumes_without_publication(api, storage):
    from app.v2 import worker
    from app.v2.lease import DependencyBusy

    _, db = api
    key = "interrupted"
    db.artifacts.update_one({"_id": key}, [{"$set": {"objectKey": "artifacts/interrupted", "owner": "expired",
                                                     "leaseUntil": {"$add": ["$$NOW", worker.LEASE_MS]}}}], upsert=True)
    db.cache_items.insert_one(dict(_id="waiting", campaignId="c", pointId="p", configVersion=1, source="bdc", owner="consumer", state="running", attempts=2))
    DependencyBusy(db.artifacts, key, db.artifacts.find_one({"_id": key}), "version").defer(
        db.cache_items, {"_id": "waiting", "owner": "consumer"}, "availableAt")
    assert worker.claim(db, ["bdc"]) is None
    waiting = db.cache_items.find_one({"_id": "waiting"})
    assert waiting["waitingFor"] == {"collection": "artifacts", "key": key}
    assert waiting["availableAt"] == db.artifacts.find_one({"_id": key})["leaseUntil"]
    db.artifacts.update_one({"_id": key}, [{"$set": {"leaseUntil": "$$NOW"}}])
    db.cache_items.update_one({"_id": "waiting"}, [{"$set": {"availableAt": "$$NOW"}}])
    claim = worker.claim(db, ["bdc"])
    assert claim["attempts"] == 2 and "waitingFor" not in claim
    store = ArtifactStore(db.artifacts, storage[1], "private-imagery")
    assert store.get_or_create(key, png) == png()
