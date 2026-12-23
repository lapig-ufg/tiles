import json
import re
from pathlib import Path

from app.v2.manifest_contract import check


def gee_ready(science, db):
    from redis import Redis
    from google.oauth2.service_account import Credentials
    from app.core.gee_admission import POLICY_KEY, configured_limits, policy_signature
    from app.v2.gee_catalog import load

    source = science.source("gee")
    load(db)
    with Path(source.credential_file).open("rb") as stream:
        raw = stream.read(65537)
    check(len(raw) <= 65536, 503)
    info = json.loads(raw)
    check(
        info.get("token_uri") == "https://oauth2.googleapis.com/token"
        and re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", info.get("project_id", "")),
        503,
    )
    Credentials.from_service_account_info(info)
    with Path(source.admission_file).open("rb") as stream:
        raw = stream.read(8193)
    check(len(raw) <= 8192 and raw.startswith((b"redis://", b"rediss://")), 503)
    with Redis.from_url(
        raw.decode().strip(), decode_responses=True, socket_timeout=1, socket_connect_timeout=1
    ) as client:
        return client.get(POLICY_KEY) == policy_signature(configured_limits())


def bdc_ready(science):
    from app.v2.bdc_science import catalog

    source = science.source("bdc")
    with source.remote(lambda: None):
        source.admission.__self__.check_origin()
    return bool(catalog()["collections"])


def private_bucket(artifacts):
    from botocore.exceptions import ClientError

    s3, bucket = artifacts.s3, artifacts.bucket
    check(s3.get_bucket_versioning(Bucket=bucket).get("Status") == "Enabled", 503)
    grants = s3.get_bucket_acl(Bucket=bucket)["Grants"]
    check(all(grant["Grantee"]["Type"] == "CanonicalUser" for grant in grants), 503)
    try:
        policy = json.loads(s3.get_bucket_policy(Bucket=bucket)["Policy"])
    except ClientError as error:
        if error.response["Error"]["Code"] != "NoSuchBucketPolicy":
            raise
    else:
        for statement in policy["Statement"]:
            if statement["Effect"] != "Allow":
                continue
            principals = statement.get("Principal", {})
            check(isinstance(principals, dict) and set(principals) <= {"AWS", "Service"} and principals, 503)
            for values in principals.values():
                values = values if isinstance(values, list) else [values]
                check(all(isinstance(value, str) and value and "*" not in value for value in values), 503)


def local_capabilities(store, science):
    sources = {"gee": False, "bdc": False}
    result = dict(
        contract="tvi-imagery-v2.2",
        snapshotImport=False,
        privateStorage=False,
        historicalReferences=False,
        frozenProfiles=False,
        sources=sources,
    )
    if not store.available():
        return result
    db = store.connect()
    result["snapshotImport"] = True
    try:
        artifacts = science.artifacts()
        private_bucket(artifacts)
        result["privateStorage"] = True
        db.references.find_one({}, {"_id": 1})
        result["historicalReferences"] = True
    except Exception:
        return result
    for name, available in (("gee", lambda: gee_ready(science, db)), ("bdc", lambda: bdc_ready(science))):
        try:
            sources[name] = bool(available())
        except Exception:
            pass
    result["frozenProfiles"] = any(sources.values())
    return result


def inspect(store, science):
    result = local_capabilities(store, science)
    for name in result["sources"]:
        if result["sources"][name]:
            db = store.connect()
            result["sources"][name] = (
                db.worker_health.find_one(
                    {f"sources.{name}": True, "$expr": {"$gt": ["$expiresAt", "$$NOW"]}}, {"_id": 1}
                )
                is not None
            )
    result["frozenProfiles"] = any(result["sources"].values())
    result["pointSeries"] = result["sources"]["gee"] and db.worker_health.find_one(
        {"pointSeries": True, "$expr": {"$gt": ["$expiresAt", "$$NOW"]}}, {"_id": 1}) is not None
    return result
