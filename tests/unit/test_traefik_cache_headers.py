from pathlib import Path

import yaml


def test_proxy_nao_sobrescreve_o_cache_control_da_aplicacao():
    config = yaml.safe_load(Path('config/traefik/traefik-optimized.yml').read_text())
    middlewares = config['http']['middlewares']
    assert 'Cache-Control' not in middlewares['cache-headers-tiles']['headers']['customResponseHeaders']
    assert 'image/png' in middlewares['compress']['compress']['excludedContentTypes']
