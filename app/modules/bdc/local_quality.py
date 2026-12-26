import math
import time
from datetime import date, timedelta
from urllib.parse import urlencode

import numpy as np
import rasterio
from pyproj import CRS, Transformer
from rasterio.features import geometry_mask
from rasterio.windows import Window, from_bounds
from shapely.geometry import Point, mapping, shape
from shapely.ops import transform

from .catalog import STAC, parse_acquisition_datetime
from .collection_policy import CMASK_COLLECTIONS, is_cbers, supports_criterion
from .profiles import profiles
from .raster_index import load_index
from .transport import RangeBridge
from .visualization import GDAL_OPTIONS

COLLECTIONS = {'landsat-2': 'qa_pixel', 'S2_L2A-1': 'SCL'}


class CandidateLimitExceeded(ValueError):
    pass


class IncompleteCatalogError(ValueError):
    pass


class SelectionDeadlineExceeded(TimeoutError):
    pass


def point_buffer(lon, lat, radius):
    if not all(math.isfinite(v) for v in (lon, lat, radius)) or not (-180 <= lon <= 180 and -80 <= lat <= 80 and 100 <= radius <= 5000):
        raise ValueError('Ponto inválido ou raio fora do intervalo de 100 a 5.000 metros')
    local = CRS.from_proj4(f'+proj=aeqd +lat_0={lat} +lon_0={lon} +datum=WGS84 +units=m')
    inverse = Transformer.from_crs(local, 4326, always_xy=True)
    return transform(inverse.transform, Point(0, 0).buffer(radius, resolution=64))


def quality_metrics(data, inside, collection, valid_mask=None):
    if collection not in COLLECTIONS and collection not in CMASK_COLLECTIONS:
        raise ValueError('Coleção sem máscara de qualidade compatível')
    values = np.asarray(data)
    inside = np.asarray(inside, dtype=bool)
    valid = inside.copy() if valid_mask is None else inside & valid_mask
    if collection in CMASK_COLLECTIONS:
        # https://brazil-data-cube.github.io/specifications/bands/CMASK.html
        # SR nativo: 0 sem observação, 127 limpo, 255 nuvem; nunca usar overviews interpolados.
        valid &= np.isin(values, [127, 255])
        total, count = int(inside.sum()), int(valid.sum())
        return dict(buffer_pixels=total, valid_pixels=count, valid_pct=100 * count / total if total else 0,
                    eligible=bool(total and count == total),
                    cloud_pct=float(100 * ((values == 255) & valid).sum() / count) if count else None,
                    shadow_pct=None, snow_pct=None, unusable_pct=None, legacy_cloud_snow_count=None,
                    quality_source='local_cmask')
    if collection == 'landsat-2':
        valid &= (values & 1) == 0
        cloud = (values & ((1 << 1) | (1 << 2) | (1 << 3))) != 0
        shadow = (values & (1 << 4)) != 0
        snow = (values & (1 << 5)) != 0
        legacy = (values & ((1 << 3) | (1 << 5))) != 0
    else:
        valid &= np.isin(values, np.arange(2, 12))
        cloud = np.isin(values, [8, 9, 10])
        shadow = values == 3
        snow = values == 11
        legacy = np.zeros_like(valid)
    total, count = int(inside.sum()), int(valid.sum())
    fraction = lambda mask: float(100 * (mask & valid).sum() / count) if count else None
    return dict(buffer_pixels=total, valid_pixels=count,
                valid_pct=100 * count / total if total else 0,
                eligible=bool(total and count == total),
                cloud_pct=fraction(cloud), shadow_pct=fraction(shadow),
                snow_pct=fraction(snow), unusable_pct=fraction(cloud | shadow | snow),
                legacy_cloud_snow_count=int((legacy & valid).sum()) if count else None)


def scene_cloud(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and 0 <= value <= 100 else None


def catalog_rank(row):
    cloud = scene_cloud(row.get('scene_cloud_pct'))
    props = row.get('item', {}).get('properties', {})
    newest = float('inf')
    for value in (row.get('datetime'), props.get('datetime'), row.get('start_datetime'), props.get('start_datetime')):
        acquired = parse_acquisition_datetime(value)
        if acquired is not None:
            newest = -acquired.timestamp()
            break
    return cloud is None, cloud if cloud is not None else 0, newest, row['id']


def rank_rows(rows, criterion):
    if criterion == 'catalog_cloud':
        return sorted((r for r in rows if r['eligible']), key=catalog_rank)
    if criterion not in {'cloud', 'unusable'}:
        raise ValueError('Critério inválido')
    metric = criterion + '_pct'
    return sorted((r for r in rows if r['eligible']), key=lambda r: (
        r[metric], r['unusable_pct'] if r['unusable_pct'] is not None else 0, r['id']))


def read_quality(remote, item, geometry, collection):
    cbers = collection in CMASK_COLLECTIONS
    rejected = dict(eligible=False, cloud_pct=None, shadow_pct=None, snow_pct=None, unusable_pct=None,
                    quality_source='local_cmask', reason='CMASK incompatível ou sem cobertura comprovada')
    if cbers and not footprint_covers(item, geometry):
        return rejected
    asset = item.get('assets', {}).get('CMASK' if cbers else COLLECTIONS[collection])
    if not asset:
        return rejected if cbers else dict(eligible=False, reason='Máscara de qualidade indisponível')
    with RangeBridge(remote) as bridge, rasterio.Env(**GDAL_OPTIONS):
        with rasterio.open(load_index(bridge.url(asset['href']))) as src:
            if cbers:
                # Os metadados STAC de SR descrevem outro codec; 255 nativo é nuvem, não nodata.
                if src.driver != 'GTiff' or src.crs is None or src.count != 1 or src.nodata not in (None, 0):
                    return rejected
            project = Transformer.from_crs(4326, src.crs, always_xy=True)
            projected = transform(project.transform, geometry)
            raw = from_bounds(*projected.bounds, transform=src.transform)
            left, top = math.floor(raw.col_off), math.floor(raw.row_off)
            window = Window(left, top, math.ceil(raw.col_off + raw.width) - left,
                            math.ceil(raw.row_off + raw.height) - top)
            if window.width * window.height > 2_000_000:
                raise ValueError('Janela excede o limite de leitura do experimento')
            data = src.read(1, window=window, boundless=True, masked=True)
            inside = geometry_mask([mapping(projected)], out_shape=data.shape,
                                   transform=src.window_transform(window), invert=True)
            result = quality_metrics(data.filled(0), inside, collection, ~np.ma.getmaskarray(data))
            result.update(resolution=list(src.res), crs=str(src.crs))
            if not result['eligible']:
                result['reason'] = 'CMASK com pixels inválidos ou sem cobertura integral' if cbers else 'Buffer sem cobertura integral de pixels válidos'
            return result


def footprint_covers(item, geometry):
    try:
        footprint = shape(item.get('geometry'))
        return footprint.is_valid and footprint.covers(geometry)
    except (AttributeError, TypeError, ValueError):
        return False


def read_coverage(remote, item, geometry, catalog_collection, check=None):
    result = dict(eligible=False, cloud_pct=None, shadow_pct=None, snow_pct=None,
                  unusable_pct=None, valid_pct=0, buffer_pixels=0, valid_pixels=0,
                  coverage_sampled=False, coverage_method='native_blocks', profiles=[])
    if not footprint_covers(item, geometry):
        return dict(result, reason='Geometria da cena não cobre integralmente o buffer')
    render_profiles = profiles(catalog_collection, item)
    if not render_profiles:
        return dict(result, reason='Bandas de visualização indisponíveis')
    result['profiles'] = [profile['id'] for profile in render_profiles]
    bands = sorted({band for profile in render_profiles for band in profile['bands']})
    percentages = []
    with RangeBridge(remote) as bridge, rasterio.Env(**GDAL_OPTIONS):
        for band in bands:
            if check:
                check()
            asset = item.get('assets', {}).get(band, {})
            if not asset.get('href'):
                return dict(result, reason='Raster de visualização indisponível')
            with rasterio.open(load_index(bridge.url(asset['href']))) as src:
                if src.driver != 'GTiff' or src.crs is None:
                    return dict(result, reason='Raster georreferenciado incompatível')
                project = Transformer.from_crs(4326, src.crs, always_xy=True)
                projected = transform(project.transform, geometry)
                raw = from_bounds(*projected.bounds, transform=src.transform)
                left, top = math.floor(raw.col_off), math.floor(raw.row_off)
                window = Window(left, top, math.ceil(raw.col_off + raw.width) - left,
                                math.ceil(raw.row_off + raw.height) - top)
                band_total = band_count = 0
                for row in range(top, top + int(window.height), 1000):
                    for col in range(left, left + int(window.width), 1000):
                        if check:
                            check()
                        block = Window(col, row, min(1000, left + int(window.width) - col),
                                       min(1000, top + int(window.height) - row))
                        inside = geometry_mask([mapping(projected)],
                                               out_shape=(int(block.height), int(block.width)),
                                               transform=src.window_transform(block), invert=True)
                        total = int(inside.sum())
                        if not total:
                            continue
                        valid = inside.copy()
                        for index in src.indexes:
                            if check:
                                check()
                            data = src.read(index, window=block, boundless=True, masked=True)
                            valid &= ~np.ma.getmaskarray(data) & np.isfinite(data.data)
                        count = int(valid.sum())
                        band_total += total
                        band_count += count
                        result['buffer_pixels'] += total
                        result['valid_pixels'] += count
                        if count != total:
                            return dict(result, valid_pct=100 * band_count / band_total,
                                        reason='Buffer sem cobertura integral de pixels válidos')
                if not band_total:
                    return dict(result, reason='Buffer sem pixels na resolução nativa')
                percentages.append(100 * band_count / band_total)
                result['valid_pct'] = min(percentages)
    result['eligible'] = True
    return result


def search_candidates(remote, collection, geometry, start, end, max_candidates=60, check=None):
    start_date, end_date = date.fromisoformat(start), date.fromisoformat(end)
    if start_date > end_date or (end_date - start_date).days > 366:
        raise ValueError('Escolha um intervalo de até 366 dias')
    found = {}
    for page in range(1, 102):
        if check:
            check()
        query = urlencode(dict(collections=collection, bbox=','.join(map(str, geometry.bounds)),
                               datetime=f'{start}T00:00:00Z/{end}T23:59:59.999999Z', limit=100, page=page))
        response = remote.json(STAC + '/search?' + query)
        if check:
            check()
        items = response.get('features')
        if not isinstance(items, list) or any(not isinstance(item, dict) or not item.get('id') for item in items):
            raise IncompleteCatalogError('Resposta de catálogo inválida; seleção recusada')
        fresh = [item for item in items if item['id'] not in found]
        if items and not fresh:
            raise IncompleteCatalogError('Paginação sem avanço; seleção incompleta recusada')
        found.update((item['id'], item) for item in fresh)
        matched = response.get('numberMatched', response.get('context', {}).get('matched'))
        if len(found) > max_candidates or type(matched) is int and matched > max_candidates:
            raise CandidateLimitExceeded(f'Mais de {max_candidates} cenas no período. Reduza o intervalo para comparar todas as aquisições.')
        if not any(link.get('rel') == 'next' for link in response.get('links', [])) and len(items) < 100:
            if type(matched) is int and matched > len(found):
                raise IncompleteCatalogError('Catálogo truncado; seleção recusada')
            return list(found.values())
    raise IncompleteCatalogError('Catálogo incompleto; seleção recusada')


def partition_candidates(remote, collection, geometry, start, end, check):
    pending = [(date.fromisoformat(start), date.fromisoformat(end))]
    found = {}
    while pending:
        check()
        first, last = pending.pop()
        try:
            items = search_candidates(remote, collection, geometry, first.isoformat(), last.isoformat(), check=check)
        except CandidateLimitExceeded:
            if first == last:
                raise
            middle = first + (last - first) // 2
            pending.extend([(middle + timedelta(days=1), last), (first, middle)])
            continue
        for item in items:
            found.setdefault(item['id'], item)
    return list(found.values())


def compare(remote, collection, lon, lat, radius, start, end, criterion='cloud', max_seconds=180,
            *, partitioned=False, check=None, catalog_collection=None):
    if not supports_criterion(collection, criterion):
        raise ValueError('Critério incompatível com a coleção')
    if catalog_collection is not None and catalog_collection.get('id') != collection:
        raise ValueError('Metadados de coleção incompatíveis')
    started = time.monotonic()
    def checkpoint():
        if time.monotonic() - started >= max_seconds:
            raise SelectionDeadlineExceeded('Prazo de análise excedido; seleção parcial recusada')
        if check:
            check()
    geometry = point_buffer(lon, lat, radius)
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    if first > last or (last - first).days > 366:
        raise ValueError('Escolha um intervalo de até 366 dias')
    candidates = (partition_candidates(remote, collection, geometry, start, end, checkpoint) if partitioned
                  else search_candidates(remote, collection, geometry, start, end, check=checkpoint))
    rows = []
    for item in sorted(candidates, key=lambda item: item['id']):
        checkpoint()
        props = item.get('properties', {})
        if is_cbers(collection):
            quality = read_coverage(remote, item, geometry, catalog_collection or {'id': collection}, check=checkpoint)
            if criterion == 'cloud':
                quality['quality_source'] = 'local_cmask'
                if quality['eligible']:
                    quality.update(read_quality(remote, item, geometry, collection))
        else:
            quality = read_quality(remote, item, geometry, collection)
        cloud = scene_cloud(props.get('eo:cloud_cover'))
        if criterion == 'catalog_cloud':
            quality['quality_source'] = 'catalog' if cloud is not None else 'date'
        rows.append(dict(id=item['id'], item=item, scene_cloud_pct=cloud, **quality))
        checkpoint()
    checkpoint()
    ranked = rank_rows(rows, criterion)
    global_rows = sorted((r for r in rows if r.get('eligible') and scene_cloud(r['scene_cloud_pct']) is not None),
                         key=catalog_rank if criterion == 'catalog_cloud' else lambda r: (r['scene_cloud_pct'], r['id']))
    return dict(collection=collection, lon=lon, lat=lat, radius_m=radius, start=start, end=end,
                criterion=criterion, geometry=mapping(geometry), complete=True,
                evaluated=len(rows), eligible=len(ranked),
                best_local_id=ranked[0]['id'] if ranked else None,
                best_global_id=global_rows[0]['id'] if global_rows else None,
                rows=ranked + [r for r in rows if not r['eligible']],
                seconds=round(time.monotonic() - started, 3),
                policy=('Nuvens da cena no catálogo, valores ausentes por último; desempate pela data mais recente e identificador. '
                        'Geometria cobre o buffer; cobertura raster verificada nas bandas dos perfis. '
                        'Cobertura exata por blocos nativos de até 1.000.000 pixels; nuvens locais não medidas.'
                        if criterion == 'catalog_cloud' else
                        'CMASK SR: 0 sem observação, 127 limpo, 255 nuvem; demais valores inválidos. '
                        'Pixels nativos; geometria e buffer integral válidos; sombra e neve não medidas; desempate por identificador.' if is_cbers(collection) else
                        'Pixels nativos; buffer integral válido; desempate por área inadequada e identificador; sem filtro global de nuvens.'))


def compare_partitioned(remote, collection, lon, lat, radius, start, end, criterion='cloud', max_seconds=480, check=None, *, catalog_collection=None):
    return compare(remote, collection, lon, lat, radius, start, end, criterion, max_seconds,
                   partitioned=True, check=check, catalog_collection=catalog_collection)
