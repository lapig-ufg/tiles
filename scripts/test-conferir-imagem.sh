#!/usr/bin/env bash
# Prova que conferir-imagem.sh recusa credenciais plantadas. Os valores são sorteados a cada execução.
set -euo pipefail

raiz=$(cd "$(dirname "$0")" && pwd)
pasta=$(mktemp -d)
imagem="conferir-imagem-teste:$$"
trap 'docker image rm -f "$imagem" >/dev/null 2>&1 || true; rm -rf "${pasta:?}"' EXIT
cd "$pasta"
falhas=0

sortear() { python3 -c 'import secrets, string, sys
print("".join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(int(sys.argv[1]))), end="")' "$1"; }

caso() {
    local nome=$1 esperado=$2 obtido=0
    { echo 'FROM scratch'; cat; } > Dockerfile
    docker build -q -t "$imagem" . >/dev/null
    "$raiz/conferir-imagem.sh" "$imagem" >saida.log 2>&1 || obtido=$?
    if [ "$obtido" = "$esperado" ]; then
        echo "ok     $nome"
    else
        echo "FALHOU $nome (esperado $esperado, obtido $obtido)"
        falhas=$((falhas + 1))
    fi
}

echo 'const url = "postgres://localhost:5432/tvi";' > limpo.js
printf '%s\n%s\n' '-----BEGIN PRIVATE KEY-----' "$(sortear 64)" > chave.txt
printf '{"private_key": "-----BEGIN PRIVATE KEY-----\\n%s"}' "$(sortear 64)" > conta.txt
echo "postgresql://tvi:$(sortear 12)@banco:5432/tvi" > banco.js
echo "ghp_$(sortear 36)" > github.js
echo "dckr_pat_$(sortear 27)" > docker.js
echo "AKIA$(sortear 16)" > aws.js
echo 'http://10.20.30.40:5432' > rede.js
echo 'host=mongoprod' > maquina.js
echo "['10.0.0.0', 8], ['172.16.0.0', 12], ['192.168.0.0', 16]" > faixas.js

caso 'conteúdo limpo' 0 <<<'COPY limpo.js /app/dist/limpo.js'
for arquivo in chave.txt conta.txt banco.js github.js docker.js aws.js rede.js maquina.js; do
    caso "conteúdo de $arquivo" 1 <<<"COPY $arquivo /app/dist/$arquivo"
done
caso 'faixas de rede privada' 0 <<<'COPY faixas.js /app/dist/faixas.js'
caso 'credencial em pasta lib do sistema' 1 <<<'COPY github.js /app/dist/lib/github.js'
caso 'credencial em lib da página' 1 <<<'COPY github.js /usr/share/nginx/html/lib/github.js'
caso 'exemplo de biblioteca pública' 0 <<<'COPY banco.js /app/node_modules/pg/README.md'
caso 'exemplo de biblioteca do Python' 0 <<<'COPY banco.js /opt/venv/lib/python3.12/site-packages/pymongo/uri.py'
caso 'arquivo .env' 1 <<<'COPY limpo.js /app/.env'
caso 'arquivo .env em biblioteca' 1 <<<'COPY limpo.js /app/node_modules/x/.env'
caso 'arquivo da pilha' 1 <<<'COPY limpo.js /app/prod.compose.yml'
caso 'credencial encoberta por outra camada' 1 <<<$'COPY github.js /app/a.js\nCOPY limpo.js /app/a.js'
caso 'variável com segredo' 1 <<<$'COPY limpo.js /a.js\nENV KEYCLOAK_CLIENT_SECRET=abc'
caso 'variável sem valor' 0 <<<$'COPY limpo.js /a.js\nENV KEYCLOAK_CLIENT_SECRET='
caso 'endereço interno no histórico' 1 <<<$'COPY limpo.js /a.js\nLABEL origem=172.20.30.40'

[ "$falhas" -eq 0 ] || { echo "$falhas caso(s) com falha." >&2; exit 1; }
