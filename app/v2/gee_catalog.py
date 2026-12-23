import re
import math

from pymongo.errors import DuplicateKeyError

from app.models.vis_params import LandsatCollectionMapping, VisParam, VisParamDocument
from app.v2 import manifest_contract as contract
from app.v2.manifest_store import immutable

COLLECTION = re.compile(r"LANDSAT/[A-Z0-9_]+/[A-Z0-9_]+/[A-Z0-9_]+")
BAND = re.compile(r"[A-Za-z0-9_]{1,64}")


def fields(value, required, optional=()):
    contract.check(isinstance(value, dict) and set(required) <= value.keys() <= set(required) | set(optional))


def bands(values):
    contract.check(
        isinstance(values, list)
        and 1 <= len(values) <= 64
        and all(contract.matches(v, BAND) for v in values)
        and len(values) == len(set(values))
    )


def visual(raw):
    fields(raw, ("bands", "min", "max"), ("gamma", "palette", "index"))
    bands(raw["bands"])
    if "index" in raw:
        fields(raw["index"], ("type", "bands"), ("name",))
        bands(raw["index"]["bands"])

    spec = VisParam(**raw)
    count = 1 if spec.index else len(spec.bands)

    def channel_values(value):
        values = value if isinstance(value, list) else [float(value)]
        contract.check(len(values) in (1, count) and all(math.isfinite(v) for v in values))
        return values * count if len(values) == 1 else values

    minimum, maximum = channel_values(spec.min), channel_values(spec.max)
    contract.check(all(lower < upper for lower, upper in zip(minimum, maximum)))
    if spec.gamma is not None:
        contract.check(all(gamma > 0 for gamma in channel_values(spec.gamma)))


def validate(data):
    fields(data, ("revision", "mappings", "profiles"))
    contract.check(
        contract.integer(data["revision"], 1)
        and isinstance(data["mappings"], list)
        and len(data["mappings"]) <= 128
        and isinstance(data["profiles"], list)
        and 1 <= len(data["profiles"]) <= 256
    )
    ranges = []
    for row in data["mappings"]:
        fields(row, ("start_year", "end_year", "collection"))
        first, last = row["start_year"], row["end_year"]
        contract.check(
            contract.integer(first, 1970, 9999)
            and contract.integer(last, first, 9999)
            and contract.matches(row["collection"], COLLECTION)
            and not any(first <= b and a <= last for a, b in ranges)
        )
        ranges.append((first, last))
    collections = {row["collection"] for row in data["mappings"]}
    names = set()
    for info in data["profiles"]:
        fields(info, ("name", "category", "display_name"), ("band_config", "vis_params", "satellite_configs"))
        name = info["name"]
        contract.check(
            contract.matches(name, contract.PROFILE)
            and name not in names
            and isinstance(info["display_name"], str)
            and 1 <= len(info["display_name"]) <= 255
        )
        names.add(name)
        if info["category"] == "landsat":
            entries = info.get("satellite_configs")
            contract.check(
                isinstance(entries, list)
                and 1 <= len(entries) <= 128
                and "vis_params" not in info
                and "band_config" not in info
            )
            for entry in entries:
                fields(entry, ("collection_id", "vis_params"))
                visual(entry["vis_params"])
            contract.check(
                {entry["collection_id"] for entry in entries} == collections
                and len(entries) == len(collections)
            )
        else:
            contract.check(info["category"] == "sentinel" and "satellite_configs" not in info)
            visual(info.get("vis_params"))
            band = info.get("band_config")
            fields(band, ("original_bands",), ("mapped_bands",))
            bands(band["original_bands"])
            selected = band.get("mapped_bands", band["original_bands"])
            bands(selected)
            contract.check(
                len(selected) == len(band["original_bands"])
                and set(info["vis_params"]["bands"]) <= set(selected)
            )
        VisParamDocument(**info, _id=name)


def publish(db, data):
    validate(data)
    digest = contract.fingerprint(data)
    revision = data["revision"]
    immutable(db.gee_catalog_versions, revision, {"digest": digest, "data": data})
    try:
        db.gee_catalog_active.update_one(
            {"_id": "current", "revision": {"$lt": revision}},
            {"$set": {"revision": revision, "digest": digest}, "$currentDate": {"publishedAt": True}},
            upsert=True,
        )
    except DuplicateKeyError:
        current = db.gee_catalog_active.find_one({"_id": "current"})
        contract.check(
            current is not None and current["revision"] == revision and current["digest"] == digest, 409
        )
    return digest


def load(db):
    current = db.gee_catalog_active.find_one({"_id": "current"})
    contract.check(current is not None, 503)
    version = db.gee_catalog_versions.find_one({"_id": current["revision"], "digest": current["digest"]})
    contract.check(version is not None and contract.fingerprint(version["data"]) == current["digest"], 503)
    return version


def catalog(db):
    data = load(db)["data"]
    return [
        {
            "satellite": category,
            "visparam_details": [
                {"name": name}
                for name in sorted(p["name"] for p in data["profiles"] if p["category"] == category)
            ],
        }
        for category in ("landsat", "sentinel")
    ]


def definitions(version, config, year):
    from app.visualization.catalog_config import (
        landsat_collection,
        landsat_visualization,
        sentinel_visualization,
    )

    landsat = config["sensor"] == "landsat"
    mapping = LandsatCollectionMapping(mappings=version["data"]["mappings"])
    collection = landsat_collection(year, mapping) if landsat else "COPERNICUS/S2_HARMONIZED"
    selected = {}
    for values in version["data"]["profiles"]:
        if values["name"] not in config["profiles"]:
            continue
        doc = VisParamDocument(**values, _id=values["name"])
        contract.check(doc.category == ("landsat" if landsat else "sentinel"), 409)
        selected[doc.name] = (
            {"visparam": landsat_visualization(doc, collection)} if landsat else sentinel_visualization(doc)
        )
    contract.check(set(selected) == set(config["profiles"]), 409)
    return collection, selected
