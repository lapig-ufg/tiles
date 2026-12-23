import hmac
import math
import re
from datetime import datetime, timezone
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, model_validator
from pymongo.errors import DuplicateKeyError

from app.core.stac_runtime import read_secret
from app.v2.gateway import principal
from app.models.vis_params import BandConfig, SatelliteVisParam, VisParam


async def authorize(
    request: Request, credentials: HTTPAuthorizationCredentials | None = Depends(HTTPBearer(auto_error=False))
):
    identity = principal(request)
    if identity is not None:
        if not identity.admin:
            raise HTTPException(403, 'Operação restrita à administração')
        return
    try:
        expected = read_secret('TVI_VIS_PARAMS_TOKEN')
    except (RuntimeError, OSError, UnicodeError):
        expected = ''
    if len(expected) < 32 or any(c.isspace() for c in expected):
        raise HTTPException(503, 'Serviço de perfis indisponível')
    if not credentials or not hmac.compare_digest(credentials.credentials.encode(), expected.encode()):
        raise HTTPException(401, 'Credencial inválida')


router = APIRouter(prefix='/internal/profiles', dependencies=[Depends(authorize)])
SENTINEL = {f'B{i}' for i in range(1, 13)} | {'B8A'}
LANDSAT = {
    f'LANDSAT/{sensor}/C02/T1_L2': {f'SR_B{i}' for i in range(1, 8) if i != 6 or sensor.startswith('LC')}
    for sensor in ('LT05', 'LE07', 'LC08', 'LC09')
}


def validate_rendering(vis: VisParam, available: set[str]):
    channels = 1 if vis.index else len(vis.bands)
    if not vis.bands or not set(vis.bands) <= available or channels not in (1, 3):
        raise ValueError('Bandas incompatíveis com o sensor')
    limits = []
    for value in (vis.min, vis.max, vis.gamma):
        if value is None:
            continue
        values = value if isinstance(value, list) else [value]
        if len(values) not in (1, channels) or not all(math.isfinite(v) for v in values):
            raise ValueError('Número de limites incompatível com os canais')
        limits.append(values * channels if len(values) == 1 else values)
    if any(lo >= hi for lo, hi in zip(limits[0], limits[1])):
        raise ValueError('Intervalo inválido')
    if len(limits) > 2 and min(limits[2]) <= 0:
        raise ValueError('Gama inválida')
    if vis.palette and any(not re.fullmatch(r'#?[a-fA-F0-9]{6}', color) for color in vis.palette):
        raise ValueError('Cor inválida')


class Profile(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    name: str = Field(pattern=r'^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$')
    display_name: str = Field(min_length=1, max_length=150)
    category: Literal['sentinel', 'sentinel2', 'landsat']
    description: str | None = Field(default=None, max_length=2000)
    tags: list[str] = Field(default_factory=list, max_length=32)
    active: bool = True
    band_config: BandConfig | None = None
    vis_params: VisParam | None = None
    satellite_configs: list[SatelliteVisParam] | None = None

    @model_validator(mode='after')
    def validate_sensor(self):
        if self.name in ('landsat_collections', 'sentinel_collections'):
            raise ValueError('Identificador reservado')
        if self.category == 'landsat':
            if not self.satellite_configs or self.vis_params or self.band_config:
                raise ValueError('Informe as configurações por satélite')
            seen = set()
            for item in self.satellite_configs:
                if item.collection_id not in LANDSAT or item.collection_id in seen:
                    raise ValueError('Coleção desconhecida ou duplicada')
                seen.add(item.collection_id)
                validate_rendering(item.vis_params, LANDSAT[item.collection_id])
        else:
            if self.satellite_configs or not self.vis_params:
                raise ValueError('Informe os parâmetros do Sentinel')
            available = SENTINEL
            if self.band_config:
                original = self.band_config.original_bands
                mapped = self.band_config.mapped_bands or original
                if not set(original) <= SENTINEL or len(mapped) != len(original) or len(set(mapped)) != len(original):
                    raise ValueError('Mapeamento de bandas inválido')
                available = set(mapped)
            validate_rendering(self.vis_params, available)
        return self


class Save(BaseModel):
    profile: Profile
    revision: str | None = Field(default=None, pattern=r'^(legacy|[a-f0-9]{32})$')


class LandsatYears(BaseModel):
    model_config = ConfigDict(extra='forbid')
    start_year: int = Field(ge=1972, le=2100)
    end_year: int = Field(ge=1972, le=2100)
    collection: str

    @model_validator(mode='after')
    def validate_range(self):
        if self.collection not in LANDSAT or self.start_year > self.end_year:
            raise ValueError('Coleção ou intervalo inválido')
        return self


class LandsatMapping(BaseModel):
    model_config = ConfigDict(extra='forbid')
    mappings: list[LandsatYears] = Field(min_length=1, max_length=32)
    revision: str | None = Field(default=None, pattern=r'^(legacy|[a-f0-9]{32})$')

    @model_validator(mode='after')
    def validate_sequence(self):
        self.mappings.sort(key=lambda item: item.start_year)
        # Um ano descoberto interrompe a geração das imagens; um ano repetido torna a escolha ambígua.
        if any(b.start_year != a.end_year + 1 for a, b in zip(self.mappings, self.mappings[1:])):
            raise ValueError('Os intervalos devem ser contínuos e sem sobreposição')
        return self


LANDSAT_DEFAULT = [
    {'start_year': first, 'end_year': last, 'collection': f'LANDSAT/{sensor}/C02/T1_L2'}
    for first, last, sensor in (
        (1985, 2011, 'LT05'), (2012, 2013, 'LE07'), (2014, 2024, 'LC08'), (2025, 2100, 'LC09'))
]


def collection():
    from app.core.mongodb import get_database
    return get_database().vis_params


async def refresh():
    from app.visualization.vis_params_db import vis_params_manager
    await vis_params_manager.refresh_cache()


@router.get('')
async def catalog():
    profiles = []
    fields = {key: 1 for key in Profile.model_fields}
    fields['revision'] = 1
    cursor = collection().find({'category': {'$in': ['sentinel', 'sentinel2', 'landsat']}}, fields)
    async for row in cursor.sort('name', 1):
        if row.get('name') != row.pop('_id'):
            continue
        profiles.append({'revision': row.pop('revision', 'legacy'), 'profile': row})
    return {'profiles': profiles, 'bands': {'sentinel': sorted(SENTINEL), **{k: sorted(v) for k, v in LANDSAT.items()}}}


@router.post('/check')
async def check(profile: Profile):
    return profile.model_dump(exclude_none=True)


@router.post('/save')
async def save(request: Save):
    store = collection()
    row = request.profile.model_dump(exclude_none=True)
    now = datetime.now(timezone.utc)
    row.update(_id=row['name'], revision=uuid4().hex, updated_at=now)
    if request.revision is None:
        row['created_at'] = now
        try:
            await store.insert_one(row)
        except DuplicateKeyError:
            raise HTTPException(409, 'Perfil já cadastrado') from None
    else:
        revision = {'$exists': False} if request.revision == 'legacy' else request.revision
        match = {'_id': row['_id'], 'revision': revision, 'category': row['category']}
        changes = {k: v for k, v in row.items() if k != '_id'}
        unset = {key: '' for key in Profile.model_fields if key not in row}
        result = await store.update_one(match, {'$set': changes, '$unset': unset})
        if not result.matched_count:
            raise HTTPException(409, 'O perfil foi alterado')
    await refresh()
    return {'name': row['name'], 'revision': row['revision']}


@router.get('/collections')
async def landsat_years():
    row = await collection().find_one({'_id': 'landsat_collections'})
    if row is None:
        return {'mappings': LANDSAT_DEFAULT, 'revision': None}
    fields = LandsatYears.model_fields
    return {'mappings': [{key: item.get(key) for key in fields} for item in row['mappings']],
            'revision': row.get('revision', 'legacy')}


@router.post('/collections')
async def save_landsat_years(request: LandsatMapping):
    store = collection()
    row = {
        'mappings': [{**item.model_dump(), 'satellite': 'Landsat ' + item.collection.split('/')[1][-1]}
                     for item in request.mappings],
        'revision': uuid4().hex,
        'updated_at': datetime.now(timezone.utc),
    }
    if request.revision is None:
        try:
            await store.insert_one({'_id': 'landsat_collections', **row})
        except DuplicateKeyError:
            raise HTTPException(409, 'As coleções foram alteradas') from None
    else:
        revision = {'$exists': False} if request.revision == 'legacy' else request.revision
        result = await store.update_one({'_id': 'landsat_collections', 'revision': revision}, {'$set': row})
        if not result.matched_count:
            raise HTTPException(409, 'As coleções foram alteradas')
    await refresh()
    return {'revision': row['revision']}
