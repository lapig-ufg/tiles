import os
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from pathlib import Path
from threading import BoundedSemaphore, Lock

from fastapi import HTTPException

from app.v2.manifest_contract import check


background_traffic = ContextVar("imagery_private_background", default=False)


class Science:
    def __init__(self, store):
        self.store = store
        self.lock = Lock()
        self.objects = None
        self.sources = {}
        self.bdc_client = None
        self.pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="imagery-private")
        self.slots = BoundedSemaphore(8)

    def submit(self, function):
        if not self.slots.acquire(blocking=False):
            raise HTTPException(503, "Leituras privadas ocupadas", headers={"Retry-After": "2"})
        try:
            future = self.pool.submit(function)
        except BaseException:
            self.slots.release()
            raise
        future.add_done_callback(lambda _: self.slots.release())
        return future

    def artifacts(self):
        from app.v2.artifact_store import ArtifactStore, private_client

        with self.lock:
            if self.objects is None:
                config = self.store.config
                endpoint = os.environ.get("TILES_V2_S3_ENDPOINT", "")
                check(endpoint, 503)
                s3 = private_client(config, endpoint)
                self.objects = ArtifactStore(self.store.connect().artifacts, s3, config.s3_bucket)
            return self.objects

    def source(self, name):
        with self.lock:
            if name in self.sources:
                return self.sources[name]
            if name == "gee":
                from app.v2.gee_science import GeeScience
                from app.v2.gee_catalog import load

                self.sources[name] = GeeScience(
                    self.path("GEE_CREDENTIAL_FILE"),
                    self.path("GEE_ADMISSION_URI_FILE"),
                    lambda: load(self.store.connect()),
                )
            elif name == "bdc":
                from pymongo import MongoClient
                from pymongo.uri_parser import parse_uri
                from app.modules.bdc.selection_jobs import OriginAdmission
                from app.v2.bdc_science import BdcScience

                with self.path("BDC_ADMISSION_URI_FILE").open("rb") as stream:
                    raw = stream.read(8193)
                check(len(raw) <= 8192, 503)
                uri = raw.decode().strip()
                check(uri.startswith("mongodb://"), 503)
                parsed = parse_uri(uri)
                database = self.store.config.legacy_mongo_database
                check(
                    parsed["database"] == database
                    and parsed["username"]
                    and parsed["password"]
                    and parsed["options"].get("authSource", database) == database
                    and not {key.lower() for key in parsed["options"]} - {"authsource", "replicaset", "tls"},
                    503,
                )
                token_file = self.path("BDC_TOKEN_FILE")
                self.bdc_client = MongoClient(
                    uri,
                    connect=False,
                    maxPoolSize=8,
                    serverSelectionTimeoutMS=2000,
                    socketTimeoutMS=3000,
                    waitQueueTimeoutMS=2000,
                    retryWrites=False,
                )
                try:
                    privileges = self.bdc_client[database].command("connectionStatus", showPrivileges=True)[
                        "authInfo"
                    ]["authenticatedUserPrivileges"]
                    resource = {"db": database, "collection": "bdc_origin_leases"}
                    check(
                        privileges
                        and all(p["resource"] == resource for p in privileges)
                        and {act for p in privileges for act in p["actions"]} == {"find", "insert", "update"},
                        503,
                    )
                except Exception:
                    self.bdc_client.close()
                    self.bdc_client = None
                    raise HTTPException(503, "Permissões de admissão BDC incompatíveis") from None
                admission = OriginAdmission(self.bdc_client[database].bdc_origin_leases, require_policy=True)
                self.sources[name] = BdcScience(token_file, admission.origin_admission)
            else:
                raise HTTPException(422, "Fonte desconhecida")
            return self.sources[name]

    @staticmethod
    def path(name):
        value = os.environ.get("TILES_V2_" + name, "")
        path = Path(value)
        check(path.is_absolute() and path.name and ".." not in path.parts, 503)
        return path

    def close(self):
        self.pool.shutdown(wait=True, cancel_futures=True)
        if self.objects is not None:
            self.objects.s3.close()
        if self.bdc_client is not None:
            self.bdc_client.close()
        if "gee" in self.sources:
            self.sources["gee"].close()


def process_reference(config, identity, *, background=False):
    from app.v2 import references
    from app.v2.manifest_store import Store

    check(isinstance(identity, str) and len(identity) == 64, 422)
    store = Store(config)
    science = Science(store)
    try:
        return references.work(store.connect(), science, identity, background=background)
    finally:
        science.close()
        store.close()
