# tiles-edge

Serviço em Go que fica na frente da API de tiles. Entrega os PNGs que já estão em cache e
repassa todo o resto, sem alterar, para a API Python.

```
navegador → Traefik ─┬─ /api/layers/{landsat,s2_harmonized}/… → tiles-edge ─┬─ em cache: responde
                     │                                                      └─ o resto: API Python
                     └─ demais rotas ───────────────────────────→ API Python
```

## Regras

- **Só responde quando tem certeza.** O índice no Valkey precisa existir, estar válido e conferir
  com o objeto no S3. Tile fora do cache, chave antiga, ausência comprovada, erro ou parâmetro que
  ele não conhece: a API decide.
- **Só lê o cache.** Quem grava, apaga e gera é a API. O índice é consultado em toda requisição,
  então apagar um tile vale na hora.
- **Não confere login.** Só entram em `EDGE_PUBLIC_LAYERS` camadas públicas. Se uma camada passar a
  exigir login, tire-a da lista **antes**. Requisições com `Authorization` sempre vão para a API.
- **Respeita o fechamento das rotas antigas.** Com `TILES_V1_PUBLIC=false`, nada sai do cache. Se a
  variável ficar diferente da usada pela API, há uma segunda trava: quando `/api/capabilities/` responde
  401, 403, 404 ou 410, o serviço para de usar o cache em até um minuto. `/api/v2/` nunca passa por aqui.
- **Mesmas validações da API.** Ano, período e visparam vêm de `/api/capabilities/`, relido a cada
  minuto. Sem essa leitura, nada é servido daqui.
- **Contrato com a API.** As chaves de cache são montadas nos dois lados. Ao mudar o CORS em `main.py`,
  `app/cache/keys.py`, `app/services/tile.py`, `app/utils/cors.py` ou `app/core/tile_response.py`, rode
  `python scripts/tiles_edge_contract.py` e os testes em Go.

## Desenvolvimento

```bash
cd tiles-edge
go test -race ./...
docker build -t tiles-edge .
```

## Ativação

1. Publique antes a API com `Cache-Control` definido na aplicação (`app/core/tile_response.py`). A rota
   do tiles-edge não usa o middleware `cache-headers-tiles`.
2. Crie no SeaweedFS uma credencial **só de leitura** no bucket `cache` e guarde-a no Swarm:

   ```bash
   read -rs V && printf %s "$V" | docker secret create tiles_edge_s3_access_key -
   read -rs V && printf %s "$V" | docker secret create tiles_edge_s3_secret_key -
   ```

3. Confira os nomes usados em `config/swarm/tiles-edge.compose.yml`: o serviço da API
   (`prod_tiles_tile`), `s3-tiles` e `tile-valkey` precisam ser alcançáveis pela rede
   `tiles-valkey-network`.
4. Suba primeiro só com o repasse. O serviço já recebe o tráfego dessas rotas, mas a API ainda responde tudo:

   ```bash
   TILES_EDGE_PUBLIC_LAYERS= docker stack deploy -c config/swarm/tiles-edge.compose.yml prod_tiles_edge
   ```

5. Ligue as camadas e compare as respostas com URLs reais já em cache. A comparação roda dentro de uma
   réplica da API, que enxerga os dois serviços:

   ```bash
   docker stack deploy -c config/swarm/tiles-edge.compose.yml prod_tiles_edge
   docker exec -i ID_DA_REPLICA sh -c 'cat > /tmp/urls.txt' < urls.txt
   docker exec ID_DA_REPLICA python scripts/tiles_edge_parity.py --api http://127.0.0.1:8080 \
     --edge http://prod_tiles_edge_edge:8080 --urls /tmp/urls.txt
   ```

6. Acompanhe `tiles_edge_requests_total` (`:9090/metrics`, porta interna). Muito `miss` com tile em
   cache indica chaves antigas, que a API ainda atende.

**Desligar:** `docker stack rm prod_tiles_edge`. A rota some do Traefik e o tráfego volta para a API.
Enquanto a stack existir, essas rotas dependem do tiles-edge: se todas as réplicas caírem, os tiles
param até a stack ser removida ou as réplicas voltarem.

## Variáveis

| Variável | Padrão | Uso |
|---|---|---|
| `EDGE_PUBLIC_LAYERS` | vazio | Camadas servidas do cache. Vazio: só repassa |
| `TILES_V1_PUBLIC` | `true` | Mesmo valor da API. `false`: só repassa |
| `EDGE_UPSTREAM` | `http://tile:8080` | API Python |
| `EDGE_CACHE_BYTES` | 256 MiB | Tiles em memória, por réplica |
| `EDGE_LOOKUP_TIMEOUT` | `3s` | Prazo de Valkey e S3 antes de repassar |
| `EDGE_CATALOG_INTERVAL` | `1m` | Releitura das capacidades |
| `EDGE_ADDR`, `EDGE_ADMIN_ADDR` | `:8080`, `:9090` | Tráfego; saúde e métricas |
| `CACHE_MAX_TILE_BYTES` | 8 MiB | Acima disso, repassa |
| `REDIS_URL`, `S3_ENDPOINT`, `S3_BUCKET`, `ALLOW_ORIGINS` | iguais aos da API | |
| `S3_ACCESS_KEY`, `S3_SECRET_KEY` | | Aceitam `_FILE` com o caminho de um segredo |
