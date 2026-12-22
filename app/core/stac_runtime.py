import json
import os
from pathlib import Path


def read_secret(key):
    path = os.getenv(key + '_FILE')
    if not path:
        return os.getenv(key, '')
    value = Path(path).read_text(encoding='utf-8').rstrip('\r\n')
    if not value or any(c.isspace() for c in value):
        raise RuntimeError(f'Segredo inválido para {key}')
    return value


def configure(settings):
    if os.getenv('STAC_INTERNAL_ONLY') != '1':
        return
    if settings.get('S3_ENDPOINT') not in ('http://s3-tiles:8333', 'https://s3-tiles:8333'):
        raise RuntimeError('O cache requer o armazenamento interno do LAPIG')
    if os.getenv('STAC_SERVICE_TOKEN_FILE') and len(read_secret('STAC_SERVICE_TOKEN')) < 32:
        raise RuntimeError('Token de serviço STAC inválido')
    if (settings.get('STAC_LANDSAT_SOURCE') != 'microsoft'
            or settings.get('STAC_SENTINEL_SOURCE') != 'microsoft'
            or settings.get('STAC_AWS_FALLBACK') is not False
            or set(json.loads(os.getenv('STAC_BUDGETS', '{}'))) != {'earth', 'microsoft'}):
        raise RuntimeError('O STAC de produção permite apenas Earth Search e Microsoft')
