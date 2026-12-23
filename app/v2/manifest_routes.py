import asyncio
import json

from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from app.v2 import manifest_contract as contract
from app.v2.auth import Operation, require

router = APIRouter(prefix="/api/v2/campaigns/{campaign:path}")
WRITE = [require(Operation.CACHE_WRITE)]
READ = [require(Operation.CACHE_READ)]


def unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


async def body(request, limit):
    raw = bytearray()
    try:
        async with asyncio.timeout(5):
            async for chunk in request.stream():
                if len(raw) + len(chunk) > limit:
                    raise HTTPException(413, "Corpo excede o limite")
                raw.extend(chunk)
        return json.loads(raw.decode("utf-8"), object_pairs_hook=unique_fields)
    except (TimeoutError, ClientDisconnect):
        raise HTTPException(408, "Requisição incompleta") from None
    except (ValueError, RecursionError):
        raise HTTPException(422, "JSON inválido") from None


def numeric(value, low, high):
    contract.check(0 < len(value) <= 16 and value.isascii() and value.isdigit())
    result = int(value)
    contract.check(str(result) == value and low <= result <= high)
    return result


def scope(campaign, snapshot=None, run=None):
    contract.check(contract.routable(campaign))
    if snapshot is not None:
        contract.check(contract.matches(snapshot, contract.DIGEST))
    if run is not None:
        contract.check(contract.matches(run, contract.IDENTIFIER))


async def apply(request, name, *args):
    from pymongo.errors import PyMongoError
    from app.v2 import manifest_store

    def execute():
        return getattr(manifest_store, name)(request.app.state.manifest_store.connect(), *args)

    try:
        return await run_in_threadpool(execute)
    except PyMongoError:
        raise HTTPException(503, "Armazenamento indisponível") from None


@router.put("/snapshots/{snapshot}/pages/{index}", dependencies=WRITE)
async def put_page(request: Request, campaign: str, snapshot: str, index: str):
    scope(campaign, snapshot)
    position = numeric(index, 0, contract.MAX_PAGES - 1)
    data = await body(request, 512 * 1024)
    contract.page(data)
    await apply(request, "put_page", campaign, snapshot, position, data)
    return dict(campaignId=campaign, snapshotId=snapshot, index=position)


@router.put("/snapshots/{snapshot}", dependencies=WRITE)
async def confirm(request: Request, campaign: str, snapshot: str):
    scope(campaign, snapshot)
    data = await body(request, 320 * 1024)
    contract.manifest(campaign, snapshot, data)
    await apply(request, "confirm", campaign, snapshot, data)
    return dict(campaignId=campaign, snapshotId=snapshot, state="ready")


@router.put("/cache/runs/{run}", dependencies=WRITE)
async def create_run(request: Request, campaign: str, run: str):
    scope(campaign, run=run)
    data = await body(request, 32 * 1024)
    contract.command(campaign, run, data)
    await apply(request, "create_run", campaign, run, data)
    return dict(campaignId=campaign, runId=run)


@router.get("/cache/runs/{run}", dependencies=READ)
async def get_run(request: Request, campaign: str, run: str):
    scope(campaign, run=run)
    row = await apply(request, "get_run", campaign, run)
    return dict(campaignId=campaign, runId=run, state=row["state"], preparation=row["preparation"])


@router.post("/cache/runs/{run}/items/lookup", dependencies=READ)
async def lookup(request: Request, campaign: str, run: str):
    scope(campaign, run=run)
    data = await body(request, 16 * 1024)
    contract.fields(data, "itemIds")
    ids = contract.items(data["itemIds"])
    found = await apply(request, "membership", campaign, run, ids)
    return dict(campaignId=campaign, runId=run, itemIds=found)


@router.get("/cache/status/{snapshot}/{version}", dependencies=READ)
async def status(request: Request, campaign: str, snapshot: str, version: str):
    scope(campaign, snapshot)
    return await apply(request, "status", campaign, snapshot, numeric(version, 1, contract.SAFE_INTEGER))


@router.put("/revocations/{confirmation}", dependencies=WRITE)
async def revoke(request: Request, campaign: str, confirmation: str):
    scope(campaign)
    contract.check(contract.matches(confirmation, contract.DIGEST))
    data = await body(request, 32768)
    contract.fields(data, "kind", "ids", "expectedVersion")
    ids = data["ids"]
    contract.check(data["kind"] in ("campaign", "points") and contract.integer(data["expectedVersion"], 1)
                   and isinstance(ids, list) and len(ids) <= 100 and all(contract.routable(item) for item in ids)
                   and len(ids) == len(set(ids)) and (data["kind"] == "campaign") == (len(ids) == 0))
    await apply(request, "revoke_resources", campaign, confirmation, data)
    return dict(campaignId=campaign, confirmation=confirmation, state="revoked")
