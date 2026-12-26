"""Compara a API com o tiles-edge antes de ligar o tráfego: mesma resposta, e quanto mais rápido.

Uso, dentro de uma réplica da API:
  python scripts/tiles_edge_parity.py --api http://127.0.0.1:8080 \
      --edge http://prod_tiles_edge_edge:8080 --urls urls.txt

`urls.txt` traz um caminho por linha, como sai do log de acesso:
  /api/layers/landsat/2900/4400/13?period=DRY&year=2020&visparam=landsat-tvi-false
Prefira tiles que já estão em cache: um tile fora do cache é gerado no Earth Engine e gasta cota.
Só usa a biblioteca padrão. Termina com código 1 se alguma resposta divergir.
"""
import argparse
import hashlib
import statistics
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HEADERS = ('content-type', 'cache-control', 'x-error-reason', 'x-tile-status',
           'access-control-allow-origin', 'access-control-expose-headers')
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def fetch(base, path, origin):
    request = urllib.request.Request(base.rstrip('/') + path, headers={'Origin': origin})
    started = time.perf_counter()
    try:
        response = OPENER.open(request, timeout=120)
    except urllib.error.HTTPError as error:
        response = error
    with response:
        body = response.read()
    headers = {name: response.headers.get(name) for name in HEADERS}
    # O proxy mantém o que a API respondeu; X-Cache só existe no acerto do tiles-edge.
    hit = response.headers.get('x-cache') == 'HIT'
    return (response.status, hashlib.sha256(body).hexdigest(), headers), time.perf_counter() - started, hit


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--api', required=True)
    parser.add_argument('--edge', required=True)
    parser.add_argument('--urls', required=True, type=Path)
    parser.add_argument('--origin', default='https://tvi.lapig.iesa.ufg.br')
    parser.add_argument('--concurrency', type=int, default=4)
    args = parser.parse_args()
    paths = [line.strip() for line in args.urls.read_text().splitlines() if line.strip()]

    def compare(path):
        return path, fetch(args.api, path, args.origin), fetch(args.edge, path, args.origin)

    different, hits, api_times, edge_times = [], 0, [], []
    with ThreadPoolExecutor(args.concurrency) as executor:
        for path, (api, api_time, _), (edge, edge_time, hit) in executor.map(compare, paths):
            if api != edge:
                different.append((path, api, edge))
            if hit:
                hits += 1
                api_times.append(api_time)
                edge_times.append(edge_time)
    print(f'{len(paths)} URLs, {len(different)} divergentes, {hits} servidas do cache pelo tiles-edge')
    if hits:
        print(f'Mediana nos acertos: API {statistics.median(api_times) * 1000:.1f} ms, '
              f'tiles-edge {statistics.median(edge_times) * 1000:.1f} ms')
    for path, api, edge in different[:20]:
        print(f'\n{path}\n  API  {api}\n  edge {edge}')
    return 1 if different else 0


if __name__ == '__main__':
    sys.exit(main())
