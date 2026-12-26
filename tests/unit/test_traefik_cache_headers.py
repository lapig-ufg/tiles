import re
from pathlib import Path
from uuid import uuid4

import yaml


def test_proxy_nao_define_cache_control_nem_recomprime_png():
    config = yaml.safe_load(Path('config/traefik/traefik-optimized.yml').read_text())
    middlewares = config['http']['middlewares']
    for middleware in middlewares.values():
        assert 'Cache-Control' not in middleware.get('headers', {}).get('customResponseHeaders', {})
    assert 'image/png' in middlewares['compress']['compress']['excludedContentTypes']


def test_tiles_edge_so_recebe_a_rota_de_imagem_da_inspecao():
    stack = yaml.safe_load(Path('config/swarm/tiles-edge.compose.yml').read_text())
    labels = dict(label.split('=', 1) for label in stack['services']['edge']['deploy']['labels'])
    rule = labels['traefik.http.routers.tiles-edge.rule']
    pattern = re.compile(re.search(r'PathRegexp\(`(.+?)`\)', rule).group(1).replace('$$', '$'))
    source = f'/api/v1/campaigns/{uuid4()}/sources/{uuid4()}'

    assert pattern.match(f'{source}/tiles/13/2900/4400')
    for other in (f'{source}/tile-grant', f'{source}/scenes/13/2900/4400', f'{source}/gee-tiles/13/2900/4400',
                  source, '/api/layers/landsat/2900/4400/13', '/api/v2/layers/landsat/2900/4400/13'):
        assert not pattern.match(other), other
    assert 'Host(`${TVI_HOST' in rule
    networks = stack['services']['edge']['networks']
    assert all(network['aliases'] == ['tiles-edge'] for network in networks.values())
    assert 'tiles.lapig' not in rule
