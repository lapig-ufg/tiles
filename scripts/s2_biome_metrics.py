import json

import numpy as np
from PIL import Image

from app.modules.bdc.visualization import VIS, visualize
from scripts.s2_biomes import BANDS, OUT, cases, folder, same_pass
from scripts.s2_calibration import calibrate

PROFILES = ['tvi-red', 'tvi-green', 'tvi-rgb', 'tvi-ndvi']
LIMITS = {
    'tvi-red': ([594, 583, 135], [5499, 4644, 3016]),
    'tvi-green': ([583, 594, 135], [4644, 5499, 3016]),
}


def pair(c):
    directory = folder(c)
    scene = json.loads((directory / 'scene.json').read_text())
    ids = json.loads((directory / 'ids.json').read_text())
    copies = json.loads((directory / 'copies.json').read_text())
    if (
        not same_pass(ids['sr'], ids['toa'])
        or ids['sr'] != scene['product']
        or ids['sr'] not in copies.values()
    ):
        raise ValueError('Revisões incompatíveis')
    raw = np.load(directory / 'microsoft.npy').astype('int32')
    gee = np.load(directory / 'gee.npy')
    sr, toa = [
        np.stack([gee[p + k] for k in ('B8A', 'B11', 'B4', 'B3', 'B2', 'B8')]).astype('int32')
        for p in ('sr', 'toa')
    ]
    valid = ((raw > 0) & (sr != 65535) & (toa != 65535)).all(axis=0) & np.isin(gee['srSCL'], [4, 5, 6])
    ms = np.maximum(raw - 1000, 0)
    return scene, ms, sr, toa, valid


def ndvi(data):
    nir, red = np.asarray(data, dtype=float)
    return np.divide(nir - red, nir + red, out=np.full(red.shape, np.nan), where=(nir + red) != 0)


def error(a, b, mask):
    diff = np.abs(a[mask].astype(float) - b[mask].astype(float))
    if not diff.size:
        raise ValueError('Sem pixels comuns')
    return float(diff.mean())


def score(sample, rgb_limits):
    scene, ms, sr, toa, valid = sample
    result = dict(scene, pixels=int(valid.sum()))
    if not valid.any():
        return result
    result['equal'] = int(((ms == sr).all(axis=0) & valid).sum())
    for profile in PROFILES:
        bands, low, high, gamma = VIS[profile]
        idx = [BANDS.index(k) for k in bands]
        mask = valid.copy()
        is_index = profile == 'tvi-ndvi'
        if is_index:
            indices = [ndvi(a[idx]) for a in (ms, sr, toa)]
            mask &= np.isfinite(indices).all(axis=0)
            result['ndvi_mae'] = error(indices[0], indices[1], mask)
            result['ndvi_l1c'] = error(indices[0], indices[2], mask)
        images = [visualize(a[idx], mask, low, high, gamma, is_index) for a in (ms, sr, toa)]
        stats = {
            'ms_sr': error(images[0][:, :, :3], images[1][:, :, :3], mask),
            'ms_toa': error(images[0][:, :, :3], images[2][:, :, :3], mask),
        }
        if not is_index:
            bounds = rgb_limits if profile == 'tvi-rgb' else LIMITS[profile]
            adjusted = visualize(ms[idx], mask, *bounds, gamma)
            stats['adjusted'] = error(adjusted[:, :, :3], images[2][:, :, :3], mask)
            images.append(adjusted)
        result[profile] = stats
        for key, image in zip(['ms', 'sr', 'toa', 'adjusted'][: len(images)], images, strict=True):
            Image.fromarray(image).save(folder(scene) / (profile + '-' + key + '.png'))
    return result


def rgb_training(samples, excluded):
    _, low, high, _ = VIS['tvi-rgb']
    limits = []
    for c, ms, _, toa, mask in samples:
        if c['biome'] == excluded or mask.sum() < 1000:
            continue
        limits.append(calibrate(ms[2:5], toa[2:5], mask, low, high))
    if not limits:
        raise ValueError('Sem amostras de ajuste')
    return np.rint(np.median(limits, axis=0)).astype(int).tolist()


def main():
    samples = [pair(c) for c in cases()]
    for path in OUT.glob('0-WET-*-clear/scene.json'):
        if (path.parent / 'microsoft.npy').exists():
            samples.append(pair(json.loads(path.read_text())))
    rows = []
    for sample in samples:
        limits = rgb_training(samples, sample[0]['biome'])
        entry = score(sample, limits)
        entry['rgb_limits'] = limits
        rows.append(entry)
        print(entry['biome'], entry['period'], entry['pixels'], entry.get('ndvi_mae'))
    expected = {(c['biome'], c['period']) for c in cases()}
    usable = [(row['biome'], row['period']) for row in rows if row['pixels']]
    if set(usable) != expected or len(usable) != len(expected):
        raise ValueError('A matriz requer uma cena válida por bioma e período')
    summary = {'rgb_median': rgb_training(samples, None), 'scenes': rows}
    (OUT / 'metrics.json').write_text(json.dumps(summary, indent=2, ensure_ascii=False, allow_nan=False))
    valid = [row for row in rows if row['pixels']]
    print('pixels', sum(row['pixels'] for row in valid), 'iguais', sum(row['equal'] for row in valid))
    for profile in PROFILES:
        print(
            profile, {k: round(float(np.mean([r[profile][k] for r in valid])), 5) for k in valid[0][profile]}
        )
    print('ndvi', np.mean([r['ndvi_mae'] for r in valid]), 'rgb', summary['rgb_median'])


if __name__ == '__main__':
    main()
