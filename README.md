# 🗺️ Tiles API - High Performance

Sistema de alta performance para servir tiles geográficos com cache híbrido, otimizado para milhões de requisições por segundo.

## 🚀 Quick Start

### Com Docker Compose (Recomendado)
```bash
# 1. Clone o repositório
git clone <seu-repositorio>
cd tiles

# 2. Configure credenciais GEE
cp .service-accounts/gee.json.example .service-accounts/gee.json
# Edite com suas credenciais

# 3. Inicie todos os serviços
docker compose up -d

# 4. Configure MinIO
./scripts/setup-minio-simple.sh
```

### Com UV (Desenvolvimento)
```bash
# 1. Instale UV
curl -LsSf https://astral.sh/uv/install.sh | sh

# 2. Configure ambiente
uv venv
source .venv/bin/activate
uv pip install -r requirements.txt

# 3. Inicie serviços auxiliares
docker compose -f docker/docker-compose.services.yml up -d

# 4. Execute aplicação
./scripts/run_local_dev.sh
```

## 📁 Estrutura do Projeto

```
tiles/
├── app/                    # Código da aplicação
│   ├── api/               # Endpoints REST
│   ├── cache_hybrid.py    # Sistema de cache híbrido
│   └── prewarm.py         # Pre-warming de tiles
├── config/                # Configurações
│   ├── minio/            # Políticas S3/MinIO
│   ├── nginx/            # Configuração Nginx
│   └── prometheus.yml    # Métricas
├── docker/                # Docker compose extras
├── docs/                  # Documentação detalhada
├── scripts/               # Scripts utilitários
└── docker-compose.yml     # Stack principal
```

## 🔧 Configuração

### Variáveis de Ambiente

Copie o arquivo `.env.example` para `.env` e ajuste os valores:

```bash
cp .env.example .env
```

#### Variáveis Principais

| Variável | Descrição | Valor Padrão |
|----------|-----------|---------------|
| **TILES_ENV** | Ambiente de execução | `development` |
| **PORT** | Porta do servidor | `8083` |
| **GEE_SERVICE_ACCOUNT_FILE** | Credenciais Google Earth Engine | `./.service-accounts/gee.json` |
| **SKIP_GEE_INIT** | Pular inicialização do GEE | `false` |
| **REDIS_URL** | URL de conexão Redis/Valkey | `redis://localhost:6379` |
| **S3_ENDPOINT** | Endpoint S3/MinIO | `http://localhost:9000` |
| **S3_ACCESS_KEY** | Chave de acesso S3 | `minioadmin` |
| **S3_SECRET_KEY** | Chave secreta S3 | `minioadmin` |
| **S3_BUCKET** | Nome do bucket | `tiles-cache` |
| **WORKERS** | Número de workers | `32` |
| **WORKER_CONNECTIONS** | Conexões por worker | `2000` |
| **MAX_REQUESTS** | Requisições antes de restart | `10000` |
| **RATE_LIMIT_PER_MINUTE** | Limite de requisições/min | `1000` |
| **LIFESPAN_URL** | TTL da URL do EE (horas) | `24` |
| **LOG_LEVEL** | Nível de log | `INFO` |

### Configuração no IntelliJ IDEA / PyCharm

1. **Opção 1**: Use o arquivo de configuração pronto
   - O arquivo `.idea/runConfigurations/Tiles_API.xml` já está configurado
   - Abra o projeto no IntelliJ/PyCharm e a configuração aparecerá automaticamente

2. **Opção 2**: Configure manualmente
   - Run → Edit Configurations → Add New Configuration → Python
   - Script path: `main.py`
   - Environment variables: copie o conteúdo de `tiles.env`

### Endpoints Principais
- `GET /api/layers/landsat/{x}/{y}/{z}` - Tiles Landsat
- `GET /api/layers/s2_harmonized/{x}/{y}/{z}` - Tiles Sentinel-2
- `GET /api/cache/stats` - Estatísticas do cache
- `GET /health` - Health check

### API V2: token do Keycloak em todos os endpoints

Toda rota de `/api/...` tem equivalente em `/api/v2/...`, inclusive as imagens, e a V2 só responde a um token válido do Keycloak do LAPIG (`Authorization: Bearer`). A leitura de tiles, cenas, séries e catálogo é liberada aos clients autorizados; os pedidos que enfileiram trabalho (`POST bdc/selection-jobs` e `POST layers/stac/series/context`) as rotas de exploração (`POST explore/map`, `explore/scenes` e `explore/series`) e a leitura de arquivos de catálogos de terceiros (`POST cog/tile`) ficam restritos à conta de serviço da `tvi-api`; as demais operações exigem o papel `tvi_super_admin`. As respostas saem com `Cache-Control: private, no-store`, para que nenhum proxy as compartilhe; no Traefik, a V2 usa o roteador `tiles-v2`, sem o middleware de cache público. Quando o [tiles-edge](tiles-edge/README.md) está no ar, ele entrega os mosaicos em cache da V2, com a permissão que `GET /api/v2/tile-grant` informa para cada token.

| Variável | Descrição | Valor Padrão |
|----------|-----------|---------------|
| **TILES_V2_CLIENTS** | Clients (`azp`) aceitos na V2 | `tvi-app,tvi-api,tvi-sa` |
| **TILES_V2_SERVICE_CLIENTS** | Clients cuja conta de serviço pode enfileirar seleções do BDC e séries STAC e usar as rotas de exploração (`POST`) | `tvi-api,tvi-sa` |
| **TILES_V2_AUDIENCES** | Audiências aceitas (`aud`) | `tvi-api,imagery-v2-api` |
| **TILES_V1_PUBLIC** | `false` fecha a V1 e a documentação; restam `/health/light` e `/metrics` | `true` |
| **TILES_KEYCLOAK_CLIENT_ID** | Client confidencial usado pelo tiles ao chamar a `tvi-api` | `tiles-sa` |
| **TILES_KEYCLOAK_CLIENT_SECRET** | Segredo desse client; aceita o sufixo `_FILE` | - |

Na implantação em Swarm, `prod.compose.yml` repassa aos contêineres as variáveis definidas no ambiente de quem executa `docker stack deploy`, além de `TVI_API_URL`. O segredo do client vai por Docker secret: crie-o no Swarm, informe o nome em `TILES_KEYCLOAK_SECRET_NAME` e aplique também o arquivo `prod.tvi.compose.yml`:

```bash
docker stack deploy -c prod.compose.yml -c prod.tvi.compose.yml prod_tiles --with-registry-auth
```

Uma implantação posterior sem o segundo arquivo retira o segredo dos workers.

O envio ao `main` também implanta: `.github/workflows/prod.yml` publica a imagem, e o `zelador` reaplica no servidor um único arquivo, o `prod.compose.yml`. Para que essa rotina mantenha o segredo, colocar no lugar dele a junção dos dois:

```bash
S3_ACCESS_KEY='${S3_ACCESS_KEY:?}' S3_SECRET_KEY='${S3_SECRET_KEY:?}' FLOWER_BASIC_AUTH='${FLOWER_BASIC_AUTH:?}' docker stack config -c prod.compose.yml -c prod.tvi.compose.yml > prod.servidor.yml
```

No arquivo gerado, as três credenciais ficam só por referência, e a implantação é recusada quando uma delas falta no ambiente do executor. As demais variáveis são gravadas com o valor que tiverem nesse momento: defini-las antes de gerar o arquivo.

Para que a `tvi-api` não apresente ao tiles a mesma conta de serviço com que administra usuários no Keycloak, ela usa um client próprio (`tvi-sa`, só com a audiência `imagery-v2-api`), já incluído nos padrões de `TILES_V2_CLIENTS` e `TILES_V2_SERVICE_CLIENTS`. Depois de configurá-lo na `tvi-api`, retire `tvi-api` das duas listas.

A entrada reconhece a conta de serviço pelo `preferred_username` (`service-account-<client>`), do escopo `profile`; na falta dele, pelo `client_id` que o Keycloak grava nos tokens de `client_credentials`. O client precisa emitir um dos dois; caso contrário, os `POST` de serviço respondem 403 e todas as chamadas da plataforma dividem a cota de uma única pessoa.

Se o Keycloak ficar indisponível, as chaves de assinatura já conhecidas continuam aceitas por até 10 minutos desde a última atualização.

Com `TILES_V1_PUBLIC=true`, as mesmas imagens continuam públicas pela V1: feche-a assim que os consumidores antigos migrarem. Com a V1 fechada, toda verificação de saúde externa deve usar `/health/light`, pois `/health` passa a responder 404.

O aplicativo de `app/v2/main.py` é um processo separado, com rotas próprias em `/api/v2/imagery` e `/api/v2/campaigns`. Quando os dois forem publicados no mesmo host, o proxy deve encaminhar a ele apenas `/api/v2/campaigns`, `/api/v2/imagery/readiness` e `/api/v2/imagery/catalog/`; o restante de `/api/v2` pertence ao aplicativo principal.

### Miniatura por ponto (provider `inspace`)

Só na V2. Em vez de um mapa de peças por período, o serviço pede ao Earth Engine uma única miniatura em torno do ponto inspecionado, guarda-a no cache e recorta dela as peças XYZ pedidas. As rotas são as mesmas, com `provider=inspace` e a janela:

```
GET /api/v2/layers/{landsat|s2_harmonized}/{x}/{y}/{z}?provider=inspace&lon=&lat=&half_window=&period=&year=&month=&visparam=&compositeMode=
GET /api/v2/imagery/{layer}/{x}/{y}/{z}?provider=inspace&lon=&lat=&half_window=&imageId=&visparam=
GET /api/v2/capabilities/?provider=inspace
```

| Parâmetro | Regra |
|-----------|-------|
| `lon`, `lat` | Ponto inspecionado, em graus |
| `half_window` | Meia largura da janela no terreno, de 250 a 40.000 m |
| `compositeMode` | `MEDIAN` (padrão): mediana sem nuvem de até 30 cenas do período, as 20 menos nubladas que cobrem o ponto e as 10 menos nubladas do restante da janela. No Landsat, também `BEST_IMAGE` (a cena menos nublada que cobre o ponto, com a nuvem visível) e `MOSAIC` (o mosaico do provider padrão). O Sentinel-2 só tem a mediana |

Ano, período, visualização, zoom e identificador de cena passam pelas mesmas validações das rotas sem `provider`, com as mesmas respostas de erro, inclusive a faixa de zoom de cada rota (6 a 18 no mosaico, 3 a 18 na cena) e o corpo JSON da rota de cena para pedidos inválidos. Sem a identidade da V2, as rotas respondem 404. `compositeMode=MEDIAN` sem `provider=inspace` é recusado.

A miniatura sai em EPSG:3857, com 256, 512 ou 1.024 px de lado: o menor tamanho que comporta os pixels nativos (30 m no Landsat, 10 m no Sentinel-2). O contraste é esticado do percentil 2 ao 98 dos pixels sem nuvem, com um único par de limites para as três bandas na escala da visualização, o que mantém a chave de cores das demais imagens do TVI; visualizações de índice com paleta mantêm os limites fixos.

Respostas próprias do provider, sempre com `X-Tile-Provider: inspace`:

| Situação | Resposta |
|----------|----------|
| Peça fora da janela | 200, PNG transparente, `X-Tile-Status: outside_window`, sem consulta ao Earth Engine |
| Período ou cena sem nenhum pixel | 200, PNG transparente, `X-Tile-Status: no_data`; a ausência fica registrada por 24 h |
| Cota do Earth Engine ocupada | 503 com `Retry-After` |
| Miniatura não concluída em 50 s | 504, `X-Error-Reason: ee_timeout` |
| Expressão recusada pelo Earth Engine | 502 |
| Outra peça da mesma miniatura nos 15 s seguintes a uma dessas duas falhas | A mesma resposta, sem nova consulta ao Earth Engine |

A miniatura vale 1 ano para anos encerrados e 30 dias para o ano corrente. A chave do cache inclui o conteúdo da visualização: editar uma visualização muda a imagem sem limpar o cache. Uma miniatura de Sentinel-2 com 1.024 px ocupa de 1,5 a 2,6 MB.

### Limites do Google Earth Engine

Os limites `GEE_ADMISSION_*` são gravados no Redis na primeira execução (chave `gee:{admission}:policy`, sem validade) e valem para todos os processos. Um processo com limites diferentes é recusado com `policy_mismatch`, para que duas configurações não disputem a mesma cota. Para alterar os limites, pare todos os processos, remova essa chave e inicie-os com os novos valores.

Na V2, uma pessoa sozinha não esgota a cota. Quem já ocupa `GEE_ADMISSION_CALLER_SHARE` vagas (padrão 5) não toma as últimas `GEE_ADMISSION_CALLER_RESERVE` (padrão 5), que ficam para quem ocupa menos; a taxa por segundo segue a mesma proporção. Com 20 vagas, uma pessoa sozinha chega a 15. A reserva `0` desliga a regra. Esses dois valores não fazem parte da política gravada e podem mudar sem parar os processos. No BDC, a última vaga de leitura nunca vai para quem já ocupa outra. Contas de serviço, tarefas em segundo plano e a V1, que não identifica quem pede, ficam fora dessa divisão.

Quando a cota mensal de um projeto acaba, o Google o coloca em modo restrito: continua atendendo, com menos chamadas simultâneas, sem informar quantas. O serviço passa então a usar o projeto em ritmo reduzido, com um limite próprio, comum a todas as réplicas:

- começa em 4 chamadas simultâneas, cai pela metade a cada nova recusa (mínimo de 1) e sobe 1 a cada 10 respostas aceitas por vaga;
- depois de cada recusa há um recuo de 2 a 60 segundos;
- volta ao normal ao chegar a `GEE_ADMISSION_MAX_CONCURRENT` ou uma hora depois da última recusa;
- o segundo plano espera `GEE_ADMISSION_RESTRICTED_COOLDOWN_SECONDS` (padrão 900) e depois usa no máximo uma vaga, nunca a última.

Os demais projetos não são afetados. `GEE_ADMISSION_WAIT_SECONDS` define quanto um pedido espera pela vaga: com 2 segundos, um projeto restrito atende cerca de metade do que atende com 8. As mudanças de ritmo aparecem no registro, com o identificador resumido do projeto, e em `gee_restricted_events_total`. As recusas saem somadas por motivo, uma linha por minuto em cada processo.

Um processo web que inicia sem conseguir vaga no Earth Engine não encerra: serve o que está em cache e conecta no primeiro pedido que precisar. Enquanto isso, `/health` informa a falta de conexão e `/health/light`, usada pelo balanceador, segue respondendo. Política divergente e credencial inválida encerram a partida.

## 📊 Console de Administração

- **MinIO Console**: http://localhost:9001 (minioadmin/minioadmin)

## 🚀 Performance

### Arquitetura de Cache
```
[CDN] → [Nginx] → [App] → [Cache Híbrido]
                             ├── Redis (metadados)
                             └── S3/MinIO (tiles PNG)
```

### Características
- ✅ Cache multi-camada
- ✅ TTL otimizado (30 dias tiles)
- ✅ Pre-warming automático
- ✅ Rate limiting
- ✅ Compressão gzip
- ✅ Suporta milhões req/s

## 📚 Documentação

- [Guia de Performance](docs/README_PERFORMANCE.md)
- [Políticas MinIO](docs/MINIO_POLICIES.md)
- [Quick Start UV](docs/QUICKSTART_UV.md)

## 🛠️ Desenvolvimento

```bash
# Testes
pytest

# Linting
ruff check .

# Type checking
mypy app/

# Pre-warming manual
python -m app.prewarm popular
```

## 📝 Licença

[Sua licença aqui]

## 🤝 Contribuindo

1. Fork o projeto
2. Crie sua branch (`git checkout -b feature/AmazingFeature`)
3. Commit suas mudanças (`git commit -m 'Add some AmazingFeature'`)
4. Push para a branch (`git push origin feature/AmazingFeature`).
5. Abra um Pull Request
