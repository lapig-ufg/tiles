import base64
import hashlib
import re
from contextlib import closing
from uuid import uuid4
from datetime import datetime, timezone
from io import BytesIO
from time import monotonic, sleep
from threading import Event, Thread, Timer

from app.v2.lease import DependencyBusy, verify_checkpoint, wake_waiters
from PIL import Image
from pymongo import ReturnDocument

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import HTTPException
from pymongo.errors import DuplicateKeyError

ARTIFACT_LEASE_MS = 90000
ARTIFACT_RENEW_SECONDS = 15
MAX_PNG_BYTES = 512 * 1024
PNG = b"\x89PNG\r\n\x1a\n"


def unavailable():
    return HTTPException(503, "Artefato privado indisponível")


def storage_failure(error):
    """Só a falha de comunicação admite repetição; objeto perdido ou acesso negado não se recupera."""
    failure = unavailable()
    if isinstance(error, ClientError):
        status = error.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0)
        if status != 429 and status < 500:
            return failure
    failure.headers = {"Retry-After": "5"}
    return failure


def digest_png(data):
    if not isinstance(data, bytes) or not data.startswith(PNG) or len(data) > MAX_PNG_BYTES:
        raise unavailable()
    try:
        with Image.open(BytesIO(data)) as image:
            if (
                image.format != "PNG"
                or image.size != (256, 256)
                or not data.endswith(b"\x00\x00\x00\x00IEND\xaeB`\x82")
            ):
                raise unavailable()
            image.verify()
        with Image.open(BytesIO(data)) as image:
            image.load()
    except (ValueError, OSError, SyntaxError):
        raise unavailable() from None
    return hashlib.sha256(data).hexdigest()


class ArtifactStore:
    def __init__(self, collection, s3, bucket):
        self.collection = collection
        self.s3 = s3
        self.bucket = bucket

    def read(self, record, checkpoint=lambda: None):
        try:
            checkpoint()
            obj = self.s3.get_object(Bucket=self.bucket, Key=record["objectKey"], VersionId=record["version"])
            with closing(obj["Body"]) as stream:
                if obj.get("VersionId") != record["version"] or obj["ContentLength"] != record["length"]:
                    raise unavailable()
                deadline = Timer(6, stream.close)
                deadline.daemon = True
                deadline.start()
                try:
                    chunks = bytearray()
                    for chunk in stream.iter_chunks(16384):
                        checkpoint()
                        if len(chunks) + len(chunk) > MAX_PNG_BYTES:
                            raise unavailable()
                        chunks.extend(chunk)
                    data = bytes(chunks)
                finally:
                    deadline.cancel()
            if len(data) != record["length"] or digest_png(data) != record["sha256"]:
                raise unavailable()
            return data
        except (OSError, BotoCoreError, ClientError) as error:
            raise storage_failure(error) from None

    def get_or_create(self, identity, render, checkpoint=lambda: None):
        checkpoint()
        record = self.collection.find_one({"_id": identity})
        if record and record.get("version"):
            return self.read(record, checkpoint)
        epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
        if record is None:
            try:
                self.collection.insert_one(
                    {"_id": identity, "objectKey": "artifacts/" + uuid4().hex, "leaseUntil": epoch}
                )
            except DuplicateKeyError:
                pass
        owner = uuid4().hex
        deadline = monotonic() + 6
        while monotonic() < deadline:
            checkpoint()
            record = self.collection.find_one_and_update(
                {"_id": identity, "version": {"$exists": False}, "$expr": {"$lte": ["$leaseUntil", "$$NOW"]}},
                [{"$set": {"owner": owner, "leaseUntil": {"$add": ["$$NOW", ARTIFACT_LEASE_MS]}}}],
                return_document=ReturnDocument.AFTER,
            )
            if record:
                break
            published = self.collection.find_one({"_id": identity})
            if published and published.get("version"):
                return self.read(published, checkpoint)
            sleep(0.05)
        else:
            published = self.collection.find_one({"_id": identity})
            if published and published.get("version"):
                return self.read(published, checkpoint)
            if published:
                raise DependencyBusy(self.collection, identity, published, "version")
            raise unavailable()
        guard = {"_id": identity, "owner": owner, "$expr": {"$gt": ["$leaseUntil", "$$NOW"]}}
        stop = Event()
        lost = Event()

        def heartbeat():
            while not stop.wait(ARTIFACT_RENEW_SECONDS):
                try:
                    renewed = self.collection.update_one(
                        guard, [{"$set": {"leaseUntil": {"$add": ["$$NOW", ARTIFACT_LEASE_MS]}}}]
                    )
                    if renewed.matched_count:
                        continue
                except Exception:
                    pass
                lost.set()
                return

        def owned():
            checkpoint()
            if lost.is_set():
                raise unavailable()

        def verify_owner():
            owned()
            verify_checkpoint(checkpoint)
            if not self.collection.find_one(guard, {"_id": 1}):
                raise unavailable()

        owned.verify = verify_owner
        thread = Thread(target=heartbeat, daemon=True, name="imagery-artifact-lease")
        thread.start()
        try:
            data = None
            if "sha256" not in record:
                owned()
                data = render()
                verify_owner()
                record.update(sha256=digest_png(data), length=len(data))
                saved = self.collection.update_one(
                    guard, {"$set": {"sha256": record["sha256"], "length": len(data)}}
                )
                if not saved.matched_count:
                    raise unavailable()
            return self.publish(record, guard, data, render, owned)
        finally:
            stop.set()
            thread.join()
            self.collection.update_one(
                {"_id": identity, "owner": owner}, {"$set": {"leaseUntil": epoch}, "$unset": {"owner": ""}}
            )

            wake_waiters(self.collection, identity)

    def publish(self, record, guard, data, render, checkpoint):
        try:
            checkpoint()
            from app.v2.capabilities import private_bucket
            private_bucket(self)
            try:
                head = self.s3.head_object(Bucket=self.bucket, Key=record["objectKey"])
            except ClientError as error:
                if error.response["Error"]["Code"] not in ("404", "NotFound", "NoSuchKey"):
                    raise
                if data is None:
                    data = render()
                if digest_png(data) != record["sha256"] or len(data) != record["length"]:
                    raise unavailable()
                checksum = base64.b64encode(hashlib.md5(data, usedforsecurity=False).digest()).decode("ascii")
                checkpoint()
                verify_checkpoint(checkpoint)
                if not self.collection.find_one(guard, {"_id": 1}):
                    raise unavailable()
                head = self.s3.put_object(
                    Bucket=self.bucket,
                    Key=record["objectKey"],
                    Body=data,
                    ContentMD5=checksum,
                    ContentType="image/png",
                    CacheControl="no-store",
                )
            version = head.get("VersionId")
            if not version or version == "null" or not re.fullmatch(r"[\w.+=/-]{1,1024}", version):
                raise unavailable()
            verified = self.read(dict(record, version=version), checkpoint)
            verify_checkpoint(checkpoint)
            result = self.collection.update_one(
                {**guard, "version": {"$exists": False}}, {"$set": {"version": version}}
            )
            if result.matched_count:
                return verified
            published = self.collection.find_one({"_id": record["_id"]})
            if published is None or not published.get("version"):
                raise unavailable()
            return self.read(published, checkpoint)
        except (OSError, BotoCoreError, ClientError) as error:
            raise storage_failure(error) from None


def private_client(config, endpoint):
    import boto3
    from botocore.config import Config
    from urllib.parse import urlsplit

    url = urlsplit(endpoint)
    local = url.hostname in ("127.0.0.1", "::1", "localhost")
    if (
        not url.hostname
        or url.scheme not in (("http", "https") if local else ("https",))
        or url.username
        or url.password
        or url.query
        or url.fragment
        or url.path not in ("", "/")
    ):
        raise unavailable()

    def credential(path):
        with open(path, "rb") as stream:
            value = stream.read(4097)
        if len(value) > 4096 or not value.strip():
            raise unavailable()
        return value.decode("ascii").strip()

    try:
        return boto3.client(
            "s3",
            endpoint_url=endpoint,
            region_name="us-east-1",
            aws_access_key_id=credential(config.s3_access_key_file),
            aws_secret_access_key=credential(config.s3_secret_key_file),
            config=Config(
                signature_version="s3v4",
                connect_timeout=2,
                read_timeout=5,
                proxies={},
                retries={"total_max_attempts": 1},
                max_pool_connections=8,
                s3={"addressing_style": "path"},
                request_checksum_calculation="when_required",
                response_checksum_validation="when_required",
            ),
        )
    except (OSError, ValueError, BotoCoreError):
        raise unavailable() from None
