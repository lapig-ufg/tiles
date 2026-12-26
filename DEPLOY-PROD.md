# Deploy em Produção — Pool de Service Accounts GEE

> **Nota — Topologia atual (Docker Swarm).** A produção real roda como stack
> Swarm `prod_tiles`, com 20 réplicas do serviço `tile` distribuídas entre
> `vm1` e `vm2`. O arquivo de stack autoritativo é
> [`config/swarm/prod.compose.yml`](config/swarm/prod.compose.yml) no repositório,
> deployado em `/glusterfs/aplications/services/tiles/prod.compose.yml` via
> `docker stack deploy`. Para rebalanceamento de load balancer e remoção de
> sticky session, consulte
> [`docs/RUNBOOK_LB_REBALANCING.md`](docs/RUNBOOK_LB_REBALANCING.md).
>
> O envio ao `main` dispara `.github/workflows/prod.yml`, que publica a imagem e
> reaplica a stack com o arquivo guardado no servidor. Atualizar esse arquivo e as
> variáveis do executor antes do envio; o [`README.md`](README.md), na seção da
> API V2, mostra como gerá-lo.

## Pré-requisitos

- [ ] `S3_ACCESS_KEY`, `S3_SECRET_KEY` e `FLOWER_BASIC_AUTH` (`usuario:senha`) exportadas no shell que
  executa `docker stack deploy`: o arquivo de stack não contém credenciais, e a implantação é
  recusada quando uma delas falta
- [ ] Todos os 12 arquivos `.json` de SAs no diretório `.service-accounts/` de cada instância
- [ ] Arquivos das contas legíveis pelo usuário 10001, com o qual os contêineres rodam. Conferir em cada nó,
  antes do envio; o comando lista os que ele não consegue ler e deve terminar sem saída:

  ```bash
  docker run --rm --user 10001 --entrypoint sh -v /glusterfs/aplications/secrets/gee-sa-pool:/contas:ro \
    lapig/tiles:prod_latest -c 'for f in /contas /contas/*.json; do test -r "$f" || echo "$f"; done'
  ```

  Para corrigir sem abrir os arquivos aos demais usuários: `setfacl -R -m u:10001:rX <pasta>` ou, sem suporte a
  ACL no volume, `chgrp -R 10001 <pasta> && chmod -R g+rX <pasta>`
- [ ] Redis/Valkey acessível (já existe — usado para coordenação do pool)
- [ ] MongoDB com `vis_params` populado (já existe)
- [ ] MongoDB na versão 4.4 ou mais recente, exigida pelo `pymongo` instalado. Conferir com
  `db.version()` no `mongosh`; em versão anterior, os serviços não se conectam ao banco
- [ ] Pasta das evidências do Brazil Data Cube legível pelo usuário 10001: repetir a conferência das contas em
  `/glusterfs/aplications/services/tiles/bdc-evidence`

## Passo a passo

### 1. Atualizar código

```bash
git pull origin main
```

### 2. Rebuild da imagem Docker

```bash
docker build --no-cache -t lapig/app_tile:prod_latest -f docker/prod/Dockerfile .
```

### 3. Atualizar volume de SAs no compose de cada instância

Em cada `docker-compose.yml` de produção, alterar:

```yaml
# ANTES
volumes:
  - './.service-accounts/gee.json:/app/.service-accounts/gee.json'

# DEPOIS
volumes:
  - './.service-accounts:/app/.service-accounts:ro'
```

### 4. Copiar SAs para todas as instâncias

Garantir que cada host que roda uma instância do tile server tenha o diretório
`.service-accounts/` com todos os 12 arquivos JSON.

### 5. Deploy (rolling restart)

```bash
docker compose pull
docker compose up -d --force-recreate
```

### 6. Validação pós-deploy

As rotas `/admin/gee` exigem uma conta `super-admin` do serviço. Para a senha não
aparecer na linha de comando, guardar `user = "usuario:senha"` em um arquivo com
permissão 600 (`~/.tiles-admin`, nos exemplos) e informá-lo com `-K`.

```bash
# Health check
curl http://localhost:8083/health/light

# Verificar pool de SAs
curl -K ~/.tiles-admin http://localhost:8083/admin/gee/pool | python3 -m json.tool

# Verificar distribuição de workers
curl -K ~/.tiles-admin http://localhost:8083/admin/gee/workers | python3 -m json.tool

# Verificar que todas as SAs têm workers atribuídos
# e nenhuma está em cooldown
```

### 7. Monitoramento contínuo

Acompanhar nos primeiros minutos:

```bash
# Verificar se há erros 429 no pool
watch -n 10 'curl -s -K ~/.tiles-admin http://localhost:8083/admin/gee/pool | python3 -c "
import json,sys
d=json.load(sys.stdin)
a=d[\"accounts\"]
t429=sum(v[\"errors_429\"] for v in a.values())
cd=sum(1 for v in a.values() if v[\"in_cooldown\"])
w=sum(v[\"active_workers\"] for v in a.values())
print(f\"SAs={len(a)} workers={w} 429={t429} cooldown={cd}\")
"'
```

## O que mudou (resumo técnico)

| Componente | Antes | Depois |
|------------|-------|--------|
| GEE init | 1 SA global no lifespan | 1 SA por worker via `post_fork` |
| Gunicorn | `--preload` (SA compartilhada) | `--config gunicorn_conf.py` (SA por worker) |
| Erros 429 | Retry cego com backoff | Rotação automática de SA + backoff |
| Coordenação | Nenhuma | Redis sorted set entre todas as instâncias |
| `getInfo()` | Síncrono, bloqueante | REST API async via `ee_compute.py` |
| Monitoramento | Nenhum | `/admin/gee/pool` e `/admin/gee/workers` |
| Hot-reload SAs | Restart necessário | `POST /admin/gee/reload` |

## Rollback

Se houver problema, reverter para o comportamento anterior:

1. No `settings.toml`, definir `SKIP_GEE_INIT=true`
2. Ou reverter o commit e rebuild a imagem

O pool é retrocompatível — se o Redis não estiver acessível, o worker tenta
inicializar com a primeira SA disponível no diretório.

## Usuário dos contêineres

A imagem roda com o usuário 10001, sem privilégios de administrador. O código é somente leitura; o serviço grava em
`/app/cache`, `/app/data`, `/logs/tiles` e `/tmp`. Uma pasta do servidor montada em um desses caminhos precisa pertencer
ao 10001. Sem permissão em `/logs/tiles`, o serviço continua no ar e registra só na saída padrão.

Se um serviço não subir por permissão, `user: "0"` em `x-common-config`, no arquivo da stack, devolve o
comportamento anterior até a correção da pasta.

## Atualização das bibliotecas

`requirements.in` declara as dependências diretas; `requirements.txt` e `docker/v2/constraints.txt` são gerados a partir
dele e de `requirements-v2.txt`. O primeiro comando está no próprio `requirements.in`; o segundo:

```bash
uv pip compile requirements-v2.txt -c requirements.txt -o docker/v2/constraints.txt \
  --python-version 3.12 --no-annotate --no-header --upgrade
```

As falhas de segurança publicadas aparecem com `uvx pip-audit -r requirements.txt --no-deps --disable-pip`.
