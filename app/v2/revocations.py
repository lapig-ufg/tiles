from app.v2.manifest_contract import check


def revoked(db, campaign, point=None, version=None):
    criteria = [{"kind": "campaign"}]
    if point is not None:
        criteria.append({"kind": "points", "ids": point})
    if version is not None:
        criteria.append({"kind": "points", "expectedVersion": {"$gte": version}})
    return db.revocations.find_one({"_id.campaignId": campaign, "$or": criteria}, {"_id": 1}) is not None


def apply(db, campaign, token, data):
    from app.v2.manifest_store import immutable

    immutable(db.revocations, {"campaignId": campaign, "confirmation": token}, data)
    running = {"state": {"$in": ["pending", "running"]}}
    cache = {"campaignId": campaign, **running}
    refs = {"campaignId": campaign, **running}
    runs = {"_id.campaignId": campaign, "preparation": "pending"}
    if data["kind"] == "points":
        refs["pointId"] = {"$in": data["ids"]}
        cache["configVersion"] = runs["configVersion"] = {"$lte": data["expectedVersion"]}
    db.runs.update_many(runs, {"$set": {"preparation": "revoked"}})
    db.series.update_many(refs, {"$set": {"state": "revoked"}, "$unset": {"owner": "", "slot": ""}})
    for collection, query in ((db.cache_items, cache), (db.references, refs)):
        collection.update_many(query, {"$set": {"state": "revoked"}, "$unset": {"owner": ""}})
