from pathlib import Path

import yaml


def test_proxy_nao_define_cache_control_nem_recomprime_png():
    config = yaml.safe_load(Path('config/traefik/traefik-optimized.yml').read_text())
    middlewares = config['http']['middlewares']
    for middleware in middlewares.values():
        assert 'Cache-Control' not in middleware.get('headers', {}).get('customResponseHeaders', {})
    assert 'image/png' in middlewares['compress']['compress']['excludedContentTypes']
