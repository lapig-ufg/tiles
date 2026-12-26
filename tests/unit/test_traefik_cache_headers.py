from pathlib import Path

import yaml


def test_proxy_nao_define_cache_control_nem_recomprime_png():
    config = yaml.safe_load(Path('config/traefik/traefik-optimized.yml').read_text())
    middlewares = config['http']['middlewares']
    for middleware in middlewares.values():
        assert 'Cache-Control' not in middleware.get('headers', {}).get('customResponseHeaders', {})
    assert 'image/png' in middlewares['compress']['compress']['excludedContentTypes']


def test_rota_do_tiles_edge_mantem_os_cabecalhos_de_seguranca():
    stack = yaml.safe_load(Path('config/swarm/tiles-edge.compose.yml').read_text())
    labels = dict(label.split('=', 1) for label in stack['services']['edge']['deploy']['labels'])
    applied = labels['traefik.http.routers.tiles-edge.middlewares'].split(',')
    assert applied == ['rate-limit-tiles@file', 'secure-headers@file']
