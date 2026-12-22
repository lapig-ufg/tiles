import time
from itertools import zip_longest
from typing import Annotated, Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from redis import Redis

from app.cache.campaign_manifest import fingerprint, stac_viewport
from app.core.config import settings
from . import access, service
from .storage import reserve

LIFETIME = 900


class InspectionHint(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid')
    campaign_id: str = Field(min_length=1, max_length=200)
    point_ids: list[Annotated[str, Field(min_length=1, max_length=256)]] = Field(min_length=1, max_length=2)


def coordinator():
    url = settings.get('STAC_REDIS_URL') or settings.get('REDIS_URL', 'redis://valkey:6379')
    return Redis.from_url(url, socket_connect_timeout=2, socket_timeout=3)


def eligible(campaign):
    config = access.configuration(campaign)
    if 'stac_mode' not in config or config['visualizations'][0] not in config['profiles']:
        raise HTTPException(403, 'Campanha sem perfil regional STAC')
    return config


def enqueue(hint, config):
    from app.tasks.cache_operations import prepare_stac_region

    signature = fingerprint(config)
    ids = list(dict.fromkeys(hint.point_ids))
    key = 'stac:hint:' + fingerprint([hint.campaign_id, signature, ids])
    with coordinator() as redis:
        service.check_coordinator(redis)
        with reserve(redis, key) as lease:
            if redis.exists(key):
                return False
            prepare_stac_region.apply_async(
                args=(hint.campaign_id, ids, signature, int(time.time()) + LIFETIME),
                expires=LIFETIME, countdown=2, retry=False,
            )
            lease.ensure_owned()
            redis.set(key, 1, ex=LIFETIME)
            return True


def targets(config, points):
    # O centro de cada candidato precede os vizinhos. A janela de 512 px limita a leitura a 3 × 3.
    grids = [list(stac_viewport(p, config)) for p in points]
    seen = set()
    groups = {}
    collection = 'sentinel-2-l2a' if config['layer'] == 's2_harmonized' else service.ADAPTIVE
    for rank, tiles in enumerate(zip_longest(*grids)):
        for tile in tiles:
            if tile is None:
                continue
            key = (tile['x'], tile['y'], tile['z'])
            if key in seen:
                continue
            seen.add(key)
            region, bbox = service.region_for(dict(tile, period='DRY'), collection)
            groups.setdefault((rank == 0, region, tuple(bbox)), []).append(tile)
    for group in groups.values():
        for period in config['periods']:
            for tile in group:
                yield dict(tile, layer=config['layer'], year=config['years'][-1], period=period,
                           month=1, visparam=config['visualizations'][0], composite_mode='BEST_IMAGE',
                           stac_mode=config['stac_mode'])


def advance(db, redis, campaign_id, ids, signature, deadline):
    config = eligible(db.campaign.find_one({'_id': campaign_id}))
    if fingerprint(config) != signature:
        return 'stale'
    rows = db.points.find({'campaign': campaign_id, '_id': {'$in': ids},
                           'pointMutationLock': {'$exists': False}}, {'lat': 1, 'lon': 1})
    points = {p['_id']: p for p in rows}
    service.check_coordinator(redis)
    batch = list(targets(config, [points[i] for i in ids if i in points]))
    if not batch:
        return 'complete'
    # Estes marcadores apenas evitam trabalho especulativo. A leitura interativa valida os blocos.
    revision = service.ADAPTIVE if config['layer'] == 'landsat' else config['renderer_revision']
    keys = ['stac:spectral:' + fingerprint([revision, params]) for params in batch]
    for params, key, cached in zip(batch, keys, redis.mget(keys)):
        if time.time() >= deadline:
            return 'expired'
        if cached:
            continue
        with reserve(redis, key) as lease:
            if redis.exists(key):
                continue
            ready = service.prepare_spectra(redis, service.recipe_for(params))
            lease.ensure_owned()
            redis.set(key, 'ready' if ready else 'empty', ex=LIFETIME)
        # Libera o worker entre quadrículas para não monopolizar a fila de baixa prioridade.
        return 'more'
    return 'complete'


class GridSelection(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid')
    campaign_id: str = Field(min_length=1, max_length=200)
    point_id: str | None = Field(default=None, min_length=1, max_length=256)
    layer: Literal['landsat', 's2_harmonized']
