from datetime import datetime, timezone

from pymongo import UpdateOne

from app.v2.revocations import revoked
from app.v2 import references
from app.v2.coverage import window
from app.v2.manifest_contract import check, fingerprint
from app.v2.manifest_store import snapshot_key

EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
PAGE_SIZE = 24
PERIODS = ("DRY", "WET")


def scope_for(run):
    return dict(
        campaignId=run["_id"]["campaignId"], snapshotId=run["snapshotId"], configVersion=run["configVersion"]
    )


def point_batch(db, run, cursor):
    scope = scope_for(run)
    config = run["configuration"]
    page_no, point_no, season, offset = cursor
    field = f"pages.{page_no}"
    snapshot = db.snapshots.find_one(
        {"_id": snapshot_key(scope["campaignId"], scope["snapshotId"]), "state": "ready"}, {field: 1}
    )
    check(snapshot is not None, 503)
    digest = snapshot.get("pages", {}).get(str(page_no))
    if digest is None:
        return [], None
    page = db.point_pages.find_one(
        {"_id": {"campaignId": scope["campaignId"], "digest": digest}}, {"points": {"$slice": [point_no, 2]}}
    )
    check(page and page["points"], 503)
    point = page["points"][0]
    coordinates = {k: point[k] for k in ("lat", "lon")}
    year = config["initialYear"] + season // len(PERIODS)
    period = PERIODS[season % len(PERIODS)]
    ref = references.ensure_reference(
        db,
        scope["campaignId"],
        point["pointId"],
        coordinates,
        dict(year=year, period=period),
        config,
        interactive=False,
    )
    rows = []
    for tile in window(coordinates, config["zoomLevel"]):
        item = fingerprint(["tvi-coverage-v1", scope, ref, config["profile"], tile])
        rows.append(
            dict(
                scope,
                itemId=item,
                source=config["source"],
                referenceId=ref,
                pointId=point["pointId"],
                pointIndex=point["index"],
                year=year,
                period=period,
                profile=config["profile"],
                **tile,
            )
        )
    rows.sort(key=lambda row: row["itemId"])
    batch = rows[offset : offset + PAGE_SIZE]
    for row in batch:
        row["pointTotal"] = len(rows) * (config["finalYear"] - config["initialYear"] + 1) * len(PERIODS)
    if offset + len(batch) < len(rows):
        after = [page_no, point_no, season, offset + len(batch)]
    elif season + 1 < (config["finalYear"] - config["initialYear"] + 1) * len(PERIODS):
        after = [page_no, point_no, season + 1, 0]
    elif len(page["points"]) == 2:
        after = [page_no, point_no + 1, 0, 0]
    else:
        after = [page_no + 1, 0, 0, 0]
    return batch, after


def advance(db, run):
    cursor = run.get("cursor", [0, 0, 0, 0])
    command = run["command"]
    scope = scope_for(run)
    if revoked(db, scope["campaignId"], version=scope["configVersion"]):
        return db.runs.update_one({"_id": run["_id"], "preparation": "pending"}, {"$set": {"preparation": "revoked"}}).matched_count
    if command["kind"] == "retry":
        ids = command["itemIds"][cursor[0] : cursor[0] + PAGE_SIZE]
        rows = list(db.cache_items.find(dict(scope, itemId={"$in": ids}), {"itemId": 1}))
        check(len(rows) == len(ids), 409)
        after = [cursor[0] + len(ids), 0, 0, 0] if cursor[0] + len(ids) < len(command["itemIds"]) else None
    else:
        rows, after = point_batch(db, run, cursor)
        if rows:
            db.cache_items.bulk_write(
                [
                    UpdateOne(
                        dict(scope, itemId=row["itemId"]),
                        {"$setOnInsert": dict(row, state="pending", availableAt=EPOCH, attempts=0)},
                        upsert=True,
                    )
                    for row in rows
                ],
                ordered=True,
            )
    if rows:
        members = [
            dict(campaignId=scope["campaignId"], runId=command["runId"], itemId=row["itemId"]) for row in rows
        ]
        if command["kind"] == "generate":
            db.run_items.bulk_write(
                [UpdateOne(member, {"$setOnInsert": member}, upsert=True) for member in members]
            )
        else:
            attach_recovery(db, scope, members, command["kind"])
    guard = {"_id": run["_id"], "preparation": "pending", "cursor": run.get("cursor", {"$exists": False})}
    update = {"cursor": after} if after else {"preparation": "complete"}
    return db.runs.update_one(guard, {"$set": update}).matched_count


def attach_recovery(db, scope, members, kind):
    states = ["failed", "invalid"] if kind == "retry" else ["failed", "invalid", "ready"]
    ids = [member["itemId"] for member in members]
    query = dict(scope, itemId={"$in": ids}, state={"$in": states})
    candidates = {
        row["itemId"]: row
        for row in db.cache_items.find(query, {"settledId": 1, "referenceId": 1, "itemId": 1})
    }
    writes = []
    for member in members:
        row = candidates.get(member["itemId"])
        recovery = {"settledId": row.get("settledId"), "referenceId": row.get("referenceId")} if row else None
        writes.append(UpdateOne(member, {"$setOnInsert": dict(member, recovery=recovery)}, upsert=True))
    db.run_items.bulk_write(writes)
    for member in db.run_items.find(
        dict(
            campaignId=scope["campaignId"],
            runId=members[0]["runId"],
            itemId={"$in": ids},
            recovery={"$type": "object"},
        )
    ):
        ticket = member["recovery"]
        target = dict(scope, itemId=member["itemId"], state={"$in": states}, settledId=ticket["settledId"])
        row = db.cache_items.find_one(target, {"referenceFailure": 1})
        if row and row.get("referenceFailure"):
            db.references.update_one(
                {"_id": ticket["referenceId"], "state": "failed", "failureId": row["referenceFailure"]},
                {"$set": {"state": "pending", "attempts": 0, "leaseUntil": EPOCH}},
            )
        db.cache_items.update_one(target, {"$set": {"state": "pending", "attempts": 0, "availableAt": EPOCH}})
