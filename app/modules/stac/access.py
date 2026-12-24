import hmac
import json
from datetime import datetime, timezone
from typing import Literal

from anyio import from_thread
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, ValidationError
from pymongo.errors import PyMongoError
from redis.exceptions import RedisError
from starlette.concurrency import run_in_threadpool

from app.cache.campaign_manifest import campaign_config
from app.cache.metrics import stac_pending
from app.core import auth
from app.core.stac_runtime import read_secret
from app.core.config import logger, settings
from app.core.mongodb import get_campaigns_collection, get_database

from app.v2.gateway import principal

from .errors import Deferred, Unavailable

SERVICE_ERRORS = (
    BotoCoreError,
    ClientError,
    PyMongoError,
    RedisError,
    ValueError,
    KeyError,
    OSError,
    RuntimeError,
)


class Tile(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid')
    x: int
    y: int
    z: int
    layer: Literal['landsat', 's2_harmonized']
    year: int
    period: Literal['MONTH', 'WET', 'DRY']
    visparam: str
    month: int = 1
    composite_mode: Literal['BEST_IMAGE', 'MOSAIC'] = 'BEST_IMAGE'


class TileContext(BaseModel):
    """Quadrícula já autorizada pela tvi-api, que conhece a campanha, o ponto e a reserva."""
    model_config = ConfigDict(strict=True, extra='forbid')
    x: int
    y: int
    z: int
    layer: Literal['landsat', 's2_harmonized']
    year: int
    period: Literal['MONTH', 'WET', 'DRY']
    visparam: str
    month: int = 1
    stac_mode: Literal['original', 'calibrated'] = 'original'


# Primeiro ano com reflectância de superfície publicada pela Microsoft.
FIRST_YEAR = {'landsat': 1985, 's2_harmonized': 2017}


def permitted(key, value):
    values = settings.get(key, [])
    return isinstance(values, (list, tuple)) and value in values


def enabled(campaign_id):
    return bool(
        campaign_id
        and settings.get('STAC_ENABLED', False) is True
        and permitted('STAC_CAMPAIGNS', campaign_id)
    )


def available():
    return settings.get('STAC_ENABLED', False) is True


def require_exclusive_origin(layer):
    source_key = 'STAC_LANDSAT_SOURCE' if layer == 'landsat' else 'STAC_SENTINEL_SOURCE'
    if (
        settings.get(source_key, 'microsoft') != 'microsoft'
        or settings.get('STAC_AWS_FALLBACK', False) is not False
    ):
        raise HTTPException(409, 'A campanha STAC exige origem exclusiva da Microsoft')


def context_configuration(layer, visparam, mode):
    if not available():
        raise HTTPException(403, 'Provedor STAC não habilitado')
    require_exclusive_origin(layer)
    if not permitted('STAC_PROFILES', visparam):
        raise HTTPException(403, 'Perfil STAC não habilitado')
    years = range(FIRST_YEAR[layer], datetime.now(timezone.utc).year + 1)
    return {'layer': layer, 'years': years, 'profiles': [visparam], 'stac_mode': mode}


def catalog(collections):
    if not available():
        return []
    result = []
    for collection in collections:
        layer = collection['name']
        names = [name for name in collection.get('visparam', []) if permitted('STAC_PROFILES', name)]
        if layer not in FIRST_YEAR or not names:
            continue
        details = [item for item in collection.get('visparam_details', []) if item.get('name') in names]
        result.append(dict(
            collection, provider='stac', visparam=names, visparam_details=details,
            period=['WET', 'DRY', 'MONTH'], visualization=['original', 'calibrated'],
            year=list(range(FIRST_YEAR[layer], datetime.now(timezone.utc).year + 1)),
        ))
    return result


def configuration(campaign):
    if not campaign or not enabled(campaign['_id']):
        raise HTTPException(403, 'Campanha STAC não habilitada')
    try:
        config = campaign_config(campaign, provider='stac')
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    if 'stac_mode' in config:
        require_exclusive_origin(config['layer'])
    names = campaign.get('visParams', campaign.get('visParamsEnable', config['visualizations']))
    config['profiles'] = [name for name in names if permitted('STAC_PROFILES', name)]
    if not config['profiles']:
        raise HTTPException(403, 'Perfil STAC não habilitado')
    return config


def validate(config, values):
    try:
        tile = Tile.model_validate(values)
    except ValidationError:
        raise HTTPException(422, 'Parâmetros STAC inválidos') from None
    if (
        tile.layer != config['layer']
        or tile.year not in config['years']
        or tile.visparam not in config['profiles']
        or not 1 <= tile.month <= 12
        or not 6 <= tile.z <= 18
        or not 0 <= tile.x < 2**tile.z
        or not 0 <= tile.y < 2**tile.z
        or tile.layer == 's2_harmonized'
        and tile.composite_mode != 'BEST_IMAGE'
    ):
        raise HTTPException(422, 'Quadrícula incompatível com a campanha')
    if tile.period != 'MONTH':
        tile.month = 1
    result = tile.model_dump()
    if 'stac_mode' in config:
        result['stac_mode'] = config['stac_mode']
    return result


async def fetch_campaign(campaign_id):
    campaigns = await get_campaigns_collection()
    return await campaigns.find_one({'_id': campaign_id})


async def authorize(request: Request, campaign_id):
    if principal(request) is None:
        credentials = await auth.security(request)
        await auth.verify_super_admin(credentials)
    if not enabled(campaign_id):
        raise HTTPException(403, 'Campanha STAC não habilitada')
    return configuration(await fetch_campaign(campaign_id))


def require_principal(request, campaign_id):
    if principal(request) is None:
        require_service(request.headers.get('Authorization', ''), campaign_id)
    elif not enabled(campaign_id):
        raise HTTPException(403, 'Campanha STAC não habilitada')


def require_context_principal(request, campaign_id):
    """Na V2 a tvi-api já autorizou a campanha: não há lista de campanhas a conferir aqui."""
    if principal(request) is None:
        require_service(request.headers.get('Authorization', ''), campaign_id)
    elif not available():
        raise HTTPException(403, 'Provedor STAC não habilitado')


def require_service(authorization, campaign_id):
    if not authorization.startswith('Bearer '):
        raise HTTPException(401, 'Credencial STAC ausente')
    token = read_secret('STAC_SERVICE_TOKEN')
    if len(token) < 32 or any(ch.isspace() for ch in token):
        raise HTTPException(503, 'Autenticação do serviço STAC indisponível')
    if not hmac.compare_digest(authorization[7:].encode(), token.encode()):
        raise HTTPException(401, 'Credencial STAC inválida')
    if not enabled(campaign_id):
        raise HTTPException(403, 'Campanha STAC não habilitada')


async def _campaign_selection(campaign_id, recipe):
    from .service import selection_id

    db = get_database()
    job = await db.offline_cache_jobs.find_one(
        {'_id': campaign_id, 'config.source': 'stac', 'status': {'$in': ['running', 'completed']}},
        {'run_id': 1},
    )
    if not job:
        return None
    run = job['run_id']
    pin = await db.stac_run_manifests.find_one(
        {'_id': selection_id(run, recipe), 'run': run, 'blocked': {'$ne': True}}, {'selection': 1}
    )
    if not pin:
        return None
    selection = json.loads(pin['selection'])
    expected = {k: v for k, v in recipe.items() if k not in ('x', 'y', 'z')}
    return selection if selection['recipe'] == expected else None


async def _serve(values, **options):
    from . import service

    try:
        return await run_in_threadpool(service.serve, values, **options)
    except Unavailable as exc:
        raise HTTPException(
            503, 'Origem STAC ocupada', headers={'Retry-After': str(max(1, int(exc.retry_after)))}
        ) from None
    except SERVICE_ERRORS as exc:
        logger.warning('Falha na consulta STAC: {}', type(exc).__name__)
        raise HTTPException(503, 'Serviço STAC indisponível', headers={'Retry-After': '30'}) from None


def _tile(result, mode):
    from app.api.layers import _absence_response

    response = _absence_response() if result.data is None else Response(result.data, media_type='image/png')
    response.headers['Cache-Control'] = 'private, no-store'
    response.headers['X-Tile-Provider'] = 'stac'
    response.headers['X-STAC-Visualization'] = mode
    return response


async def context_tile_response(request, context):
    if principal(request) is None:
        raise HTTPException(404)
    config = context_configuration(context.layer, context.visparam, context.stac_mode)
    values = validate(config, context.model_dump(exclude={'stac_mode'}))
    return _tile(await _serve(values, prepare=True), context.stac_mode)


async def tile_response(request, campaign_id, **params):
    authorization = request.headers.get('Authorization', '')
    if authorization.startswith('Bearer '):
        require_principal(request, campaign_id)
        config = configuration(await fetch_campaign(campaign_id))
        if 'stac_mode' not in config or request.headers.get('X-STAC-Visualization') != config['stac_mode']:
            raise HTTPException(409, 'Configuração STAC divergente')
    else:
        config = await authorize(request, campaign_id)
    expected = request.headers.get('X-STAC-Visualization')
    if expected is not None and expected != config.get('stac_mode'):
        raise HTTPException(409, 'Visualização da campanha alterada')
    values = validate(config, params)
    required = request.headers.get('X-STAC-Source')
    if required is not None and (
        required != 'microsoft'
        or (
            settings.get('STAC_LANDSAT_SOURCE', 'microsoft')
            if values['layer'] == 'landsat'
            else settings.get('STAC_SENTINEL_SOURCE', 'microsoft')
        )
        != required
        or settings.get('STAC_AWS_FALLBACK', False) is True
    ):
        raise HTTPException(409, 'Origem incompatível com a comparação')
    def previous_lookup(recipe):
        return from_thread.run(_campaign_selection, campaign_id, recipe)

    result = await _serve(values, campaign_id=campaign_id, previous_lookup=previous_lookup)
    response = _tile(result, config.get('stac_mode', 'original'))
    if required:
        response.headers['X-STAC-Source'] = required
    return response


def normalize_list(config, tiles):
    if not 1 <= len(tiles) <= 10000:
        raise HTTPException(422, 'Quantidade de quadrículas inválida')
    normalized = []
    for item in tiles:
        if set(item) != {'x', 'y', 'z', 'endpoint', 'params'} or not isinstance(item['params'], dict):
            raise HTTPException(422, 'Quadrícula STAC inválida')
        params = dict(item['params'])
        if not set(params) <= {'year', 'month', 'period', 'compositeMode', 'visparam'}:
            raise HTTPException(422, 'Parâmetros de quadrícula inválidos')
        params['composite_mode'] = params.pop('compositeMode', 'BEST_IMAGE')
        params.update(x=item['x'], y=item['y'], z=item['z'], layer=item['endpoint'])
        normalized.append(validate(config, params))
    return normalized


def warm(db, campaign_id, run_id, params):
    from .service import SelectionChanged, serve

    try:
        params = dict(params)
        if campaign_id is None:
            config = context_configuration(params['layer'], params['visparam'], params['stac_mode'])
        else:
            config = configuration(db.campaign.find_one({'_id': campaign_id}))
        if params.pop('stac_mode', None) != config.get('stac_mode'):
            raise SelectionChanged()
        values = validate(config, params)
        result = serve(values, background=True, run_id=run_id, pins=db.stac_run_manifests)
    except HTTPException:
        return {'status': 'failed', 'reason': 'stac_disabled'}
    except SelectionChanged:
        stac_pending.labels('selection_changed').inc()
        return {'status': 'blocked', 'reason': 'stac_selection_changed'}
    except Deferred as exc:
        stac_pending.labels('busy').inc()
        return {'status': 'deferred', 'reason': 'stac_busy', 'retry_after': exc.retry_after}
    except Unavailable as exc:
        return {'status': 'failed', 'reason': 'stac_unavailable', 'retry_after': exc.retry_after}
    except SERVICE_ERRORS as exc:
        logger.warning('Falha na preparação STAC: {}', type(exc).__name__)
        return {'status': 'failed', 'reason': 'stac_unavailable', 'retry_after': 30}
    if result.data is None:
        return {
            'status': 'no_data',
            'expires_at': result.expires_at,
            'evidence': {
                'kind': 'empty_collection' if result.empty else 'stac_no_pixels',
                'count': 0,
                'collection': values['layer'],
                'period': values['period'],
                'year': values['year'],
                'checked_at': datetime.fromtimestamp(result.expires_at - 3600, timezone.utc),
            },
        }
    return {'status': 'already_cached' if result.hit else 'cached', 'expires_at': result.expires_at}
