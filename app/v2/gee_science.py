import json
import re
from contextvars import ContextVar
from pathlib import Path
from threading import Lock
from time import monotonic

from urllib.parse import urlsplit

import ee
import httplib2
import httpx

from app.modules.bdc.catalog import period_dates, tile_region
from app.v2.coverage import window
from app.v2.manifest_contract import check
from app.v2.science_runtime import background_traffic
from app.v2.gee_catalog import definitions as catalog_definitions

RENDER_VERSION = "gee-period-v1"
MAX_SCENES = 512


series_request = ContextVar("private_series_request", default=None)
_SDK_LOCK = Lock()
_SDK_STATE = {}


class PrivateGeeTransport(httplib2.Http):
    def __init__(self, project, controller):
        super().__init__(timeout=5)
        self.project = project
        self.controller = controller

    def request(self, uri, method="GET", body=None, headers=None, **kwargs):
        address = urlsplit(uri)
        check(
            address.scheme == "https"
            and address.netloc
            in {"earthengine.googleapis.com", "earthengine-highvolume.googleapis.com", "oauth2.googleapis.com"},
            503,
        )
        if address.hostname == "oauth2.googleapis.com":
            check(address.path == "/token", 503)
        operation = (
            "map" if address.path.endswith("/maps") else "download" if "/tiles/" in address.path else "sdk"
        )
        budget = series_request.get()
        if budget:
            checkpoint, deadline = budget
            checkpoint()
            check(monotonic() < deadline, 503)
        lease = self.controller.acquire(
            project=self.project, operation=operation, background=background_traffic.get()
        )
        try:
            timeout = 5 if not budget else min(45, max(0.1, deadline - monotonic()))
            if budget:
                checkpoint()
                check(monotonic() < deadline, 503)
            with httpx.Client(timeout=timeout, trust_env=False, follow_redirects=False) as client:
                with client.stream(method, uri, content=body, headers=headers) as response:
                    data = bytearray()
                    deadline = deadline if budget else monotonic() + 7
                    for part in response.iter_bytes():
                        if budget:
                            checkpoint()
                        check(monotonic() < deadline and len(data) + len(part) <= 8 * 1024 * 1024, 503)
                        data.extend(part)
                    lease.response(
                        response.status_code,
                        response.headers.get("retry-after"),
                        content=bytes(data[:16384]) if response.status_code == 429 else None,
                    )
                    if response.status_code in (429, 502, 503, 504):
                        from fastapi import HTTPException
                        raise HTTPException(503, "Origem GEE temporariamente indisponível",
                                            headers={"Retry-After": response.headers.get("retry-after", "5")})
                    return httplib2.Response({**response.headers, "status": response.status_code}), bytes(data)
        except Exception:
            lease.status = "error"
            raise
        finally:
            lease.release()


def select_scenes(features, collection, required_bands):
    check(isinstance(features, list) and len(features) <= MAX_SCENES, 503)
    scenes = []
    best = None
    for feature in features:
        asset = feature.get("id", "")
        version = feature.get("version")
        if isinstance(version, str) and re.fullmatch(r"[1-9][0-9]{0,15}", version):
            version = int(version)
        check(
            isinstance(asset, str)
            and asset.startswith(collection + "/")
            and re.fullmatch(r"[A-Za-z0-9_./-]+", asset)
            and ".." not in asset
            and type(version) is int
            and 0 < version <= 2**53 - 1,
            503,
        )
        bands = {band["id"] for band in feature["bands"]}
        scenes.append({"id": asset, "version": version})
        # A ordem vai da cena mais nublada para a menos nublada.
        if required_bands and bands.issuperset(required_bands):
            best = scenes[-1]
    if best:
        return {"mode": "best", "scenes": [best]}
    return {"mode": "fallback" if required_bands else "mosaic", "scenes": scenes}


class GeeScience:
    def __init__(self, credential_file, admission_file, catalog_loader):
        self.catalog_loader = catalog_loader
        self.credential_file = credential_file
        self.admission_file = admission_file
        self.ready = False
        self.key = (str(credential_file), str(admission_file))

    def initialize(self):
        with _SDK_LOCK:
            if self.ready:
                return
            if _SDK_STATE:
                check(_SDK_STATE["key"] == self.key, 503)
                _SDK_STATE["users"] += 1
                self.ready = True
                return
            import redis
            from google.oauth2.service_account import Credentials
            from app.core.gee_admission import configured_limits, RedisAdmission, skip_deprecated_assets_lookup

            def read_file(path, maximum):
                with Path(path).open("rb") as stream:
                    value = stream.read(maximum + 1)
                check(len(value) <= maximum, 503)
                return value

            info = json.loads(read_file(self.credential_file, 65536))
            project = info["project_id"]
            check(
                re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", project)
                and info["token_uri"] == "https://oauth2.googleapis.com/token",
                503,
            )
            credentials = Credentials.from_service_account_info(info, scopes=ee.oauth.SCOPES)
            limits = configured_limits()
            uri = read_file(self.admission_file, 8192).decode("ascii").strip()
            check(uri.startswith(("redis://", "rediss://")), 503)
            redis_client = redis.Redis.from_url(
                uri,
                decode_responses=True,
                socket_connect_timeout=0.25,
                socket_timeout=0.25,
                retry_on_timeout=False,
                max_connections=8,
            )
            transport = PrivateGeeTransport(project, RedisAdmission(redis_client, limits, require_policy=True))
            try:
                skip_deprecated_assets_lookup()
                ee.Initialize(credentials, project=project, http_transport=transport)
                ee.data.setMaxRetries(0)
            except Exception:
                redis_client.close()
                ee.Reset()
                raise
            _SDK_STATE.update(key=self.key, users=1, redis=redis_client)
            self.ready = True

    def close(self):
        with _SDK_LOCK:
            if self.ready:
                self.ready = False
                _SDK_STATE["users"] -= 1
                if not _SDK_STATE["users"]:
                    ee.Reset()
                    _SDK_STATE["redis"].close()
                    _SDK_STATE.clear()

    def freeze(self, config, point, year, period, month, checkpoint):
        self.initialize()
        sensor = config["sensor"]
        version = self.catalog_loader()
        collection, definitions = catalog_definitions(version, config, year)
        dates = dict(zip(("dtStart", "dtEnd"), period_dates(period, year, month or 1)))
        regions = self.select_regions(sensor, collection, dates, definitions, config["profile"],
                                      window(point, config["zoomLevel"]), {}, checkpoint)
        if not any(value["scenes"] for value in regions.values()):
            return None
        return {
            "acquisition": {"sensor": sensor, "collection": collection, "dates": dates, "regions": regions},
            "renderVersion": RENDER_VERSION,
            "defaultProfile": config["profile"],
            "catalogDigest": version["digest"],
            "catalogRevision": version["_id"],
            "profiles": definitions,
        }

    def derive(self, frozen, tiles, checkpoint):
        self.initialize()
        check(frozen["renderVersion"] == RENDER_VERSION, 503)
        acquisition = frozen["acquisition"]
        regions = self.select_regions(acquisition["sensor"], acquisition["collection"], acquisition["dates"],
                                      frozen["profiles"], frozen["defaultProfile"], tiles,
                                      acquisition["regions"], checkpoint)
        if not any(value["scenes"] for value in regions.values()):
            return None
        return {**frozen, "acquisition": {**acquisition, "regions": regions}}

    @staticmethod
    def select_regions(sensor, collection, dates, definitions, profile, tiles, inherited, checkpoint):
        from app.visualization.landsat_image import ordered_landsat_images

        landsat = sensor == "landsat"
        regions = {}
        deadline = monotonic() + 480
        for tile in tiles:
            key, bbox = tile_region(tile["x"], tile["y"], tile["z"])
            if key in regions:
                continue
            if key in inherited:
                regions[key] = inherited[key]
                continue
            checkpoint()
            check(monotonic() < deadline, 503)
            geom = ee.Geometry.BBox(*bbox)
            if landsat:
                images = ordered_landsat_images(geom, dates, collection)
            else:
                images = (
                    ee.ImageCollection(collection)
                    .filterDate(dates["dtStart"], dates["dtEnd"])
                    .filterBounds(geom)
                    .sort("CLOUDY_PIXEL_PERCENTAGE", False)
                )
            count = images.size().getInfo()
            check(type(count) is int and 0 <= count <= MAX_SCENES, 503)
            result = images.limit(MAX_SCENES + 1).getInfo()
            check(
                isinstance(result, dict)
                and isinstance(result.get("features"), list)
                and len(result["features"]) == count,
                503,
            )
            bands = definitions[profile]["visparam"]["bands"] if landsat else None
            regions[key] = select_scenes(result.get("features"), collection, bands)
        return regions

    def render(self, frozen, profile, z, x, y, checkpoint):
        from app.visualization.indices import resolve_visualization
        from app.visualization.landsat_image import build_landsat_best, empty_image_with_bands

        checkpoint()
        self.initialize()
        check(frozen["renderVersion"] == RENDER_VERSION, 503)
        region, _ = tile_region(x, y, z)
        recipe = frozen["acquisition"]["regions"][region]
        spec = frozen["profiles"][profile]
        scenes = [ee.Image(asset["id"], asset["version"]) for asset in recipe["scenes"]]
        if not scenes or recipe["mode"] == "fallback" and profile != frozen["defaultProfile"]:
            image = empty_image_with_bands(spec["visparam"]["bands"])
        elif recipe["mode"] in ("best", "fallback"):
            image = ee.Image(build_landsat_best(ee.ImageCollection.fromImages(scenes), spec["visparam"]))
        else:
            image = ee.ImageCollection.fromImages(scenes).select(*spec["select"]).mosaic()
        image, vis = resolve_visualization(image, spec["visparam"])
        mapping = ee.data.getMapId({"image": image, "format": "png", **vis})
        checkpoint()
        return mapping["tile_fetcher"].fetch_tile(x, y, z)
