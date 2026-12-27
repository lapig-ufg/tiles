import json
from datetime import date, datetime, timezone
from time import monotonic
from uuid import uuid4

from fastapi import HTTPException
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from app.v2.revocations import revoked
from app.v2 import manifest_contract as contract
from app.v2.coverage import center, window
from app.v2.lease import DependencyBusy, Heartbeat, verify_checkpoint, wake_waiters
from app.v2.manifest_store import immutable, pin_configuration, require_ready_snapshot, snapshot_key

MAX_DERIVED_REGIONS = 4
MAX_DERIVED_VIEWS = 16
MAX_DERIVED_REGION_LOOKUPS = 32

EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
MAX_ATTEMPTS = 3
REOPEN_AFTER_MS = 15 * 60 * 1000
INTERRUPTED = "consumer_interrupted"


def resolve(db, campaign, point_id, key, data, *, publish):
    contract.check(not revoked(db, campaign, point_id), 404)
    config = data["configuration"]
    digest = contract.fingerprint(data)
    binding = {"campaignId": campaign, "pointId": point_id, "key": key}
    existing = db.resolutions.find_one({"_id": binding})
    if existing:
        contract.check(existing["digest"] == digest, 409)
        reopen_transient(db, existing["referenceId"])
        return history(db, campaign, point_id, existing["referenceId"])
    require_ready_snapshot(db, campaign, data["snapshotId"])
    snapshot = db.snapshots.find_one({"_id": snapshot_key(campaign, data["snapshotId"])}, {"pages": 1})
    digests = list(snapshot["pages"].values())
    page = db.point_pages.find_one(
        {"_id.campaignId": campaign, "_id.digest": {"$in": digests}, "points.pointId": point_id},
        {"points.$": 1},
        max_time_ms=2500,
    )
    contract.check(page is not None, 404)
    pin_configuration(db, campaign, config, publish=publish)
    point = {k: page["points"][0][k] for k in ("lat", "lon")}
    period = {k: data[k] for k in ("year", "period", "month") if k in data}
    identity = ensure_reference(db, campaign, point_id, point, period, config, interactive=True)
    immutable(
        db.resolutions, binding, {"digest": digest, "snapshotId": data["snapshotId"], "referenceId": identity}
    )
    return history(db, campaign, point_id, identity)


def ensure_reference(db, campaign, point_id, point, period, config, *, interactive):
    identity = contract.fingerprint(["tvi-reference-v1", campaign, point_id, point, period, config])
    seed = {
        "interactive": interactive,
        "point": point,
        "campaignId": campaign,
        "pointId": point_id,
        **period,
        "configuration": config,
        "state": "pending",
        "leaseUntil": EPOCH,
    }
    try:
        db.references.update_one({"_id": identity}, {"$setOnInsert": seed}, upsert=True)
    except DuplicateKeyError:
        pass
    if interactive:
        db.references.update_one({"_id": identity, "interactive": {"$ne": True}}, {"$set": {"interactive": True}})
    return identity


def reopen_transient(db, identity):
    """Indisponibilidade da origem não é resultado: a referência volta à fila depois do intervalo."""
    db.references.update_one(
        {"_id": identity, "state": "failed", "$expr": {"$lte": ["$reopenAt", "$$NOW"]},
         "reopenAt": {"$exists": True}},
        [{"$set": {"state": "pending", "attempts": 0, "leaseUntil": EPOCH}}, {"$unset": "reopenAt"}],
    )


def derived_identity(root_id, z, coords):
    return contract.fingerprint(["tvi-derived-gee-v1", root_id, z, [list(pair) for pair in sorted(coords)]])


def require_derivation(z, coords):
    from app.modules.bdc.catalog import tile_region

    keys = {tile_region(x, y, z)[0] for x, y in coords}
    contract.check(len(keys) <= MAX_DERIVED_REGIONS, 404)
    raise HTTPException(409, {"code": "derived_reference_required"})


def derive(db, campaign, point_id, root_id, data):
    contract.check(not revoked(db, campaign, point_id), 404)
    from app.modules.bdc.catalog import tile_region

    root = db.references.find_one({"_id": root_id, "campaignId": campaign, "pointId": point_id})
    contract.check(root is not None, 404)
    config = root["configuration"]
    contract.check("rootId" not in root and config["source"] == "gee" and root["state"] == "ready", 409)
    contract.fields(data, "zoom", "tiles")
    z, coords = data["zoom"], data["tiles"]
    contract.check(contract.integer(z, config["zoomLevel"], min(18, config["zoomLevel"] + 6)))
    contract.check(isinstance(coords, list) and 0 < len(coords) <= 256)
    size = 1 << z
    allowed = {(t["x"], t["y"]) for t in window(root["point"], z)}
    contract.check(all(isinstance(c, list) and len(c) == 2 and all(type(v) is int for v in c)
                       and all(0 <= v < size for v in c) for c in coords))
    unique = set(map(tuple, coords))
    xs, ys = {x for x, _ in unique}, {y for _, y in unique}
    contract.check(len(unique) == len(coords) == len(xs) * len(ys) and max(ys) - min(ys) + 1 == len(ys)
                   and sum((x + 1) % size not in xs for x in xs) == 1)
    contract.check(unique <= allowed or center(root["point"], z) in unique)
    coords = sorted(unique)
    frozen = json.loads(root["recipe"])
    requested = {tile_region(x, y, z)[0] for x, y in coords}
    missing = requested.difference(frozen["acquisition"]["regions"])
    if len(requested) > MAX_DERIVED_REGIONS:
        raise HTTPException(422, {"code": "derived_viewport_invalid"})
    contract.check(not unique <= allowed or missing, 409)
    coords = [list(pair) for pair in coords]
    identity = derived_identity(root_id, z, coords)
    budget = db.derived_budgets
    try:
        budget.update_one({"_id": root_id}, {"$setOnInsert": {"views": [], "lookups": 0}}, upsert=True)
    except DuplicateKeyError:
        pass
    admission = budget.update_one(
        {"_id": root_id, "views": {"$ne": identity}, "lookups": {"$lte": MAX_DERIVED_REGION_LOOKUPS - len(missing)},
         "$expr": {"$lt": [{"$size": "$views"}, MAX_DERIVED_VIEWS]}},
        {"$push": {"views": identity}, "$inc": {"lookups": len(missing)}},
    )
    if not admission.matched_count and not budget.find_one({"_id": root_id, "views": identity}, {"_id": 1}):
        raise HTTPException(409, {"code": "derived_budget_exhausted"})
    seed = {k: root[k] for k in ("point", "campaignId", "pointId", "year", "period", "month", "configuration") if k in root}
    seed.update(rootId=root_id, derivedZoom=z, derivedTiles=coords, state="pending", interactive=True, leaseUntil=EPOCH)
    try:
        db.references.update_one({"_id": identity}, {"$setOnInsert": seed}, upsert=True)
    except DuplicateKeyError:
        pass
    return history(db, campaign, point_id, identity)


def history(db, campaign, point_id, identity):
    found = db.references.find_one(
        {"_id": identity, "campaignId": campaign, "pointId": point_id}, {"state": 1, "published": 1, "rootId": 1}
    )
    contract.check(found is not None and not revoked(db, campaign, point_id), 404)
    return {
        "campaignId": campaign,
        "pointId": point_id,
        "referenceId": identity,
        "state": found["state"],
        **({"rootId": found["rootId"]} if "rootId" in found else {}),
        **found.get("published", {}),
    }


def artifact(science, row, frozen, profile, z, x, y, checkpoint):
    key = {"reference": row["_id"], "profile": profile, "z": z, "x": x, "y": y}

    def render():
        return science.source(row["configuration"]["source"]).render(frozen, profile, z, x, y, checkpoint)

    return science.artifacts().get_or_create(key, render, checkpoint)


def retry_delay(exc):
    import math
    import ee
    import httpx
    import requests
    from email.utils import parsedate_to_datetime
    from app.core.gee_admission import GoogleAdmissionError
    from app.modules.bdc.selection_jobs import OriginSaturated
    from app.v2.bdc_science import OriginResponsePaused

    if isinstance(exc, (httpx.TransportError, requests.ConnectionError, requests.Timeout, OriginSaturated)):
        return 2
    # O SDK usa a mesma exceção para expressão inválida e indisponibilidade; o limite de tentativas
    # encerra as definitivas.
    if isinstance(exc, ee.EEException):
        return 5
    if isinstance(exc, requests.HTTPError):
        status = exc.response.status_code if exc.response is not None else 503
        return 5 if status == 429 or status >= 500 else None
    if isinstance(exc, GoogleAdmissionError) and exc.reason in ("saturated", "cooldown", "rate", "concurrency",
                                                                "local_queue", "coordinator_unavailable",
                                                                "project_restricted"):
        return max(1, math.ceil(exc.retry_after))
    if isinstance(exc, OriginResponsePaused):
        header = exc.retry_after or "5"
    elif isinstance(exc, HTTPException) and exc.status_code in (429, 503) and exc.headers:
        header = exc.headers.get("Retry-After")
    else:
        return None
    if not isinstance(header, str):
        return None
    if header.isascii() and header.isdigit():
        return max(1, int(header)) if len(header) <= 8 else None
    try:
        return max(1, math.ceil((parsedate_to_datetime(header) - datetime.now(timezone.utc)).total_seconds()))
    except (ValueError, TypeError, OverflowError):
        return None


def failure_reason(exc):
    from app.core.gee_admission import GoogleAdmissionError
    from app.modules.bdc.local_quality import CandidateLimitExceeded, IncompleteCatalogError, SelectionDeadlineExceeded
    from app.modules.bdc.selection_jobs import OriginBusy, OriginSaturated
    from app.modules.bdc.transport import ServicePaused
    if isinstance(exc, OriginSaturated):
        return "admission_saturated"
    if (isinstance(exc, GoogleAdmissionError) and exc.reason == "policy_mismatch") or isinstance(exc, OriginBusy):
        return "admission_policy"
    if isinstance(exc, (CandidateLimitExceeded, SelectionDeadlineExceeded)):
        return "science_budget"
    if isinstance(exc, IncompleteCatalogError):
        return "catalog_incomplete"
    if isinstance(exc, ServicePaused):
        return "origin_paused"
    if isinstance(exc, HTTPException) and exc.status_code in (409, 422):
        return "invalid_configuration"
    return "science_failed"


def work(db, science, identity, *, background=False, checkpoint=lambda: None):
    from app.v2.science_runtime import background_traffic

    token = background_traffic.set(background)
    try:
        return process(db, science, identity, checkpoint)
    finally:
        background_traffic.reset(token)


def bdc_recipe(db, source, row, renew):
    config = row["configuration"]
    key = contract.fingerprint(
        [
            "bdc-local-quality-v1",
            row["campaignId"],
            row["pointId"],
            row["point"],
            row["year"],
            row["period"],
            config["bdc"],
        ]
    )
    try:
        db.bdc_acquisitions.update_one({"_id": key}, {"$setOnInsert": {"leaseUntil": EPOCH}}, upsert=True)
    except DuplicateKeyError:
        pass
    saved = db.bdc_acquisitions.find_one({"_id": key})
    if "result" not in saved:
        owner = uuid4().hex
        guard = {"_id": key, "owner": owner, "$expr": {"$gt": ["$leaseUntil", "$$NOW"]}}
        claimed = db.bdc_acquisitions.update_one(
            {"_id": key, "result": {"$exists": False}, "$expr": {"$lte": ["$leaseUntil", "$$NOW"]}},
            [{"$set": {"owner": owner, "leaseUntil": {"$add": ["$$NOW", 90000]}}}],
        )
        if claimed.matched_count:
            last = monotonic()

            def check():
                nonlocal last
                renew()
                if monotonic() - last >= 5:
                    renewed = db.bdc_acquisitions.update_one(
                        guard, [{"$set": {"leaseUntil": {"$add": ["$$NOW", 90000]}}}]
                    )
                    contract.check(renewed.matched_count, 503)
                    last = monotonic()

            try:
                selected = source.select(config, row["point"], row["year"], row["period"], check)
                encoded = json.dumps(selected, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
                contract.check(len(encoded.encode()) <= 4 * 1024 * 1024, 503)
                published = db.bdc_acquisitions.update_one(
                    guard, {"$set": {"result": encoded}, "$unset": {"owner": ""}}
                )
                contract.check(published.matched_count, 503)
            finally:
                db.bdc_acquisitions.update_one(
                    {"_id": key, "owner": owner}, {"$set": {"leaseUntil": EPOCH}, "$unset": {"owner": ""}}
                )
                wake_waiters(db.bdc_acquisitions, key)
        saved = db.bdc_acquisitions.find_one({"_id": key})
        if "result" not in saved:
            raise DependencyBusy(db.bdc_acquisitions, key, saved, "result")
    selected = json.loads(saved["result"])
    if selected is None:
        return None
    return source.freeze(config, row["point"], row["year"], row["period"], None, renew, selected=selected)


def presentation(frozen):
    result = {}
    dates = frozen["acquisition"].get("dates", {})
    for name, raw in (("sceneDate", frozen.get("sceneDate")), ("periodStart", dates.get("dtStart")),
                      ("periodEnd", dates.get("dtEnd"))):
        if isinstance(raw, str):
            try:
                result[name] = date.fromisoformat(raw).isoformat()
            except ValueError:
                pass
    for name, key in (("localCloudPct", "cloud_pct"), ("localUnusablePct", "unusable_pct")):
        value = frozen.get("metrics", {}).get(key)
        if type(value) in (int, float) and 0 <= value <= 100:
            result[name] = value
    return result


def counting_abandonment():
    """Tentativas ao assumir um trabalho.

    Concessão vencida com o estado ainda em execução indica consumidor que morreu sem registrar a
    tentativa, por exemplo por falta de memória.
    """
    return {"$add": [{"$ifNull": ["$attempts", 0]}, {"$cond": [{"$eq": ["$state", "running"]}, 1, 0]}]}


def process(db, science, identity, checkpoint=lambda: None):
    owner = uuid4().hex
    eligible = {
        "_id": identity,
        "state": {"$in": ["pending", "running"]},
        "$expr": {"$lte": ["$leaseUntil", "$$NOW"]},
    }
    row = db.references.find_one_and_update(
        eligible,
        [
            {"$set": {"owner": owner, "state": "running", "leaseUntil": {"$add": ["$$NOW", 90000]},
                      "attempts": counting_abandonment()}},
            {"$unset": "waitingFor"},
        ],
        return_document=ReturnDocument.AFTER,
    )
    if row is None:
        return
    if revoked(db, row["campaignId"], row["pointId"]):
        db.references.update_one({"_id": identity, "owner": owner}, {"$set": {"state": "revoked"}, "$unset": {"owner": ""}})
        return
    if row["attempts"] >= MAX_ATTEMPTS:
        db.references.update_one(
            {"_id": identity, "owner": owner},
            {"$set": {"state": "failed", "failureId": uuid4().hex, "reason": INTERRUPTED, "leaseUntil": EPOCH},
             "$unset": {"owner": ""}},
        )
        wake_waiters(db.references, identity)
        return
    guard = {"_id": identity, "owner": owner, "$expr": {"$gt": ["$leaseUntil", "$$NOW"]}}
    heartbeat = Heartbeat(db.references, guard, "leaseUntil", 90000)
    heartbeat.start()
    last = monotonic()

    def renew(force=False):
        nonlocal last
        checkpoint()
        heartbeat.check()
        if force or monotonic() - last >= 5:
            verify_checkpoint(checkpoint)
            claim = db.references.update_one(guard, [{"$set": {"leaseUntil": {"$add": ["$$NOW", 90000]}}}])
            contract.check(claim.matched_count, 503)
            last = monotonic()

    renew.verify = lambda: renew(True)

    def finish(state, **values):
        renew(True)
        contract.check(
            db.references.update_one(
                guard, {"$set": {"state": state, **values, "leaseUntil": EPOCH}, "$unset": {"owner": ""}}
            ).matched_count,
            503,
        )

    try:
        config = row["configuration"]
        if "recipe" in row:
            frozen = json.loads(row["recipe"])
        else:
            source = science.source(config["source"])
            if "rootId" in row:
                parent = db.references.find_one({"_id": row["rootId"], "state": "ready"}, {"recipe": 1})
                contract.check(parent is not None, 503)
                tiles = [{"x": x, "y": y, "z": row["derivedZoom"]} for x, y in row["derivedTiles"]]
                frozen = source.derive(json.loads(parent["recipe"]), tiles, renew)
            elif config["source"] == "bdc":
                frozen = bdc_recipe(db, source, row, renew)
            else:
                frozen = source.freeze(config, row["point"], row["year"], row["period"], row.get("month"), renew)
            if frozen is None:
                finish("no_image")
                return
            recipe = json.dumps(frozen, allow_nan=False, ensure_ascii=False, separators=(",", ":"))
            contract.check(len(recipe.encode("utf-8")) <= 4 * 1024 * 1024, 503)
            renew(True)
            saved = db.references.update_one(
                {**guard, "recipe": {"$exists": False}}, {"$set": {"recipe": recipe}}
            )
            contract.check(saved.matched_count, 503)
        acquisition = contract.fingerprint(frozen["acquisition"])
        published = {
            "acquisitionId": acquisition,
            "configVersion": config["configVersion"],
            "profiles": [
                {
                    "id": name,
                    "renderingDigest": contract.fingerprint(
                        [
                            "tvi-render-v1",
                            frozen["renderVersion"],
                            config["source"],
                            acquisition,
                            name,
                            frozen["profiles"][name],
                        ]
                    ),
                }
                for name in config["profiles"]
            ],
        }
        metadata = presentation(frozen)
        if metadata:
            published["metadata"] = metadata
        z = config["zoomLevel"]
        x, y = center(row["point"], z)
        if "rootId" in row:
            z = row["derivedZoom"]
            x, y = row["derivedTiles"][0]
        artifact(science, row, frozen, config["profile"], z, x, y, renew)
        finish("ready", published=published)
    except DependencyBusy as busy:
        busy.defer(db.references, guard, "leaseUntil")
    except Exception as exc:
        attempts = row.get("attempts", 0) + 1
        delay = retry_delay(exc)
        update = dict(state="failed", failureId=uuid4().hex, reason=failure_reason(exc), attempts=attempts, leaseUntil=EPOCH)
        if delay is not None and attempts < MAX_ATTEMPTS:
            update.update(state="pending", reason="origin_transient", leaseUntil={"$add": ["$$NOW", 1000 * delay]})
        elif delay is not None:
            update.update(reopenAt={"$add": ["$$NOW", REOPEN_AFTER_MS]})
        try:
            checkpoint()
        except Exception:
            update = dict(state="pending", leaseUntil=EPOCH)
        db.references.update_one(guard, [{"$set": update}, {"$unset": "owner"}])
        raise HTTPException(503, "Processamento científico indisponível") from None
    finally:
        heartbeat.close()
        wake_waiters(db.references, identity)


def tile(db, science, campaign, identity, profile, z, x, y, checkpoint):
    row = db.references.find_one({"_id": identity, "campaignId": campaign})
    contract.check(row is not None and not revoked(db, campaign, row["pointId"]), 404)
    config = row["configuration"]
    contract.check(profile in config["profiles"], 404)
    minimum = config["zoomLevel"] if config["source"] == "gee" else 6
    maximum = min(18, minimum + 6) if config["source"] == "gee" else 18
    contract.check(minimum <= z <= maximum, 404)
    within = {"x": x, "y": y, "z": z} in window(row["point"], z)
    if not within and "rootId" not in row:
        cx, cy = center(row["point"], z)
        dx = min(abs(cx - x), (1 << z) - abs(cx - x))
        if config["source"] == "gee" and row["state"] == "ready" and (dx + 1) * (abs(cy - y) + 1) <= 256:
            size = 1 << z
            step = 1 if (x - cx) % size == dx else -1
            coords = [((cx + i * step) % size, j) for i in range(dx + 1) for j in range(min(cy, y), max(cy, y) + 1)]
            require_derivation(z, coords)
        contract.check(False, 404)
    contract.check(row["state"] == "ready", 503)
    if "rootId" in row:
        contract.check(z == row["derivedZoom"] and [x, y] in row["derivedTiles"], 404)
    frozen = json.loads(row["recipe"])
    if config["source"] == "gee":
        from app.modules.bdc.catalog import tile_region

        region, _ = tile_region(x, y, z)
        if region not in frozen["acquisition"]["regions"]:
            require_derivation(z, [(x, y)])
    checkpoint()
    data = artifact(science, row, frozen, profile, z, x, y, checkpoint)
    contract.check(not revoked(db, campaign, row["pointId"]), 404)
    return data
