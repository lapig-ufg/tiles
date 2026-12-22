import argparse
import json
from hashlib import sha256
from io import BytesIO
from pathlib import Path

import numpy as np
from PIL import Image


def load_tile(path):
    raw = path.read_bytes()
    with Image.open(BytesIO(raw)) as image:
        if image.size != (256, 256) or image.format not in {'JPEG', 'PNG'}:
            raise ValueError('Imagem incompatível com a grade de 256 × 256')
        return np.asarray(image.convert('RGBA'), dtype=np.int16), image.format, sha256(raw).hexdigest()


def compare(reference, candidate):
    left, encoding, digest = load_tile(reference)
    result = {'reference_sha256': digest, 'format': encoding}
    if not candidate.is_file():
        return dict(result, status='missing_candidate')
    right, kind, checksum = load_tile(candidate)
    if kind != 'PNG':
        raise ValueError('A imagem STAC deve estar em PNG')
    common = (left[:, :, 3] > 0) & (right[:, :, 3] > 0)
    mismatch = int(np.count_nonzero(left[:, :, 3] != right[:, :, 3]))
    delta = np.abs(left[common, :3] - right[common, :3])
    result.update(candidate_sha256=checksum, common_pixels=int(common.sum()), alpha_mismatch=mismatch)
    if not delta.size:
        return dict(result, status='no_common_pixels')
    result.update(max_rgb=delta.max(axis=0).tolist(), mae_rgb=delta.mean(axis=0).tolist(),
                  pixels_over_tolerance=int((delta > 1).any(axis=1).sum()))
    if encoding != 'PNG':
        return dict(result, status='visual_only')
    return dict(result, status='pixel_mismatch' if mismatch or delta.max() > 1 else 'check_scene_order_and_grid')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('reference', type=Path)
    parser.add_argument('candidate', type=Path)
    args = parser.parse_args()
    report = compare(args.reference, args.candidate)
    print(json.dumps(report, indent=2))
    raise SystemExit(0 if report['status'] == 'check_scene_order_and_grid' else 1)
