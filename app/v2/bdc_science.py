import json
import re
import time
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from fastapi import HTTPException

from app.modules.bdc.catalog import STAC, period_dates
from app.modules.bdc.local_quality import COLLECTIONS, compare_partitioned
from app.modules.bdc.profiles import profiles
from app.modules.bdc.service import encode_image, render_pixels
from app.modules.bdc.transport import ServicePaused
from app.v2.manifest_contract import check


CATALOG_BUDGET = 16 * 1024 * 1024
RENDER_VERSION = "bdc-native-cog-v1"


def catalog():
    return {
        "collections": [
            {"id": name, "profiles": [{"id": p["id"]} for p in profiles({"id": name})]}
            for name in sorted(COLLECTIONS)
        ]
    }


class OriginResponsePaused(ServicePaused):
    def __init__(self, retry_after):
        super().__init__("Origem BDC temporariamente indisponível")
        self.retry_after = retry_after


class Remote:
    def __init__(self, client, token, admission, checkpoint, pins=None):
        self.client = client
        self.token = token
        self.admission = admission
        self.checkpoint = checkpoint
        self.pins = {} if pins is None else dict(pins)
        self.frozen = pins is not None
        self.catalog_remaining = CATALOG_BUDGET
        self.failed = False
        self.error = None
        self.bridge_namespace = uuid4().hex
        self.deadline = time.monotonic() + 480

    def json(self, url):
        check(url.startswith(STAC + "/search?"), 503)
        check(self.catalog_remaining > 0, 503)
        _, data = self._fetch(url, "GET", {}, min(self.catalog_remaining, 8 * 1024 * 1024), 200)
        self.catalog_remaining -= len(data)
        return json.loads(data)

    def _fetch(self, url, method, headers, maximum, expected):
        parsed = urlsplit(url)
        check(parsed.scheme == "https" and parsed.netloc == "data.inpe.br" and not parsed.fragment, 503)
        headers = dict(headers, Authorization="Bearer " + self.token, **{"Accept-Encoding": "identity"})
        with self.admission() as admitted:
            self.checkpoint()
            admitted()
            with self.client.stream(method, url, headers=headers) as response:
                if response.status_code in (429, 503):
                    raise OriginResponsePaused(response.headers.get("Retry-After"))
                if response.status_code >= 500:
                    raise HTTPException(503, "Origem BDC indisponível", headers={"Retry-After": "5"})
                check(
                    response.status_code == expected
                    and response.headers.get("content-encoding", "identity") == "identity",
                    503,
                )
                data = bytearray()
                for chunk in response.iter_bytes():
                    self.checkpoint()
                    check(time.monotonic() < self.deadline and len(data) + len(chunk) <= maximum, 503)
                    data.extend(chunk)
                admitted()
                return dict(response.headers), bytes(data)

    def request(self, url, method="GET", byte_range=None):
        try:
            return self.asset(url, method, byte_range)
        except Exception as error:
            self.failed = True
            self.error = self.error or error
            raise

    def asset(self, url, method, byte_range):
        check(not urlsplit(url).query and (not self.frozen or url in self.pins), 503)
        tag = self.pins.get(url)
        headers = {"If-Match": tag} if tag is not None else {}
        maximum = 0
        if method == "GET":
            requested = re.fullmatch(r"bytes=(\d+)-(\d+)", byte_range or "")
            check(requested is not None, 503)
            first, last = map(int, requested.groups())
            maximum = last - first + 1
            check(0 < maximum <= 16 * 1024 * 1024, 503)
            headers["Range"] = byte_range
        else:
            check(method == "HEAD" and byte_range is None, 503)
        status = 206 if method == "GET" else 200
        metadata, data = self._fetch(url, method, headers, maximum, status)
        actual = metadata.get("etag", "")
        check(
            re.fullmatch(r'"[\x21\x23-\x7e]{1,256}"', actual) and self.pins.setdefault(url, actual) == actual,
            503,
        )
        if method == "GET":
            span = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", metadata.get("content-range", ""))
            check(span is not None, 503)
            start, end, total = map(int, span.groups())
            check(start == first and end == min(last, total - 1) and len(data) == end - start + 1, 503)
        return {"headers": metadata, "status": status}, data


class BdcScience:
    def __init__(self, token_file, admission):
        self.token_file = token_file
        self.admission = admission

    @contextmanager
    def remote(self, checkpoint, pins=None):
        with Path(self.token_file).open("rb") as stream:
            token = stream.read(16385).strip()
        check(re.fullmatch(rb"[A-Za-z0-9._~+/-]{1,16380}=*", token) and len(token) <= 16384, 503)
        with httpx.Client(
            timeout=httpx.Timeout(10, connect=3), trust_env=False, follow_redirects=False
        ) as client:
            from app.v2.science_runtime import background_traffic

            admission = partial(self.admission, background=background_traffic.get())
            remote = Remote(client, token.decode("ascii"), admission, checkpoint, pins)
            try:
                yield remote
            except Exception:
                if remote.error is not None:
                    raise remote.error
                raise

    def select(self, config, point, year, period, checkpoint):
        bdc = config["bdc"]
        collection = bdc["collection"]
        with self.remote(checkpoint) as remote:
            result = compare_partitioned(
                remote,
                collection,
                point["lon"],
                point["lat"],
                bdc["bufferRadiusM"],
                *period_dates(period, year),
                criterion="cloud" if bdc["selectionStrategy"] == "local_cloud" else "unusable",
                check=checkpoint,
            )
            check(result["complete"] and not remote.failed, 503)
            if result["best_local_id"] is None:
                check(result["eligible"] == 0, 503)
                return None
            winner = next(row for row in result["rows"] if row["id"] == result["best_local_id"])
            item = winner["item"]
            specs = profiles({"id": collection}, item)
            check(set(config["profiles"]) <= {p["id"] for p in specs}, 409)
            bands = {name for p in specs for name in p["bands"]}
            qa = item["assets"][COLLECTIONS[collection]]["href"]
            check(qa in remote.pins, 503)
            assets = {
                name: {
                    key: value
                    for key, value in item["assets"][name].items()
                    if key in ("type", "href", "raster:bands", "eo:bands")
                }
                for name in sorted(bands)
            }
            for url in sorted({a["href"] for a in assets.values()}):
                remote.request(url, "HEAD")
            timestamp = item.get("properties", {}).get("datetime")
            return {
                "acquisition": {
                    "collection": collection,
                    "item": {"id": item["id"], "assets": assets},
                    "qualityAsset": qa,
                    "qualityVersion": remote.pins[qa],
                    "versions": {a["href"]: remote.pins[a["href"]] for a in assets.values()},
                },
                "metrics": {k: v for k, v in winner.items() if k != "item"},
                "sceneDate": timestamp[:10] if isinstance(timestamp, str) else None,
            }

    def freeze(self, config, point, year, period, month, checkpoint, *, selected=None):
        result = selected if selected is not None else self.select(config, point, year, period, checkpoint)
        if result is None:
            return None
        acquisition = result["acquisition"]
        definitions = {
            p["id"]: p
            for p in profiles({"id": acquisition["collection"]}, acquisition["item"])
            if p["id"] in config["profiles"]
        }
        check(set(definitions) == set(config["profiles"]), 409)
        return {**result, "renderVersion": RENDER_VERSION, "profiles": definitions}

    def render(self, frozen, profile, z, x, y, checkpoint):
        check(frozen["renderVersion"] == RENDER_VERSION, 503)
        acquisition = frozen["acquisition"]
        with self.remote(checkpoint, acquisition["versions"]) as remote:
            rgba = render_pixels(remote, acquisition["item"], frozen["profiles"][profile], x, y, z)
            check(not remote.failed, 503)
            return encode_image(rgba, "png")
