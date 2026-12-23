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

Toda rota de `/api/...` tem equivalente em `/api/v2/...`, inclusive as imagens, e a V2 só responde a um token válido do Keycloak do LAPIG (`Authorization: Bearer`). A leitura de tiles, cenas, séries e catálogo é liberada aos clients autorizados; os pedidos que enfileiram trabalho (`POST bdc/selection-jobs` e `POST layers/stac/series/context`) ficam restritos à conta de serviço da `tvi-api`; as demais operações exigem o papel `tvi_super_admin`. As respostas saem com `Cache-Control: private, no-store`, para que nenhum proxy as compartilhe; no Traefik, a V2 usa o roteador `tiles-v2`, sem o middleware de cache público.

| Variável | Descrição | Valor Padrão |
|----------|-----------|---------------|
| **TILES_V2_CLIENTS** | Clients (`azp`) aceitos na V2 | `tvi-app,tvi-api` |
| **TILES_V2_SERVICE_CLIENTS** | Clients cuja conta de serviço pode enfileirar seleções do BDC e séries STAC (`POST`) | `tvi-api` |
| **TILES_V2_AUDIENCES** | Audiências aceitas (`aud`) | `tvi-api,imagery-v2-api` |
| **TILES_V1_PUBLIC** | `false` fecha a V1 e a documentação; restam `/health/light` e `/metrics` | `true` |
| **TILES_KEYCLOAK_CLIENT_ID** | Client confidencial usado pelo tiles ao chamar a `tvi-api` | `tiles-api` |
| **TILES_KEYCLOAK_CLIENT_SECRET** | Segredo desse client; aceita o sufixo `_FILE` | - |

Para que a `tvi-api` não apresente ao tiles a mesma conta de serviço com que administra usuários no Keycloak, ela pode usar um client próprio (`tvi-api-tiles`, só com a audiência `imagery-v2-api`): acrescente-o a `TILES_V2_CLIENTS` e a `TILES_V2_SERVICE_CLIENTS` e, depois de configurá-lo na `tvi-api`, retire `tvi-api` das duas listas.

Com `TILES_V1_PUBLIC=true`, as mesmas imagens continuam públicas pela V1: feche-a assim que os consumidores antigos migrarem. Com a V1 fechada, toda verificação de saúde externa deve usar `/health/light`, pois `/health` passa a responder 404.

O aplicativo de `app/v2/main.py` é um processo separado, com rotas próprias em `/api/v2/imagery` e `/api/v2/campaigns`. Quando os dois forem publicados no mesmo host, o proxy deve encaminhar a ele apenas `/api/v2/campaigns`, `/api/v2/imagery/readiness` e `/api/v2/imagery/catalog/`; o restante de `/api/v2` pertence ao aplicativo principal.

### Limites do Google Earth Engine

Os limites `GEE_ADMISSION_*` são gravados no Redis na primeira execução (chave `gee:{admission}:policy`, sem validade) e valem para todos os processos. Um processo com limites diferentes é recusado com `policy_mismatch`, para que duas configurações não disputem a mesma cota. Para alterar os limites, pare todos os processos, remova essa chave e inicie-os com os novos valores.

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
Na V2, uma pessoa sozinha não esgota a cota. Quem já ocupa `GEE_ADMISSION_CALLER_SHARE` vagas (padrão 5) não toma as últimas `GEE_ADMISSION_CALLER_RESERVE` (padrão 5), que ficam para quem ocupa menos; a taxa por segundo segue a mesma proporção. Com 20 vagas, uma pessoa sozinha chega a 15. A reserva `0` desliga a regra. Esses dois valores não fazem parte da política gravada e podem mudar sem parar os processos. No BDC, a última vaga de leitura nunca vai para quem já ocupa outra. Contas de serviço, tarefas em segundo plano e a V1, que não identifica quem pede, ficam fora dessa divisão.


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
