import numpy as np
from PIL import Image

from app.modules.bdc.visualization import VIS, visualize
from scripts.s2_parity import OUT, PRODUCTS


def read_pair(product):
    with np.load(OUT / (product + '.ms.npz')) as source:
        ms, valid = source['values'], source['valid']
    native = np.stack([np.load(OUT / (product + '.' + band + '.npy')) for band in ('nir08', 'swir16', 'red')])
    gee = np.load(OUT / (product + '.gee.npy'), allow_pickle=False)

    def bands(key, names):
        return np.stack([gee[key + name] for name in names]).astype('int32')

    sr, toa = [bands(key, ('8A', '11', '4')) for key in ('sr', 'toa')]
    common = (valid & (sr != 65535) & (toa != 65535)).all(axis=0)
    if not common.any():
        raise ValueError('Sem cobertura comum')
    return ms, native, sr, toa, common, bands('sr', 'RGB'), bands('toa', 'RGB')


def calibrate(ms, toa, common, low, high):
    # Ajuste linear por banda nos percentis centrais, sem alterar as reflectâncias.
    x, y = [np.percentile(a[:, common], [10, 90], axis=1) for a in (ms, toa)]
    if np.any(x[1] <= x[0]) or np.any(y[1] <= y[0]):
        raise ValueError('Contraste insuficiente')
    scale = (x[1] - x[0]) / (y[1] - y[0])
    return [np.rint((bound - y[0]) * scale + x[0]).astype(int).tolist() for bound in (low, high)]


def main():
    _, low, high, gamma = VIS['tvi-red']
    for i, product in enumerate(PRODUCTS):
        previous, ms, sr, toa, common, sr_rgb, toa_rgb = read_pair(product)
        if i == 0:
            limits = calibrate(ms, toa, common, low, high)
            print('Limites', limits)

        def rgb(a, b, ms=ms, common=common):
            return visualize(ms, common, a, b, gamma)[:, :, :3].transpose(2, 0, 1).astype('int32')

        original, adjusted = rgb(low, high), rgb(*limits)
        print(product, common.sum())
        for label, left, right in [
            ('Renderização padrão', previous, sr),
            ('DN', ms, sr),
            ('L2A', original, sr_rgb),
            ('L1C', original, toa_rgb),
            ('Ajuste', adjusted, toa_rgb),
        ]:
            diff = np.abs(left[:, common] - right[:, common])
            print(
                label,
                'MAE',
                diff.mean(axis=1).round(3),
                diff.mean().round(3),
                'p95',
                np.percentile(diff, 95, axis=1),
                'max',
                diff.max(axis=1),
                'iguais',
                (diff == 0).all(axis=0).sum(),
            )
        _, green_low, green_high, green_gamma = VIS['tvi-green']
        order = [1, 0, 2]
        for bounds, expected in [
            ((green_low, green_high), original),
            ([[v[j] for j in order] for v in limits], adjusted),
        ]:
            green = visualize(ms[order], common, *bounds, green_gamma)
            np.testing.assert_array_equal(green[:, :, :3], expected[order].transpose(1, 2, 0))
        for name, data in [('sr', sr_rgb), ('toa', toa_rgb), ('ms', original), ('cal', adjusted)]:
            rgba = np.dstack((data.transpose(1, 2, 0), common * 255)).astype('uint8')
            Image.fromarray(rgba).save(OUT / (product[11:19] + '-' + name + '.png'))


if __name__ == '__main__':
    main()
