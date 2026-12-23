"""Compara as referências locais da campanha BDC sem consultar os provedores."""
import argparse
import io
import json
import math
import re
from collections import defaultdict
from pathlib import Path

import numpy as np
from PIL import Image

from app.modules.bdc.profiles import profiles
from app.modules.bdc.service import render_pixels
from app.modules.bdc.transport import digest


class Archive:
    def __init__(self, root):
        self.root = root / 'cache/http'
        self.scenes = {}
        self.events = []
        self.ranges = defaultdict(list)
        self.reassembled = 0
        for path in self.root.glob('*.json'):
            meta = json.loads(path.read_bytes())
            if meta['status'] == 206:
                headers = {k.lower(): v for k, v in meta['headers'].items()}
                span = re.fullmatch(r'bytes (\d+)-(\d+)/(\d+)', headers.get('content-range', ''))
                if span and headers.get('etag') and not headers['etag'].startswith('W/'):
                    self.ranges[meta['url']].append((*map(int, span.groups()), headers['etag'], path))
                continue
            if meta['status'] != 200 or '/stac/' not in meta['url'] or meta['method'] != 'GET':
                continue
            body = path.with_suffix('.body')
            if not body.exists():
                continue
            data = json.loads(body.read_bytes())
            if not isinstance(data, dict):
                continue
            for item in data.get('features', [data]):
                if item.get('assets') and item.get('collection'):
                    self.scenes[item['collection'], item['id']] = item

    def request(self, url, method='GET', byte_range=None):
        key = digest([method, url, byte_range])
        path = self.root / (key + '.json')
        if not path.exists() and byte_range and method == 'GET':
            return self.assemble(url, byte_range)
        meta = json.loads(path.read_bytes())
        if meta['status'] not in (200, 206) or (meta['method'], meta['url'], meta['range']) != (method, url, byte_range):
            raise ValueError('Referência HTTP divergente')
        if any(k.lower() in {'x-tile-error', 'x-error-reason'} for k in meta['headers']):
            raise ValueError('Imagem de erro')
        data = path.with_suffix('.body').read_bytes()
        if method == 'GET' and len(data) != meta['bytes']:
            raise ValueError('Corpo HTTP truncado')
        return meta, data

    def assemble(self, url, interval):
        start, end = map(int, interval.removeprefix('bytes=').split('-'))
        spans = self.ranges[url]
        versions = {(size, tag) for _, _, size, tag, _ in spans}
        if len(versions) != 1:
            raise FileNotFoundError()
        size, tag = versions.pop()
        end = min(size - 1, end)
        position = start
        output = bytearray()
        for lo, hi, _, _, path in sorted(spans):
            if lo > position or hi < position:
                continue
            data = path.with_suffix('.body').read_bytes()
            if len(data) != hi - lo + 1:
                raise ValueError('Intervalo truncado')
            output.extend(data[position - lo:end - lo + 1])
            position = start + len(output)
            if position == end + 1:
                self.reassembled += 1
                return {'status': 206, 'headers': {'Content-Length': str(len(output)),
                        'Content-Range': f'bytes {start}-{end}/{size}', 'ETag': tag}}, bytes(output)
        raise FileNotFoundError()


def rgba(data):
    with Image.open(io.BytesIO(data)) as image:
        if image.size != (256, 256):
            raise ValueError('Dimensão incompatível')
        return np.array(image.convert('RGBA'))


def compare(left, right):
    if left.shape != right.shape or left.ndim != 3 or left.shape[-1] != 4:
        raise ValueError('Imagens incompatíveis')
    a, b = left[..., 3] > 0, right[..., 3] > 0
    delta = left[a & b, :3].astype(float) - right[a & b, :3]
    return dict(pairs=1, valid=int((a & b).sum()), mask=int((a ^ b).sum()),
                pixels=int(a.size), abs=float(np.abs(delta).sum()), squared=float((delta ** 2).sum()),
                exact=int(bool(delta.size) and np.array_equal(left, right)), empty=int(not delta.size))


def check_indices(archive, item, row, stats):
    from urllib.parse import urlsplit

    import rasterio
    from rio_tiler.io import Reader

    from app.modules.bdc.transport import RangeBridge
    from app.modules.bdc.visualization import GDAL_OPTIONS
    from app.modules.stac.series import clear, indices

    landsat = row['source'] == 'landsat-2'
    layer = 'landsat' if landsat else 's2_harmonized'
    baseline = None
    names = {name: name for name in ('nir08', 'red', 'green', 'qa_pixel')}
    if not landsat:
        match = re.search(r'_N(\d{4})_', item['id'])
        if not match:
            stats['missing_baseline'] += 1
            return
        baseline = int(match[1]) / 100
        names = {'nir08': 'B08', 'red': 'B04', 'green': 'B03'}
    bands = {}
    with RangeBridge(archive) as bridge, rasterio.Env(**GDAL_OPTIONS):
        for channel, name in names.items():
            if name not in item['assets']:
                continue
            url = item['assets'][name]['href']
            if urlsplit(url).hostname != 'data.inpe.br':
                raise ValueError('Origem incompatível')
            try:
                with Reader(bridge.url(url)) as reader:
                    tile = reader.tile(row['x'], row['y'], row['z'], tilesize=256,
                                       resampling_method='nearest', reproject_method='nearest')
                    bands[channel] = tile.array[0, 8::16, 8::16].filled(0).astype(int).ravel()
            except rasterio.errors.RasterioError:
                stats['unreadable_bands'] += 1

    if 'qa_pixel' in bands:
        for i, qa in enumerate(bands['qa_pixel']):
            if qa == 0 or 'nir08' not in bands or not bands['nir08'][i]:
                continue
            if not any(name in bands and bands[name][i] for name in ('red', 'green')):
                continue
            stats['quality_samples'] += 1
            if qa & 1:
                stats['quality_fill'] += 1
            else:
                stats['quality_valid'] += 1
                stats['quality_valid_different'] += int(clear('landsat', int(qa)) != (qa & 24 == 0))
            if clear('landsat', int(qa)) != (qa & 24 == 0):
                stats['quality_different'] += 1
                stats[f'quality_bits_{qa & 7}'] += 1
    if 'nir08' not in bands:
        return
    for key, band in [('ndvi', 'red'), ('ndwi', 'green')]:
        if band not in bands:
            continue
        for nir, other in zip(bands['nir08'], bands[band]):
            if not nir or not other:
                continue
            raw = (int(nir), int(other)) if key == 'ndvi' else (int(other), int(nir))
            # A escala em inteiros evita usar o mesmo arredondamento da implementação avaliada.
            if landsat:
                a, b = [v * 275 - 2000000 for v in raw]
            else:
                a, b = [v - (1000 if baseline >= 4 else 0) for v in raw]
            expected = None if min(a, b) < 0 or a + b == 0 else (a - b) / (a + b)
            if landsat and key == 'ndvi' and expected is not None and expected < 0:
                stats['negative_ndvi'] += 1
                expected = None
            actual = indices(layer, baseline, int(nir), int(other) if key == 'ndvi' else None,
                             int(other) if key == 'ndwi' else None)[key]
            stats[key + '_samples'] += 1
            if expected is None or actual is None:
                stats[key + '_mask_different'] += int(expected != actual)
            else:
                stats[key + '_common'] += 1
                stats[key + '_different'] += int(abs(expected - actual) > 0.000000500001)


def measure(root, sample_indices=False):
    seen = set()
    samples = defaultdict(lambda: defaultdict(int))
    archive = Archive(root)
    groups = defaultdict(lambda: defaultdict(float))
    counts = defaultdict(int)
    for path in sorted((root / 'evidence/campaign').glob('*.json')):
        row = json.loads(path.read_bytes())
        if row.get('status') != 'medido':
            counts['not_measured'] += 1
            continue
        source = row['source']
        pairs = []
        try:
            raw = archive.request(row['reference_url'])[1]
            reference = rgba(raw)
            with Image.open(io.BytesIO(raw)) as image:
                encoding = image.format
            saved = rgba((root / 'cache/png' / Path(row['performance']['path']).name).read_bytes())
            pairs = [('archive_gee', reference, saved)]
            if row['stage'] == 'scene':
                item = archive.scenes[source, row['items'][0]]
                key = (item['id'], row['x'], row['y'], row['z'])
                if sample_indices and source in ('landsat-2', 'S2_L2A-1') and key not in seen:
                    seen.add(key)
                    try:
                        check_indices(archive, item, row, samples[source])
                    except FileNotFoundError:
                        samples[source]['missing_ranges'] += 1
                profile = next(p for p in profiles({'id': source}, item) if p['id'] == row['visparam'])
                current = render_pixels(archive, item, profile, row['x'], row['y'], row['z'])
                pairs.extend([('current_gee', reference, current), ('current_archive', saved, current)])
            counts['measured'] += 1
        except (KeyError, FileNotFoundError, ValueError, StopIteration) as exc:
            counts['missing_' + type(exc).__name__] += 1
        for label, left, right in pairs:
            group = source + '/' + row['stage'] + '/' + label
            for k, v in compare(left, right).items():
                groups[group][k] += v
                if label == 'current_gee':
                    groups[group + '/' + encoding][k] += v
    for values in groups.values():
        n = 3 * values['valid']
        absolute, squared = values.pop('abs'), values.pop('squared')
        values['mae'] = absolute / n if n else None
        values['rmse'] = math.sqrt(squared / n) if n else None
    return dict(counts=counts, samples=samples, groups=groups, reassembled=archive.reassembled)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('root', type=Path)
    parser.add_argument('--indices', action='store_true')
    args = parser.parse_args()
    print(json.dumps(measure(args.root, args.indices), sort_keys=True, allow_nan=False))
