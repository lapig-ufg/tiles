import json
from datetime import datetime, timedelta, timezone
from time import monotonic
from uuid import uuid4

from fastapi import HTTPException
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from app.v2 import manifest_contract as contract
from app.v2.manifest_store import pin_configuration, require_ready_snapshot, snapshot_key
from app.v2.revocations import revoked
from app.v2.science_runtime import background_traffic

PRODUCTS = ("landsat-ndvi", "landsat-ndwi", "modis-ndvi", "modis-ndwi")
QUEUE_SLOTS = 128
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def ensure(db, campaign, point, product, data, *, publish):
    contract.fields(data, "snapshotId", "configuration")
    config = data["configuration"]
    contract.check(isinstance(config, dict))
    contract.scientific(config, config.get("configVersion"))
    snapshot = data["snapshotId"]
    contract.check(product in PRODUCTS and contract.matches(snapshot, contract.DIGEST))
    contract.check(not revoked(db, campaign, point), 404)
    require_ready_snapshot(db, campaign, snapshot)
    pages = db.snapshots.find_one({"_id": snapshot_key(campaign, snapshot)}, {"pages": 1})
    page = db.point_pages.find_one(
        {"_id.campaignId": campaign, "_id.digest": {"$in": list(pages["pages"].values())},
         "points.pointId": point}, {"points.$": 1}, max_time_ms=2500)
    contract.check(page, 404)
    pin_configuration(db, campaign, config, publish=publish)
    key = contract.fingerprint(["point-series-v1", campaign, point, product, data])
    now = datetime.now(timezone.utc)
    seed = dict(campaignId=campaign, pointId=point, product=product, initialYear=config["initialYear"],
                finalYear=config["finalYear"], configVersion=config["configVersion"], snapshotId=snapshot, state="pending", leaseUntil=EPOCH,
                coordinates=[page["points"][0][k] for k in ("lon", "lat")], deadline=now + timedelta(hours=6),
                expiresAt=now + timedelta(days=2))
    # Um pedido novo refaz a série que falhou; sem isso a falha passageira duraria até a expiração.
    db.series.delete_one({"_id": key, "campaignId": campaign, "state": "failed"})
    if not db.series.find_one({"_id": key}, {"_id": 1}):
        db.series.update_many({"slot": {"$exists": True}, "deadline": {"$lte": now}},
                             {"$set": {"state": "failed", "reason": "deadline"}, "$unset": {"owner": "", "slot": ""}})
        for offset in range(QUEUE_SLOTS):
            slot = (int(key[:8], 16) + offset) % QUEUE_SLOTS
            try:
                db.series.update_one({"_id": key}, {"$setOnInsert": dict(seed, slot=slot)}, upsert=True)
                break
            except DuplicateKeyError:
                if db.series.find_one({"_id": key}, {"_id": 1}):
                    break
        else:
            raise HTTPException(503, "Fila de séries ocupada", headers={"Retry-After": "5"})
    return read(db, campaign, point, key)


def read(db, campaign, point, key):
    db.series.update_one({"_id": key, "campaignId": campaign, "pointId": point,
                          "state": {"$in": ["pending", "running"]}, "$expr": {"$lte": ["$deadline", "$$NOW"]}},
                         {"$set": {"state": "failed", "reason": "deadline"}, "$unset": {"owner": "", "slot": ""}})
    row = db.series.find_one({"_id": key, "campaignId": campaign, "pointId": point},
                             {"state": 1, "product": 1, "configVersion": 1, "snapshotId": 1, "traces": 1, "reason": 1})
    contract.check(row and not revoked(db, campaign, point), 404)
    return dict(campaignId=campaign, pointId=point, jobId=key, source="gee",
                **{k: v for k, v in row.items() if k != "_id"})


def observations(row, source, checkpoint):
    import ee
    from app.modules import timeseries_expressions as expressions
    from app.modules.timeseries_data import process_gee_region_data, process_precipitation_data

    product = row["product"]
    build = getattr(expressions, product.replace("-", "_"))
    source.initialize()
    checkpoint()
    index, rainfall = build(*row["coordinates"], f'{row["initialYear"]}-01-01', f'{row["finalYear"] + 1}-01-01')
    result = ee.Dictionary({"index": index, "rainfall": rainfall}).getInfo()
    checkpoint()
    contract.check(isinstance(result, dict) and all(isinstance(result.get(name), list)
                   and len(result[name]) <= 65536 for name in ("index", "rainfall")), 503)
    band = product.split("-")[1].upper()
    dates, values = process_gee_region_data(result["index"], band, (0 if product == "landsat-ndvi" else -1, 1))
    rain_dates, rain = process_precipitation_data(result["rainfall"])
    return dict(dates=dates, values=values, rainDates=rain_dates, rain=rain)


def finish(row):
    from app.modules import timeseries_data as data
    from app.utils.smoothing.config import DEFAULT_METHOD, Satellite
    sensor, band = row["product"].split("-")
    smoothed = data.apply_smoothing(row["dates"], row["values"], Satellite(sensor), DEFAULT_METHOD)
    build = data.build_plotly_response if band == "ndvi" else data.build_ndwi_plotly_response
    return build(row["dates"], row["values"], smoothed, row["rainDates"], row["rain"], DEFAULT_METHOD)


def advance(db, science, stop):
    row = db.series.find_one_and_update(
        {"state": {"$in": ["pending", "running"]}, "$expr": {"$lte": ["$leaseUntil", "$$NOW"]}},
        [{"$set": {"owner": uuid4().hex, "state": "running", "leaseUntil": {"$add": ["$$NOW", 90000]}}}],
        sort=[("leaseUntil", 1), ("_id", 1)], return_document=ReturnDocument.AFTER)
    if not row:
        return False
    guard = {"_id": row["_id"], "state": "running", "owner": row["owner"]}

    def checkpoint():
        contract.check(not stop.is_set() and db.series.find_one(guard, {"_id": 1}), 503)
        contract.check(not revoked(db, row["campaignId"], row["pointId"]), 404)
        contract.check(row["deadline"].replace(tzinfo=timezone.utc) > datetime.now(timezone.utc), 503)

    from app.v2.gee_science import series_request

    budget = series_request.set((checkpoint, monotonic() + 60))
    traffic = background_traffic.set(True)
    try:
        checkpoint()
        row.update(observations(row, science.source("gee"), checkpoint))
        checkpoint()
        traces = finish(row)
        contract.check(len(json.dumps(traces, allow_nan=False).encode()) < 2 * 1024 * 1024 - 4096, 503)
        checkpoint()
        update = {"$set": {"state": "ready" if row["dates"] else "absent", "traces": traces}}
    except Exception as exc:
        if stop.is_set():
            update = {"$set": {"state": "pending", "leaseUntil": EPOCH}}
        else:
            from app.v2.references import failure_reason, retry_delay

            state = "revoked" if isinstance(exc, HTTPException) and exc.status_code == 404 else "failed"
            now = datetime.now(timezone.utc)
            expires = row["deadline"].replace(tzinfo=timezone.utc)
            reason = "configuration_unavailable" if failure_reason(exc) == "admission_policy" else "origin_unavailable"
            update = {"$set": {"state": state, "reason": "deadline" if expires <= now else reason}}
            delay = retry_delay(exc)
            if delay and row.get("attempts", 0) < 2 and delay < (expires - now).total_seconds():
                update = {"$inc": {"attempts": 1}, "$set": {"state": "pending",
                           "leaseUntil": now + timedelta(seconds=delay)}}
    finally:
        series_request.reset(budget)
        background_traffic.reset(traffic)
    update["$unset"] = {"owner": ""}
    if update["$set"]["state"] != "pending":
        update["$unset"]["slot"] = ""
    db.series.update_one(guard, update)
    return True
