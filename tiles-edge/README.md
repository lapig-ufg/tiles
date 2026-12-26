# tiles-edge

Serviço em Go que fica na frente da rota de imagens da inspeção do TVI. Entrega os PNGs que já estão
em cache e repassa todo o resto, sem alterar, para a API do TVI.

```
navegador → proxy ─┬─ /api/v1/campaigns/…/sources/…/tiles/… → tiles-edge ─┬─ em cache: responde
                   │                                                      └─ o resto: API do TVI → API de tiles
                   └─ demais rotas ────────────────────────→ API do TVI
```

Um ponto de 40 anos pede 160 imagens de uma vez. Sem este serviço, cada uma passa pela API do TVI. Com
ele, a API responde a uma pergunta por pessoa e fonte a cada 5 segundos.

## Regras

- **Quem autoriza é a API do TVI.** O tiles-edge envia o token da pessoa a
  `GET /api/v1/campaigns/{campanha}/sources/{fonte}/tile-grant` e recebe a camada, as visualizações, os
  anos e os períodos liberados. A resposta vale 5 segundos, só para aquele token, origem e fonte. O token
  não é guardado: a memória usa um resumo dele.
- **Retirar um acesso leva até 5 segundos para valer** nas imagens que já estão em cache. O mesmo vale
  para desativar uma fonte ou uma conta.
- **Só responde quando tem certeza.** O índice no Valkey precisa existir, estar válido e conferir com o
  objeto no S3. Imagem fora do cache, recusa, erro ou parâmetro que ele não conhece: a API do TVI decide.
- **Só lê o cache.** Quem grava, apaga e gera é a API de tiles. O índice é consultado em toda requisição,
  então apagar uma imagem vale na hora.
- **Limite por pessoa.** A API do TVI informa o limite de imagens por minuto, e o tiles-edge o aplica ao
  que atende. A contagem é de cada réplica, como na API.
- **Só mosaicos do período.** Cenas avulsas, miniaturas por ponto, catálogos STAC e Earth Engine seguem
  na API do TVI. As rotas públicas da API de tiles (`/api/layers/`) não passam por aqui.
- **Contrato com a API de tiles.** As chaves de cache são montadas nos dois lados. Ao mudar
  `app/cache/keys.py` ou `app/services/tile.py`, rode `python scripts/tiles_edge_contract.py` e os testes
  em Go.

## Desenvolvimento

```bash
cd tiles-edge
go test -race ./...
docker build -t tiles-edge .
```

## Ativação

1. Publique antes a versão da API do TVI que tem a rota `tile-grant`. Com uma versão anterior, o
   tiles-edge apenas repassa.
2. Crie no SeaweedFS uma credencial **só de leitura** no bucket `cache` e guarde-a no Swarm:

   ```bash
   read -rs V && printf %s "$V" | docker secret create tiles_edge_s3_access_key -
   read -rs V && printf %s "$V" | docker secret create tiles_edge_s3_secret_key -
   ```

3. Confira os nomes usados em `config/swarm/tiles-edge.compose.yml`: `s3-tiles`, `tile-valkey` e o
   endereço da API do TVI (`TVI_API_UPSTREAM`) precisam ser alcançáveis pelas redes da stack. Se a rota
   do TVI no Traefik usar middlewares, repita-os nos rótulos: esta rota não os herda.
4. Suba primeiro só com o repasse. O serviço já recebe o tráfego da rota, mas a API ainda responde tudo:

   ```bash
   export TVI_HOST=dominio.do.tvi TVI_API_UPSTREAM=http://endereco-da-api:3000
   TILES_EDGE_LAYERS= docker stack deploy -c config/swarm/tiles-edge.compose.yml prod_tiles_edge
   ```

5. Ligue as camadas e compare as respostas com `scripts/tiles_edge_parity.py`, que explica o uso no
   cabeçalho:

   ```bash
   docker stack deploy -c config/swarm/tiles-edge.compose.yml prod_tiles_edge
   ```

6. Acompanhe `tiles_edge_requests_total` (`:9090/metrics`, porta interna). Muito `miss` com imagem em
   cache indica chaves antigas, que a API de tiles ainda atende; `no_grant` são pedidos que a API do TVI não
   liberou ou cuja permissão não chegou a tempo.

Se o proxy do TVI for o nginx, e não o Traefik, retire os rótulos `traefik` da composição e use o bloco
indicado em `nginx/nginx.conf`, no repositório da API do TVI. O nginx precisa estar em uma das redes da
stack, onde o serviço responde por `tiles-edge`. Ele devolve o tráfego à API sozinho quando o
tiles-edge cai.

A API do TVI continua com `TRUST_PROXY_HOPS` igual ao número de proxies **sem contar** o tiles-edge: ele
repassa os cabeçalhos do cliente como os recebeu.

**Desligar:** `docker stack rm prod_tiles_edge`. A rota some do Traefik e o tráfego volta para a API do TVI.
Enquanto a stack existir, essa rota depende do tiles-edge: se todas as réplicas caírem, as imagens param
até a stack ser removida ou as réplicas voltarem.

## Variáveis

| Variável | Padrão | Uso |
|---|---|---|
| `EDGE_LAYERS` | `landsat,s2_harmonized` | Camadas servidas do cache. Vazio: só repassa |
| `EDGE_UPSTREAM` | `http://tvi-api:3000` | API do TVI |
| `EDGE_CACHE_BYTES` | 256 MiB | Imagens em memória, por réplica |
| `EDGE_LOOKUP_TIMEOUT` | `3s` | Prazo da permissão, do Valkey e do S3 antes de repassar |
| `EDGE_ADDR`, `EDGE_ADMIN_ADDR` | `:8080`, `:9090` | Tráfego; saúde e métricas |
| `CACHE_MAX_TILE_BYTES` | 8 MiB | Acima disso, repassa |
| `REDIS_URL`, `S3_ENDPOINT`, `S3_BUCKET` | iguais aos da API de tiles | |
| `S3_ACCESS_KEY`, `S3_SECRET_KEY` | | Aceitam `_FILE` com o caminho de um segredo |
