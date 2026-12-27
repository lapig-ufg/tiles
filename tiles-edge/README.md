# tiles-edge

Serviço em Go que entrega os PNGs que já estão em cache e repassa todo o resto, sem alterar, à API de
origem. Atende duas rotas, com uma só memória:

```
navegador → proxy ─┬─ TVI:   /api/v1/campaigns/…/sources/…/tiles/… → tiles-edge ─┬─ em cache: responde
                   │                                                             └─ o resto: API do TVI
                   ├─ tiles: /api/v2/layers/{landsat|s2_harmonized}/… → tiles-edge ─┬─ em cache: responde
                   │                                                                └─ o resto: API de tiles
                   └─ demais rotas ───────────────────────────────→ API do TVI ou API de tiles
```

Um ponto de 40 anos pede 160 imagens de uma vez. Sem este serviço, cada uma passa por uma API. Com ele, a
API responde a uma pergunta por pessoa a cada poucos segundos.

## Regras

- **Quem autoriza é a API de origem.** O tiles-edge envia a ela o token da pessoa e recebe o que pode ser
  visto. No TVI, a pergunta é por fonte (`GET /api/v1/campaigns/{campanha}/sources/{fonte}/tile-grant`);
  na V2, por token (`GET /api/v2/tile-grant`). Conferência do token, troca de chaves do Keycloak e CORS
  continuam só nas APIs. O token não é guardado: a memória usa um resumo dele.
- **A permissão vale até 5 segundos**, só para aquele token e origem, e na V2 nunca além do próprio token.
  Depois de 3 segundos ela é renovada em segundo plano, para a demora da API não segurar quem já a tem.
  Retirar um acesso ou desativar uma fonte leva até 5 segundos para valer. Na V2, uma visualização
  desativada segue o catálogo da API de tiles, que o renova a cada 5 minutos.
- **Só responde quando tem certeza.** O índice no Valkey precisa existir, estar válido e conferir com o
  objeto no S3. Imagem fora do cache, recusa, erro ou parâmetro que ele não conhece: a API decide.
- **Registros antigos.** Os gravados sem validade própria valem pelo prazo do registro no Valkey, como na
  API de tiles; sem esse prazo, são repassados.
- **Só lê o cache.** Quem grava, apaga e gera é a API de tiles. O índice é consultado em toda requisição,
  então apagar uma imagem vale na hora.
- **Limite por pessoa.** A API informa o limite de imagens por minuto, e o tiles-edge o aplica ao que
  atende. Na V2, a conta de serviço não tem limite, porque trabalha por todos. A contagem é de cada réplica, como na API.
- **Só mosaicos do período.** Cenas avulsas, miniaturas por ponto, catálogos STAC, Earth Engine e o pedido
  de refazer uma imagem (`X-Tile-Refresh`) seguem na API. As rotas públicas da API de tiles
  (`/api/layers/`) não passam por aqui.
- **Na V2, informe ano, período e visualização.** Com um deles omitido, a API de tiles responde.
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

1. Publique antes as versões da API do TVI e da API de tiles que têm a rota `tile-grant`. Com uma versão
   anterior, o tiles-edge apenas repassa.
2. Crie no SeaweedFS uma credencial **só de leitura** no bucket `cache` e guarde-a no Swarm:

   ```bash
   read -rs V && printf %s "$V" | docker secret create tiles_edge_s3_access_key -
   read -rs V && printf %s "$V" | docker secret create tiles_edge_s3_secret_key -
   ```

3. Confira os nomes usados em `config/swarm/tiles-edge.compose.yml`: `s3-tiles`, `tile-valkey` e os
   endereços das APIs (`TVI_API_UPSTREAM` e `TILES_API_UPSTREAM`) precisam ser alcançáveis pelas redes da stack. Se a rota
   do TVI no Traefik usar middlewares, repita-os nos rótulos: esta rota não os herda.
4. Suba primeiro só com o repasse. O serviço já recebe o tráfego da rota, mas a API ainda responde tudo:

   ```bash
   export TVI_HOST=dominio.do.tvi TVI_API_UPSTREAM=http://endereco-da-api:3000
   TILES_EDGE_LAYERS= docker stack deploy -c config/swarm/tiles-edge.compose.yml prod_tiles_edge
   ```

5. Ligue as camadas e compare as respostas das duas rotas com `scripts/tiles_edge_parity.py`, que explica o uso no
   cabeçalho:

   ```bash
   docker stack deploy -c config/swarm/tiles-edge.compose.yml prod_tiles_edge
   ```

6. Acompanhe `tiles_edge_requests_total` (`:9090/metrics`, porta interna). Muito `miss` com imagem em
   cache indica chaves antigas, que a API de tiles ainda atende; `no_grant` são pedidos que a API não
   liberou ou cuja permissão não chegou a tempo.

Se o proxy do TVI for o nginx, e não o Traefik, retire da composição os rótulos do
roteador `tiles-edge` (mantenha os de `tiles-edge-v2` e os do serviço) e aponte para ele a
variável `TVI_IMAGES_SERVER` do serviço `tvi-web`, no repositório `tvi-app`. O nginx precisa
estar em uma das redes da stack, onde o serviço responde por `tiles-edge`. Ele devolve o tráfego à
API sozinho quando o tiles-edge cai.

A API do TVI continua com `TRUST_PROXY_HOPS` igual ao número de proxies **sem contar** o tiles-edge: ele
repassa os cabeçalhos do cliente como os recebeu.

**Desligar:** `docker stack rm prod_tiles_edge`. As rotas somem do Traefik e o tráfego volta para as APIs.
Para desligar só a V2, retire da composição os rótulos do roteador `tiles-edge-v2` e publique de novo.
Enquanto a stack existir, as duas rotas dependem do tiles-edge: se todas as réplicas caírem, as imagens param
até a stack ser removida ou as réplicas voltarem.

## Variáveis

| Variável | Padrão | Uso |
|---|---|---|
| `EDGE_LAYERS` | `landsat,s2_harmonized` | Camadas servidas do cache. Vazio: só repassa |
| `EDGE_UPSTREAM` | `http://tvi-api:3000` | API do TVI |
| `EDGE_TILES_UPSTREAM` | | API de tiles. Vazio: a V2 não é atendida, e o proxy não deve enviá-la para cá |
| `EDGE_CACHE_BYTES` | 256 MiB | Imagens em memória, por réplica; 1 GiB na composição do Swarm |
| `EDGE_LOOKUP_TIMEOUT` | `3s` | Prazo da permissão, do Valkey e do S3 antes de repassar |
| `EDGE_ADDR`, `EDGE_ADMIN_ADDR` | `:8080`, `:9090` | Tráfego; saúde e métricas |
| `CACHE_MAX_TILE_BYTES` | 8 MiB | Acima disso, repassa |
| `REDIS_URL`, `S3_ENDPOINT`, `S3_BUCKET` | iguais aos da API de tiles | |
| `S3_ACCESS_KEY`, `S3_SECRET_KEY` | | Aceitam `_FILE` com o caminho de um segredo |
