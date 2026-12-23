import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from threading import Lock
from time import monotonic
from uuid import uuid4

from fastapi import HTTPException
from pymongo import ASCENDING, MongoClient
from pymongo.errors import DuplicateKeyError, PyMongoError
from pymongo.uri_parser import parse_uri
from pymongo.write_concern import WriteConcern

from app.v2.revocations import revoked
from app.v2 import manifest_contract
from app.v2.manifest_contract import check, fingerprint

STATES = ("pending", "running", "ready", "failed", "invalid", "absent")


class Store:
    def __init__(self, config):
        self.config = config
        self.lock = Lock()
        self.client = None

    def connect(self):
        with self.lock:
            if self.client is not None:
                return self.database
            client = None
            try:
                with open(self.config.mongo_uri_file, "rb") as stream:
                    raw = stream.read(8193)
                if len(raw) > 8192:
                    raise ValueError
                uri = raw.decode("utf-8").strip()
                if not uri.startswith("mongodb://"):
                    raise ValueError
                parsed = parse_uri(uri)
                name = self.config.mongo_database
                options = parsed["options"]
                if (parsed["database"] != name or options.get("authSource", name) != name
                        or not parsed["username"] or not parsed["password"]
                        or {k.lower() for k in options} - {"authsource", "replicaset", "tls"}):
                    raise ValueError
                client = MongoClient(uri, connect=False, serverSelectionTimeoutMS=2000,
                                     connectTimeoutMS=2000, socketTimeoutMS=5000, waitQueueTimeoutMS=2000,
                                     maxPoolSize=24, retryWrites=False)
                db = client.get_database(name, write_concern=WriteConcern(w="majority", j=True, wtimeout=5000))
                db.revocations.create_index([("_id.campaignId", 1), ("kind", 1), ("ids", 1)])
                db.revocations.create_index([("_id.campaignId", 1), ("kind", 1), ("expectedVersion", 1)])
                db.run_items.create_index([("campaignId", ASCENDING), ("runId", ASCENDING), ("itemId", ASCENDING)], unique=True)
                db.cache_items.create_index([(k, ASCENDING) for k in ("campaignId", "snapshotId", "configVersion", "itemId")], unique=True)
                db.point_pages.create_index([("_id.campaignId", ASCENDING), ("points.pointId", ASCENDING), ("_id.digest", ASCENDING)])
                db.runs.create_index([("preparation", ASCENDING), ("_id", ASCENDING)])
                db.cache_items.create_index([(k, 1) for k in ("state", "pointIndex", "pointId", "year", "period", "itemId", "availableAt")])
                db.cache_items.create_index([(k, 1) for k in ("source", "state", "pointIndex", "pointId", "year", "period", "itemId", "availableAt")])
                db.cache_items.create_index("waitingFor", sparse=True)
                db.references.create_index("waitingFor", sparse=True)
                db.references.create_index([("configuration.source", 1), ("state", 1), ("interactive", 1), ("leaseUntil", 1)])
                db.series.create_index([("state", 1), ("leaseUntil", 1), ("_id", 1)])
                db.series.create_index("slot", unique=True, sparse=True)
                db.series.create_index("expiresAt", expireAfterSeconds=0)
                db.worker_health.create_index("expiresAt", expireAfterSeconds=0)
                db.references.create_index([("interactive", 1), ("state", 1), ("leaseUntil", 1)])
                db.runs.create_index([(k, 1) for k in ("_id.campaignId", "snapshotId", "configVersion", "preparation", "command.kind")])
                self.database = db
                self.client = client
                return db
            except (ValueError, OSError, PyMongoError):
                if client is not None:
                    client.close()
                raise HTTPException(503, "Armazenamento indisponível") from None

    def available(self):
        try:
            self.connect().command("ping")
            return True
        except (HTTPException, PyMongoError):
            return False

    def close(self):
        if self.client is not None:
            self.client.close()


def revoke_resources(db, campaign, token, data):
    from app.v2.revocations import apply

    apply(db, campaign, token, data)


def immutable(collection, key, doc):
    try:
        collection.insert_one(dict(doc, _id=key))
    except DuplicateKeyError:
        existing = collection.find_one({"_id": key})
        check(existing is not None, 503)
        check(all(existing.get(k) == v for k, v in doc.items()), 409)


def pin_configuration(db, campaign, config, *, publish):
    """Fixa a configuração da versão ou, sem direito de publicar, exige que seja a já fixada."""
    key = {"campaignId": campaign, "configVersion": config["configVersion"]}
    if publish:
        immutable(db.configurations, key, {"configuration": config})
        return
    pinned = db.configurations.find_one({"_id": key}, {"configuration": 1})
    check(pinned is not None and pinned["configuration"] == config, 409)


def snapshot_key(campaign, snapshot):
    return {"campaignId": campaign, "snapshotId": snapshot}


LEASE_MS = 30_000
RENEW_SECONDS = 5


@contextmanager
def confirmation_slot(db):
    # Uma concessão no banco exclusivo limita as varreduras de todas as réplicas.
    owner = uuid4().hex
    key = "snapshot-confirmation"
    expiry = {"$add": ["$$NOW", LEASE_MS]}
    try:
        db.confirmation_slots.update_one({"_id": key}, {"$setOnInsert": {"expiresAt": datetime(1970, 1, 1, tzinfo=timezone.utc)}},
                                         upsert=True)
    except DuplicateKeyError:
        pass
    eligible = {"_id": key, "$expr": {"$lte": ["$expiresAt", "$$NOW"]}}
    claim = db.confirmation_slots.update_one(eligible, [{"$set": {"owner": owner, "expiresAt": expiry}}])
    if not claim.matched_count:
        raise HTTPException(503, "Confirmação em andamento", headers={"Retry-After": "2"})
    try:
        last = monotonic()

        def renew(force=False):
            nonlocal last
            if force or monotonic() - last >= RENEW_SECONDS:
                result = db.confirmation_slots.update_one(
                    {"_id": key, "owner": owner, "$expr": {"$gt": ["$expiresAt", "$$NOW"]}},
                    [{"$set": {"expiresAt": expiry}}])
                check(result.matched_count, 503)
                last = monotonic()

        yield renew
    finally:
        db.confirmation_slots.update_one({"_id": key, "owner": owner},
                                         [{"$set": {"expiresAt": "$$NOW"}}, {"$unset": "owner"}])


def received_points(db, key, current):
    if "receivedPoints" in current:
        return current["receivedPoints"]
    # Projeções em importação no formato anterior já podem conter páginas imutáveis.
    with confirmation_slot(db) as renew:
        current = db.snapshots.find_one({"_id": key})
        if "receivedPoints" in current:
            return current["receivedPoints"]
        count = 0
        for digest in current["pages"].values():
            renew()
            stored = db.point_pages.find_one({"_id": {"campaignId": key["campaignId"], "digest": digest}},
                                             {"points.index": 1})
            check(stored is not None, 503)
            count += len(stored["points"])
            check(count <= manifest_contract.MAX_POINTS, 409)
        renew(force=True)
        result = db.snapshots.update_one({"_id": key, "pages": current["pages"], "receivedPoints": {"$exists": False}},
                                         {"$set": {"receivedPoints": count}})
        check(result.matched_count, 503)
        return count


def gate(db, key):
    try:
        db.snapshots.update_one({"_id": key}, {"$setOnInsert": {"state": "uploading", "pages": {}, "receivedPoints": 0}}, upsert=True)
    except DuplicateKeyError:
        pass


def put_page(db, campaign, snapshot, index, data):
    check(not revoked(db, campaign), 409)
    key = snapshot_key(campaign, snapshot)
    digest = data["pageDigest"]
    field = f"pages.{index}"
    gate(db, key)
    existing = db.snapshots.find_one({"_id": key}, {field: 1, "state": 1, "receivedPoints": 1})
    previous = existing.get("pages", {}).get(str(index))
    if previous is None:
        check(existing["state"] == "uploading", 409)
        size = len(data["points"])
        maximum = manifest_contract.MAX_POINTS - size
        check(received_points(db, key, existing) <= maximum, 409)
        immutable(db.point_pages, {"campaignId": campaign, "digest": digest}, {"points": data["points"]})
        changed = db.snapshots.update_one({"_id": key, "state": "uploading", field: {"$exists": False},
                                           "receivedPoints": {"$lte": maximum}},
                                          {"$set": {field: digest}, "$inc": {"receivedPoints": size}})
        if changed.matched_count:
            return
        existing = db.snapshots.find_one({"_id": key}, {field: 1})
        previous = existing.get("pages", {}).get(str(index))
    check(previous == digest, 409)


def confirm(db, campaign, snapshot, data):
    check(not revoked(db, campaign), 409)
    key = snapshot_key(campaign, snapshot)
    gate(db, key)
    current = db.snapshots.find_one({"_id": key})
    if current["state"] == "ready":
        return
    check(current["state"] == "uploading", 409)
    expected = {str(i): d for i, d in enumerate(data["pageDigests"])}
    pages = current["pages"]
    check(all(expected.get(i) == d for i, d in pages.items()), 409)
    check(len(pages) == len(expected), 503)
    check(received_points(db, key, current) == data["pointCount"], 409)
    with confirmation_slot(db) as renew:
        latest = db.snapshots.find_one({"_id": key}, {"state": 1, "receivedPoints": 1})
        if latest["state"] == "ready":
            return
        check(latest["state"] == "uploading" and latest["receivedPoints"] == data["pointCount"], 409)
        try:
            validate_pages(db, campaign, data, renew)
        except HTTPException as exc:
            if exc.status_code == 409:
                renew(force=True)
                db.snapshots.update_one({"_id": key, "state": "uploading", "pages": pages},
                                        {"$set": {"state": "invalid"}})
            raise
        renew(force=True)
        changed = db.snapshots.update_one({"_id": key, "state": "uploading", "pages": pages},
                                          {"$set": {"state": "ready", "pointCount": data["pointCount"]}})
        if not changed.matched_count:
            check(db.snapshots.find_one({"_id": key, "state": "ready"}, {"_id": 1}), 409)


def validate_pages(db, campaign, data, renew):
    count, previous = 0, -1
    # O banco temporário limita a memória usada para detectar repetições entre páginas.
    seen = sqlite3.connect("")
    try:
        seen.execute("CREATE TABLE ids (name TEXT PRIMARY KEY) WITHOUT ROWID")
        for digest in data["pageDigests"]:
            renew()
            result = db.point_pages.find_one({"_id": {"campaignId": campaign, "digest": digest}})
            check(result is not None, 503)
            points = result["points"]
            check(points[0]["index"] > previous, 409)
            previous = points[-1]["index"]
            seen.executemany("INSERT INTO ids VALUES (?)", ((p["pointId"],) for p in points))
            count += len(points)
    except sqlite3.IntegrityError:
        raise HTTPException(409, "Identificador de ponto repetido") from None
    except sqlite3.Error:
        raise HTTPException(503, "Validação temporariamente indisponível") from None
    finally:
        seen.close()
    check(count == data["pointCount"], 409)


def get_run(db, campaign, run, missing=404):
    row = db.runs.find_one({"_id": {"campaignId": campaign, "runId": run}})
    check(row is not None and not revoked(db, campaign, version=row["configVersion"]), missing)
    return row


def membership(db, campaign, run, ids, origin=None):
    origin = origin or get_run(db, campaign, run)
    members = [row["itemId"] for row in db.run_items.find(
        {"campaignId": campaign, "runId": run, "itemId": {"$in": ids}}, {"_id": 0, "itemId": 1})]
    scope = dict(campaignId=campaign, snapshotId=origin["snapshotId"], configVersion=origin["configVersion"])
    return sorted(row["itemId"] for row in db.cache_items.find(
        dict(scope, itemId={"$in": members}), {"_id": 0, "itemId": 1}))


def require_ready_snapshot(db, campaign, snapshot):
    record = db.snapshots.find_one({"_id": snapshot_key(campaign, snapshot)}, {"state": 1})
    check(record is not None, 503)
    check(record["state"] != "invalid", 409)
    check(record["state"] == "ready", 503)


def create_run(db, campaign, run, data):
    check(not revoked(db, campaign, version=data["expectedConfigVersion"]), 409)
    key = {"campaignId": campaign, "runId": run}
    identity = fingerprint(data)
    existing = db.runs.find_one({"_id": key}, {"identity": 1})
    if existing:
        check(identity == existing["identity"], 409)
        return
    version = data["expectedConfigVersion"]
    if data["kind"] == "retry":
        origin = get_run(db, campaign, data["targetRunId"], missing=409)
        check(origin["configVersion"] == version, 409)
        check(membership(db, campaign, data["targetRunId"], data["itemIds"], origin) == data["itemIds"], 409)
        config, snapshot = origin["configuration"], origin["snapshotId"]
    else:
        config, snapshot = data["configuration"], data["snapshotId"]
        require_ready_snapshot(db, campaign, snapshot)
        immutable(db.configurations, {"campaignId": campaign, "configVersion": version}, {"configuration": config})
    doc = dict(command=data, identity=identity, configuration=config, snapshotId=snapshot, configVersion=version,
               state="accepted", preparation="pending")
    try:
        db.runs.insert_one(dict(doc, _id=key))
    except DuplicateKeyError:
        existing = db.runs.find_one({"_id": key}, {"identity": 1})
        check(existing and existing["identity"] == identity, 409)


def status(db, campaign, snapshot, version):
    check(not revoked(db, campaign, version=version), 404)
    require_ready_snapshot(db, campaign, snapshot)
    scope = dict(campaignId=campaign, snapshotId=snapshot, configVersion=version)
    counts = dict.fromkeys(STATES, 0)
    complete = db.runs.find_one({"_id.campaignId": campaign, "snapshotId": snapshot, "configVersion": version,
                                 "preparation": "complete", "command.kind": {"$in": ["generate", "regenerate"]}}, {"_id": 1})
    groups = db.cache_items.aggregate([
        {"$match": scope},
        {"$group": {"_id": {"index": "$pointIndex", "pointId": "$pointId"}, "expected": {"$max": "$pointTotal"},
                    **{state: {"$sum": {"$cond": [{"$eq": ["$state", state]}, 1, 0]}} for state in STATES}}},
        {"$project": {**dict.fromkeys(STATES, 1), "complete": {"$eq": ["$expected", {"$add": ["$ready", "$absent"]}]}}},
        {"$facet": {
            "summary": [{"$group": {"_id": None, **{state: {"$sum": "$" + state} for state in STATES},
                                    "completed": {"$sum": {"$cond": ["$complete", 1, 0]}},
                                    "lastIndex": {"$max": "$_id.index"}}}],
            "next": [{"$match": {"complete": False}}, {"$sort": {"_id.index": 1}}, {"$limit": 1}]
        }}
    ], allowDiskUse=True)
    progress = next(groups)
    summary = next(iter(progress["summary"]), {})
    counts.update({state: summary.get(state, 0) for state in STATES})
    first = next((p["_id"] for p in progress["next"]), None)
    if first is None and not complete:
        first = next_projected_point(db, campaign, snapshot, summary.get("lastIndex", -1))
    return dict(scope, counts=counts, preparation="complete" if complete else "incomplete",
                total=sum(counts.values()) if complete else None, completedPoints=summary.get("completed", 0),
                firstIncompletePoint=first)


def next_projected_point(db, campaign, snapshot, index):
    pages = db.snapshots.find_one({"_id": snapshot_key(campaign, snapshot)}, {"pages": 1})["pages"]
    low, high = 0, len(pages)
    while low < high:
        middle = (low + high) // 2
        key = {"campaignId": campaign, "digest": pages[str(middle)]}
        last = db.point_pages.find_one({"_id": key}, {"points": {"$slice": -1}})
        if last["points"][0]["index"] <= index:
            low = middle + 1
        else:
            high = middle
    if low < len(pages):
        key = {"campaignId": campaign, "digest": pages[str(low)]}
        following = db.point_pages.find_one({"_id": key}, {"points": {"$elemMatch": {"index": {"$gt": index}}}})
        return {k: following["points"][0][k] for k in ("index", "pointId")}
    return None
