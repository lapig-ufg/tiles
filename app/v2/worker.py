import logging
import os
import signal
from threading import Event, Lock, Thread, local
from time import monotonic
from uuid import uuid4

from fastapi import HTTPException
from pymongo import ReturnDocument
from pymongo.errors import PyMongoError

from app.v2.revocations import revoked
from app.v2 import preparation, references
from app.v2.config import V2Config
from app.v2.capabilities import local_capabilities
from app.v2.entrypoint import HEARTBEAT
from app.v2.lease import DependencyBusy, Heartbeat, OwnershipLost
from app.v2.manifest_store import Store
from app.v2.science_runtime import Science, background_traffic

LOG = logging.getLogger(__name__)
ORDER = [(k, 1) for k in ("pointIndex", "pointId", "year", "period", "itemId")]
LEASE_MS = 90000
MAX_ATTEMPTS = references.MAX_ATTEMPTS


class Interrupted(Exception):
    pass


def claim(db, sources):
    if not sources:
        return None
    row = db.cache_items.find_one_and_update(
        {
            "source": {"$in": list(sources)},
            "state": {"$in": ["pending", "running"]},
            "$expr": {"$lte": ["$availableAt", "$$NOW"]},
        },
        [
            {
                "$set": {
                    "state": "running",
                    "owner": uuid4().hex,
                    "availableAt": {"$add": ["$$NOW", LEASE_MS]},
                    "attempts": references.counting_abandonment(),
                }
            },
            {"$unset": "waitingFor"},
        ],
        sort=ORDER,
        return_document=ReturnDocument.AFTER,
    )

    if row and revoked(db, row["campaignId"], row["pointId"], row["configVersion"]):
        db.cache_items.update_one({"_id": row["_id"], "owner": row["owner"]},
                                  {"$set": {"state": "revoked"}, "$unset": {"owner": ""}})
        return None
    if row and row["attempts"] >= MAX_ATTEMPTS:
        db.cache_items.update_one(
            {"_id": row["_id"], "owner": row["owner"]},
            {"$set": {"state": "failed", "reason": references.INTERRUPTED, "settledId": uuid4().hex},
             "$unset": {"owner": ""}},
        )
        return None
    return row


def process_item(db, science, row, stop):
    guard = {"_id": row["_id"], "owner": row["owner"], "$expr": {"$gt": ["$availableAt", "$$NOW"]}}
    lease = Heartbeat(db.cache_items, guard, "availableAt", LEASE_MS)

    def checkpoint():
        check_stop(stop)
        lease.check()

    def verify():
        check_stop(stop)
        lease.verify()

    checkpoint.verify = verify
    lease.start()
    traffic = background_traffic.set(True)
    try:
        verify()
        ref = db.references.find_one(
            {"_id": row["referenceId"]},
            {"state": 1, "leaseUntil": 1, "failureId": 1, "waitingFor": 1, "owner": 1},
        )
        if ref["state"] in ("running", "pending"):
            try:
                references.work(db, science, row["referenceId"], background=True, checkpoint=checkpoint)
            except HTTPException:
                checkpoint()
            ref = db.references.find_one(
                {"_id": row["referenceId"]},
                {"state": 1, "leaseUntil": 1, "failureId": 1, "waitingFor": 1, "owner": 1},
            )
        if ref["state"] == "running":
            raise DependencyBusy(db.references, row["referenceId"], ref, "published")
        if ref["state"] == "pending":
            dependency = ref.get("waitingFor")
            if dependency:
                collection = db[dependency["collection"]]
                field = {"artifacts": "version", "bdc_acquisitions": "result"}[collection.name]
                current = collection.find_one(
                    {"_id": dependency["key"]}, {"leaseUntil": 1, "owner": 1, field: 1}
                )
                if current and field not in current:
                    raise DependencyBusy(collection, dependency["key"], current, field)
                ref["leaseUntil"] = preparation.EPOCH
            update = {"state": "pending", "availableAt": ref["leaseUntil"]}
        elif ref["state"] == "no_image":
            update = {"state": "absent"}
        elif ref["state"] == "failed":
            update = {
                "state": "failed",
                "reason": "reference_failed",
                "referenceFailure": ref.get("failureId"),
            }
        else:
            references.tile(
                db,
                science,
                row["campaignId"],
                row["referenceId"],
                row["profile"],
                row["z"],
                row["x"],
                row["y"],
                checkpoint,
            )
            checkpoint()
            update = {"state": "ready"}
    except DependencyBusy as busy:
        busy.defer(db.cache_items, guard, "availableAt")
        return
    except (Interrupted, OwnershipLost):
        update = {"state": "pending", "availableAt": preparation.EPOCH}
    except Exception as exc:
        delay = references.retry_delay(exc)
        attempts = row.get("attempts", 0) + 1
        update = {"state": "failed", "reason": references.failure_reason(exc), "attempts": attempts}
        if delay is not None and attempts < MAX_ATTEMPTS:
            update.update(
                state="pending", availableAt={"$add": ["$$NOW", 1000 * delay]}, reason="origin_transient"
            )
    finally:
        background_traffic.reset(traffic)
        lease.close()
    if stop.is_set():
        update = {"state": "pending", "availableAt": preparation.EPOCH}
    if update["state"] in ("ready", "failed", "absent", "invalid"):
        update["settledId"] = uuid4().hex
    db.cache_items.update_one(guard, [{"$set": update}, {"$unset": "owner"}])


def run_loop(action, stop):
    while not stop.is_set():
        try:
            if action():
                continue
        except (HTTPException, PyMongoError, OSError):
            LOG.warning("Operação do consumidor temporariamente indisponível")
        except Exception:
            # Um item defeituoso não pode encerrar o consumidor, que voltaria a ele primeiro.
            LOG.exception("Falha inesperada em operação do consumidor")
        stop.wait(1)


def run(store, science, stop, concurrency):
    db = store.connect()

    sources = local_capabilities(store, science)["sources"]
    next_probe = monotonic() + 20

    def enabled():
        if monotonic() >= next_probe:
            return []
        return [name for name, available in sources.items() if available]

    def prepare():
        old = list(
            db.cache_items.find(
                {"source": {"$exists": False}, "referenceId": {"$exists": True}}, {"referenceId": 1}
            ).limit(preparation.PAGE_SIZE)
        )
        migrated = False
        for item in old:
            ref = db.references.find_one({"_id": item["referenceId"]}, {"configuration.source": 1})
            if ref:
                migrated = True
                db.cache_items.update_one(
                    {"_id": item["_id"], "source": {"$exists": False}},
                    {"$set": {"source": ref["configuration"]["source"]}},
                )
        row = db.runs.find_one({"preparation": "pending"}, sort=[("deferredAt", 1), ("_id", 1)])
        if row:
            try:
                preparation.advance(db, row)
            except Exception as exc:
                if not isinstance(exc, HTTPException) or exc.status_code not in (409, 422):
                    # Vai para o fim da fila: uma execução que sempre falha não pode reter as demais.
                    db.runs.update_one({"_id": row["_id"], "preparation": "pending"},
                                       [{"$set": {"deferredAt": "$$NOW"}}])
                    raise
                db.runs.update_one(
                    {"_id": row["_id"], "preparation": "pending"},
                    {"$set": {"preparation": "failed", "reason": "invalid_manifest"}},
                )
        return migrated or row is not None

    def interactive():
        eligible = enabled()
        if not eligible:
            return False
        row = db.references.find_one(
            {
                "configuration.source": {"$in": eligible},
                "interactive": {"$ne": False},
                "state": {"$in": ["pending", "running"]},
                "$expr": {"$lte": ["$leaseUntil", "$$NOW"]},
            },
            {"_id": 1},
        )
        if row:
            references.work(db, science, row["_id"], checkpoint=lambda: check_stop(stop))
        return row is not None

    turns = local()
    series_slot = Lock()

    def process_series():
        from app.v2.series import advance
        if not series_slot.acquire(blocking=False):
            return False
        try:
            return advance(db, science, stop)
        finally:
            series_slot.release()

    def background():
        eligible = enabled()
        if "gee" in eligible and getattr(turns, "images", 0) >= 8:
            turns.images = 0
            if process_series():
                return True
        row = claim(db, eligible)
        if row:
            process_item(db, science, row, stop)
            turns.images = getattr(turns, "images", 0) + 1
            return True
        return "gee" in eligible and process_series()

    threads = [
        Thread(target=run_loop, args=(operation, stop), daemon=True)
        for operation in [prepare, interactive, *([background] * concurrency)]
    ]
    for thread in threads:
        thread.start()
    worker_id = uuid4().hex
    try:
        while not stop.is_set() and all(t.is_alive() for t in threads):
            if monotonic() >= next_probe:
                sources = local_capabilities(store, science)["sources"]
                next_probe = monotonic() + 20
            db.worker_health.update_one(
                {"_id": worker_id},
                [{"$set": {"expiresAt": {"$add": ["$$NOW", 15000]}, "sources": sources, "pointSeries": sources["gee"]}}],
                upsert=True,
            )
            HEARTBEAT.touch(mode=0o600)
            stop.wait(5)
        if not stop.is_set():
            raise RuntimeError("Uma thread do consumidor encerrou inesperadamente")
    finally:
        stop.set()
        deadline = monotonic() + 15
        for thread in threads:
            thread.join(timeout=max(0, deadline - monotonic()))
        db.worker_health.delete_one({"_id": worker_id})
        HEARTBEAT.unlink(missing_ok=True)


def check_stop(stop):
    if stop.is_set():
        raise Interrupted()


def main():
    concurrency = int(os.getenv("TILES_V2_BACKGROUND_WORKERS", "1"))
    if not 1 <= concurrency <= 4:
        raise ValueError("Concorrência de pré-cache inválida")
    store = Store(V2Config.from_env())
    science = Science(store)
    stop = Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: stop.set())
    try:
        run(store, science, stop, concurrency)
    finally:
        science.close()
        store.close()


if __name__ == "__main__":
    main()
