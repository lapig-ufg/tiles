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


def _labels(stack, service):
    labels = yaml.safe_load(Path(f'config/swarm/{stack}').read_text())['services'][service]['deploy']['labels']
    return dict(label.split('=', 1) for label in labels)


def _path_pattern(rule):
    return re.compile(re.search(r'PathRegexp\(`(.+?)`\)', rule).group(1).replace('$$', '$'))


def test_tiles_edge_so_recebe_da_v2_a_rota_de_mosaico():
    edge, tiles = _labels('tiles-edge.compose.yml', 'edge'), _labels('prod.compose.yml', 'tile')
    rule = edge['traefik.http.routers.tiles-edge-v2.rule']
    pattern = _path_pattern(rule)

    assert pattern.match('/api/v2/layers/landsat/2900/4400/13')
    assert pattern.match('/api/v2/layers/s2_harmonized/2900/4400/13')
    for other in ('/api/v2/tile-grant', '/api/v2/capabilities/', '/api/v2/layers/stac/grid', '/api/layers/landsat/1/1/13',
                  '/api/v2/imagery/landsat/2900/4400/13', '/api/v2/layers/landsat/2900/4400/13/'):
        assert not pattern.match(other), other
    current = 'traefik.http.routers.tiles-v2.'
    hosts = re.compile(r'Host\(`[^`]+`\)')
    assert hosts.findall(rule) == hosts.findall(tiles[current + 'rule'])
    assert int(edge['traefik.http.routers.tiles-edge-v2.priority']) > int(tiles[current + 'priority'])
    assert edge['traefik.http.routers.tiles-edge-v2.middlewares'] == tiles[current + 'middlewares']


def test_tiles_edge_so_recebe_a_rota_de_imagem_da_inspecao():
    stack = yaml.safe_load(Path('config/swarm/tiles-edge.compose.yml').read_text())
    rule = _labels('tiles-edge.compose.yml', 'edge')['traefik.http.routers.tiles-edge.rule']
    pattern = _path_pattern(rule)
    source = f'/api/v1/campaigns/{uuid4()}/sources/{uuid4()}'

    assert pattern.match(f'{source}/tiles/13/2900/4400')
    for other in (f'{source}/tile-grant', f'{source}/scenes/13/2900/4400', f'{source}/gee-tiles/13/2900/4400',
                  source, '/api/layers/landsat/2900/4400/13', '/api/v2/layers/landsat/2900/4400/13'):
        assert not pattern.match(other), other
    assert 'Host(`${TVI_HOST' in rule
    networks = stack['services']['edge']['networks']
    assert all(network['aliases'] == ['tiles-edge'] for network in networks.values())
    assert 'tiles.lapig' not in rule
