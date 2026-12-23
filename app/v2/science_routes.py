import asyncio
import hashlib
import re
from urllib.parse import unquote_to_bytes
from threading import Event
from time import monotonic

import rfc8785
from fastapi import APIRouter, HTTPException, Request, Response

from app.v2 import manifest_contract as contract
from app.v2.auth import Operation, ServicePrincipal, require
from app.v2.manifest_routes import body, numeric, scope

READER = require(Operation.IMAGERY_READ)
router = APIRouter(prefix="/api/v2", dependencies=[READER])
CAMPAIGN = "/campaigns/{campaign:path}"


def publishes(principal):
    return Operation.CACHE_WRITE.value in principal.scopes


def identifiers(request, tile=False):
    raw = request.scope.get("raw_path", b"")
    segments = raw.split(b"/")
    count = 9 if tile else 6
    tail = segments[-count:]
    prefix = b"/".join(segments[:-count])
    try:
        decoded_prefix = unquote_to_bytes(prefix).decode("utf-8")
        contract.check(
            decoded_prefix in ("/api/v2", request.scope.get("root_path", "").rstrip("/") + "/api/v2")
        )
        contract.check(len(tail) == count and tail[0] == b"campaigns")
        if tile:
            contract.check(tail[2] == b"references" and tail[4] == b"tiles")
            values = [tail[1]]
        else:
            contract.check(tail[2] == b"points" and tail[4] in (b"references", b"resolutions", b"derivations", b"series"))
            values = [tail[1], tail[3]]
        contract.check(all(not re.search(rb"%(?![0-9a-fA-F]{2})", value) for value in values))
        result = [unquote_to_bytes(value).decode("utf-8") for value in values]
        contract.check(all(contract.routable(value) for value in result))
        return result
    except UnicodeError:
        raise HTTPException(422, "Identificador inválido") from None


def resolution_key(campaign, point, data):
    # O cliente usa JSON.stringify com a ordem dos campos do contrato, inclusive nas configurações.
    def ordered(value):
        if isinstance(value, dict):
            return b"{" + b",".join(rfc8785.dumps(k) + b":" + ordered(v) for k, v in value.items()) + b"}"
        if isinstance(value, list):
            return b"[" + b",".join(ordered(v) for v in value) + b"]"
        return rfc8785.dumps(value)

    config = data["configuration"]
    normalized = {
        k: config[k]
        for k in (
            "source",
            "initialYear",
            "finalYear",
            "profile",
            "profiles",
            "configVersion",
            "zoomLevel",
            "manifestPolicy",
            "dispatchPolicy",
        )
    }
    if config["source"] == "gee":
        normalized["sensor"] = config["sensor"]
    else:
        normalized["bdc"] = {
            k: config["bdc"][k]
            for k in ("selectionRevision", "collection", "selectionStrategy", "bufferRadiusM", "periodPolicy")
        }
    payload = {
        "snapshotId": data["snapshotId"],
        "configuration": normalized,
        "year": data["year"],
        "period": data["period"],
    }
    if "month" in data:
        payload["month"] = data["month"]
    return hashlib.sha256(ordered([campaign, point, payload])).hexdigest()


async def execute(request, operation, timeout=8):
    runtime = request.app.state.science
    stop = Event()
    deadline = monotonic() + timeout

    def check():
        if stop.is_set() or monotonic() >= deadline:
            raise HTTPException(503, "Prazo de leitura excedido")

    def run():
        try:
            check()
            return operation(runtime, check)
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(503, "Serviço científico indisponível") from None

    future = asyncio.wrap_future(runtime.submit(run))
    try:
        while True:
            done, _ = await asyncio.wait([future], timeout=0.15)
            if done:
                return future.result()
            if await request.is_disconnected() or monotonic() >= deadline:
                raise HTTPException(503, "Leitura interrompida")
    finally:
        stop.set()
        if not future.done():
            future.add_done_callback(lambda result: None if result.cancelled() else result.exception())


@router.get("/imagery/catalog/{source}")
async def catalog(request: Request, source: str):
    contract.check(source in ("gee", "bdc"), 404)

    def load(runtime, checkpoint):
        if source == "bdc":
            from app.v2.bdc_science import catalog

            return catalog()
        from app.v2.gee_catalog import catalog

        return catalog(runtime.store.connect())

    return await execute(request, load)


@router.put(CAMPAIGN + "/points/{point:path}/resolutions/{key}")
async def resolve(request: Request, campaign: str, point: str, key: str, reader: ServicePrincipal = READER):
    campaign, point = identifiers(request)
    scope(campaign)
    contract.check(contract.routable(point) and contract.matches(key, contract.DIGEST))
    data = await body(request, 32768)
    contract.check(isinstance(data, dict))
    month = data.get("period") == "MONTH"
    contract.fields(data, "snapshotId", "configuration", "year", "period", *(["month"] if month else []))
    config = data["configuration"]
    contract.check(isinstance(config, dict))
    contract.scientific(config, config.get("configVersion"))
    contract.check(
        contract.matches(data["snapshotId"], contract.DIGEST)
        and contract.integer(data["year"], config["initialYear"], config["finalYear"])
        and (
            data["period"] in ("WET", "DRY")
            or month
            and config["source"] == "gee"
            and contract.integer(data["month"], 1, 12)
        )
    )
    contract.check(resolution_key(campaign, point, data) == key, 409)
    from app.v2 import references

    return await execute(
        request, lambda runtime, _: references.resolve(
            runtime.store.connect(), campaign, point, key, data, publish=publishes(reader))
    )


@router.put(CAMPAIGN + "/points/{point:path}/derivations/{identity}")
async def derive(request: Request, campaign: str, point: str, identity: str):
    campaign, point = identifiers(request)
    scope(campaign)
    contract.check(contract.matches(identity, contract.DIGEST))
    data = await body(request, 8192)
    contract.check(isinstance(data, dict))
    from app.v2 import references

    return await execute(request, lambda runtime, _: references.derive(runtime.store.connect(), campaign, point, identity, data))


@router.get(CAMPAIGN + "/points/{point:path}/references/{identity}")
async def history(request: Request, campaign: str, point: str, identity: str):
    campaign, point = identifiers(request)
    scope(campaign)
    contract.check(contract.routable(point) and contract.matches(identity, contract.DIGEST))
    from app.v2 import references

    return await execute(
        request, lambda runtime, _: references.history(runtime.store.connect(), campaign, point, identity)
    )


@router.get(CAMPAIGN + "/references/{identity}/tiles/{profile}/{z}/{x}/{y}.png")
async def tile(request: Request, campaign: str, identity: str, profile: str, z: str, x: str, y: str):
    (campaign,) = identifiers(request, tile=True)
    scope(campaign)
    contract.check(contract.matches(identity, contract.DIGEST) and contract.matches(profile, contract.PROFILE))
    zoom = numeric(z, 0, 30)
    col, row = numeric(x, 0, (1 << zoom) - 1), numeric(y, 0, (1 << zoom) - 1)
    from app.v2 import references

    data = await execute(
        request,
        lambda runtime, checkpoint: references.tile(
            runtime.store.connect(), runtime, campaign, identity, profile, zoom, col, row, checkpoint
        ),
    )
    return Response(data, media_type="image/png")

@router.put(CAMPAIGN + "/points/{point:path}/series/{product}")
async def request_series(request: Request, campaign: str, point: str, product: str,
                         reader: ServicePrincipal = READER):
    from app.v2 import series
    campaign, point = identifiers(request)
    scope(campaign)
    contract.check(product in series.PRODUCTS)
    data = await body(request, 8192)
    return await execute(request, lambda runtime, _: series.ensure(
        runtime.store.connect(), campaign, point, product, data, publish=publishes(reader)))


@router.get(CAMPAIGN + "/points/{point:path}/series/{key}")
async def read_series(request: Request, campaign: str, point: str, key: str):
    from app.v2 import series
    campaign, point = identifiers(request)
    scope(campaign)
    contract.check(contract.matches(key, contract.DIGEST))
    return await execute(request, lambda runtime, _: series.read(runtime.store.connect(), campaign, point, key))
