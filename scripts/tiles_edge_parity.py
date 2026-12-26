"""Compara a API do TVI, ou a V2 da API de tiles, com o tiles-edge: mesma resposta, e quanto mais rápido.

Uso, de uma máquina que alcance os dois serviços:
  TVI_TOKEN_FILE=token.txt python scripts/tiles_edge_parity.py --api http://tvi-api:3000 \
      --edge http://prod_tiles_edge_edge:8080 --urls urls.txt

`urls.txt` traz um caminho por linha, como o aplicativo pede:
  /api/v1/campaigns/ID/sources/ID/tiles/13/2900/4400?year=2020&period=DRY&visparam=landsat-tvi-false
Para a V2, `--api` é o endereço da API de tiles, e os caminhos começam por /api/v2/layers/.
O token é o de uma pessoa com acesso à campanha; sem TVI_TOKEN_FILE, compara as recusas.
Prefira imagens que já estão em cache: uma fora do cache é gerada no Earth Engine e gasta cota.
Só usa a biblioteca padrão. Termina com código 1 se alguma resposta divergir ou
se, com token, o tiles-edge não servir nenhuma imagem.
"""
import argparse
import hashlib
import os
import re
import statistics
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

# Variam a cada resposta ou descrevem a conexão. O contador da API não vê o que o tiles-edge atende.
IGNORED = {'date', 'connection', 'keep-alive', 'transfer-encoding', 'content-length', 'x-cache',
           'x-ratelimit-limit', 'x-ratelimit-remaining', 'x-ratelimit-reset', 'x-request-id', 'x-response-time', 'server'}
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def fetch(base, path, origin, token):
    headers = {'Origin': origin}
    if token:
        headers['Authorization'] = f'Bearer {token}'
    request = urllib.request.Request(base.rstrip('/') + path, headers=headers)
    started = time.perf_counter()
    try:
        response = OPENER.open(request, timeout=120)
    except urllib.error.HTTPError as error:
        response = error
    with response:
        body = response.read()
    headers = {name.lower(): value for name, value in response.headers.items() if name.lower() not in IGNORED}
    if response.status >= 400:
        # O corpo da recusa leva a hora do pedido, e o ETag acompanha o corpo.
        headers.pop('etag', None)
        body = re.sub(rb'"timestamp":"[^"]*"', b'', body)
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
    token_file = os.environ.get('TVI_TOKEN_FILE')
    token = Path(token_file).read_text().strip() if token_file else None
    paths = [line.strip() for line in args.urls.read_text().splitlines() if line.strip()]

    def compare(path):
        return path, fetch(args.api, path, args.origin, token), fetch(args.edge, path, args.origin, token)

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
    if token and not hits:
        print('Nenhuma imagem saiu do tiles-edge: a comparação não prova nada')
        return 1
    return 1 if different else 0


if __name__ == '__main__':
    sys.exit(main())
