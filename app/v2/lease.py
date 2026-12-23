import logging
from threading import Event, Thread

from fastapi import HTTPException
from pymongo.errors import PyMongoError


LOG = logging.getLogger(__name__)


class OwnershipLost(Exception):
    pass


class Heartbeat:
    def __init__(self, collection, guard, field, duration_ms):
        self.collection = collection
        self.guard = guard
        self.field = field
        self.duration_ms = duration_ms
        self.done = Event()
        self.lost = Event()
        self.thread = Thread(target=self.renew, daemon=True, name="imagery-work-lease")

    def renew(self):
        while not self.done.wait(self.duration_ms / 4000):
            extension = [{"$set": {self.field: {"$add": ["$$NOW", self.duration_ms]}}}]
            try:
                if self.collection.update_one(self.guard, extension).matched_count:
                    continue
            except PyMongoError:
                pass
            self.lost.set()
            return

    def check(self):
        if self.lost.is_set():
            raise OwnershipLost()

    def verify(self):
        self.check()
        if self.collection.find_one(self.guard, {"_id": 1}) is None:
            self.lost.set()
            raise OwnershipLost()

    def start(self):
        self.thread.start()

    def close(self):
        self.done.set()
        self.thread.join()


def verify_checkpoint(checkpoint):
    getattr(checkpoint, "verify", checkpoint)()


class DependencyBusy(HTTPException):
    def __init__(self, collection, key, record, field):
        super().__init__(503, "Processamento concorrente em andamento", headers={"Retry-After": "2"})
        self.collection = collection
        self.key = key
        self.expires = record["leaseUntil"]
        self.owner = record.get("owner")
        self.field = field

    def defer(self, jobs, guard, time_field):
        marker = {"collection": self.collection.name, "key": self.key}
        result = jobs.update_one(
            guard,
            {
                "$set": {"state": "pending", time_field: self.expires, "waitingFor": marker},
                "$unset": {"owner": ""},
            },
        )
        if result.matched_count and not self.collection.find_one(
            {
                "_id": self.key,
                "owner": self.owner,
                self.field: {"$exists": False},
                "$expr": {"$gt": ["$leaseUntil", "$$NOW"]},
            },
            {"_id": 1},
        ):
            wake_waiters(self.collection, self.key)


def wake_waiters(collection, key):
    marker = {"collection": collection.name, "key": key}
    for jobs, field in (
        (collection.database.references, "leaseUntil"),
        (collection.database.cache_items, "availableAt"),
    ):
        try:
            jobs.update_many(
                {"waitingFor": marker, "state": "pending"},
                [{"$set": {field: "$$NOW"}}, {"$unset": "waitingFor"}],
            )
        except PyMongoError:
            LOG.warning("Falha na notificação de %s para %s. A retomada seguirá o prazo persistido.",
                        collection.name, jobs.name)
