import hashlib
import re
from datetime import datetime, timezone

import rfc8785
from fastapi import HTTPException

MAX_PAGES = 4096
MAX_PAGE_POINTS = 1000
MAX_POINTS = 1_000_000
SAFE_INTEGER = 2**53 - 1
DIGEST = re.compile(r"[0-9a-f]{64}")
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
PROFILE = re.compile(r"[A-Za-z0-9_-]{1,100}")


def check(condition, status=422):
    if not condition:
        raise HTTPException(status, {
            409: "Conflito de identidade ou conteúdo", 503: "Projeção indisponível",
            404: "Execução desconhecida", 422: "Dados inválidos",
        }[status])


def fields(data, *names):
    check(isinstance(data, dict) and data.keys() == set(names))


def integer(value, low=0, high=SAFE_INTEGER):
    return type(value) is int and low <= value <= high


def matches(value, pattern):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def routable(value):
    return (isinstance(value, str) and value not in ("", ".", "..")
            and not re.search(r"[\x00-\x1f\x7f\ud800-\udfff]", value)
            and len(value.encode("utf-8")) <= 255)


def fingerprint(value):
    return hashlib.sha256(rfc8785.dumps(value)).hexdigest()


def page(data):
    fields(data, "pageDigest", "points")
    points = data["points"]
    check(matches(data["pageDigest"], DIGEST) and isinstance(points, list) and 0 < len(points) <= MAX_PAGE_POINTS)
    previous = -1
    tuples = []
    seen = set()
    for point in points:
        fields(point, "index", "pointId", "lon", "lat")
        index, name, lon, lat = (point[k] for k in ("index", "pointId", "lon", "lat"))
        check(integer(index) and index > previous and routable(name) and name not in seen)
        check(type(lon) in (float, int) and -180 <= lon <= 180 and type(lat) in (float, int) and -90 <= lat <= 90)
        previous = index
        seen.add(name)
        tuples.append([index, name, lon, lat])
    check(fingerprint(["tvi-points-page-v1", tuples]) == data["pageDigest"], 409)


def manifest(campaign, snapshot, data):
    fields(data, "pointCount", "pageDigests")
    count, digests = data["pointCount"], data["pageDigests"]
    check(integer(count, 0, MAX_POINTS) and isinstance(digests, list)
          and (count == 0) == (len(digests) == 0) and len(digests) <= min(count, MAX_PAGES)
          and count <= len(digests) * MAX_PAGE_POINTS
          and all(matches(d, DIGEST) for d in digests) and len(set(digests)) == len(digests))
    check(fingerprint(["tvi-points-v1", campaign, count, digests]) == snapshot, 409)


def items(values, minimum=0, unique=False):
    check(isinstance(values, list) and minimum <= len(values) <= 100 and all(matches(v, IDENTIFIER) for v in values))
    if unique:
        check(len(set(values)) == len(values))
    return sorted(set(values))


def scientific(data, version):
    check(isinstance(data, dict))
    gee = data.get("source") == "gee"
    fields(data, "source", "initialYear", "finalYear", "profile", "profiles", "configVersion",
           "zoomLevel", "manifestPolicy", "dispatchPolicy", "sensor" if gee else "bdc")
    start, end = data["initialYear"], data["finalYear"]
    check(integer(start, 1984 if gee else 1970) and integer(end, start, datetime.now(timezone.utc).year)
          and integer(data["configVersion"], 1) and data["configVersion"] == version
          and integer(data["zoomLevel"], 10, 18) and data["manifestPolicy"] == "configured-default-v2"
          and data["dispatchPolicy"] == "point-year-v1")
    profiles = data["profiles"]
    check(isinstance(profiles, list) and 1 <= len(profiles) <= 32 and all(matches(p, PROFILE) for p in profiles)
          and data["profile"] in profiles and len(set(profiles)) == len(profiles))
    data["profiles"] = sorted(profiles)
    if gee:
        check(data["sensor"] in ("landsat", "sentinel-2"))
    else:
        check(data["source"] == "bdc")
        bdc = data["bdc"]
        fields(bdc, "selectionRevision", "collection", "selectionStrategy", "bufferRadiusM", "periodPolicy")
        check(integer(bdc["selectionRevision"], 1) and bdc["collection"] in ("landsat-2", "S2_L2A-1")
              and bdc["selectionStrategy"] in ("local_cloud", "local_unusable")
              and type(bdc["bufferRadiusM"]) in (float, int) and 100 <= bdc["bufferRadiusM"] <= 5000
              and bdc["periodPolicy"] == "tvi-seasonal-v1")


def command(campaign, run, data):
    check(isinstance(data, dict))
    kind = data.get("kind")
    check(kind in ("retry", "generate", "regenerate"))
    fields(data, "campaignId", "runId", "kind", "expectedConfigVersion",
           *(("targetRunId", "itemIds") if kind == "retry" else ("snapshotId", "configuration")))
    check(data["campaignId"] == campaign and data["runId"] == run, 409)
    version = data["expectedConfigVersion"]
    check(integer(version, 1))
    if kind == "retry":
        check(matches(data["targetRunId"], IDENTIFIER) and data["targetRunId"] != run)
        data["itemIds"] = items(data["itemIds"], 1, unique=True)
    else:
        check(matches(data["snapshotId"], DIGEST))
        scientific(data["configuration"], version)
