#!/usr/bin/env bash
# Recusa a imagem que leve credencial, arquivo de configuração local ou endereço interno do servidor.
#   conferir-imagem.sh <imagem>
# O repositório de imagens é público. Todas as camadas são lidas, e não só o resultado: um arquivo
# apagado em uma camada continua disponível na anterior. O conteúdo encontrado nunca é exibido.
set -euo pipefail

imagem=${1:?Uso: $0 <imagem>}
pasta=$(mktemp -d)
trap 'chmod -R u+rwX "${pasta:?}" 2>/dev/null; rm -rf "${pasta:?}"' EXIT
achados=0

acusar() {
    echo "RECUSADA: $1: $2" >&2
    achados=$((achados + 1))
}

docker save "$imagem" -o "$pasta/imagem.tar"
mkdir "$pasta/pacote" "$pasta/camadas"
tar xf "$pasta/imagem.tar" -C "$pasta/pacote"
rm "$pasta/imagem.tar"

configuracao=$(docker image inspect "$imagem" --format '{{json .Config}}')
historico=$(docker history --no-trunc --format '{{.CreatedBy}}' "$imagem")

mapfile -t camadas < <(python3 -c 'import json, sys
print(*json.load(open(sys.argv[1]))[0]["Layers"], sep="\n")' "$pasta/pacote/manifest.json")
[ "${#camadas[@]}" -gt 0 ] || { echo "Nenhuma camada encontrada em $imagem." >&2; exit 2; }

numero=0
for camada in "${camadas[@]}"; do
    numero=$((numero + 1))
    destino=$pasta/camadas/$numero
    mkdir "$destino"
    tar xf "$pasta/pacote/$camada" -C "$destino" --no-same-owner --no-same-permissions --exclude='dev/*'
    chmod -R u+rwX "$destino"
done
cd "$pasta/camadas"

# As bibliotecas públicas e a configuração padrão do sistema trazem chaves e endereços de exemplo.
proprios() {
    find . -regextype posix-extended -type f \
        -not -path '*/node_modules/*' -not -path '*/site-packages/*' \
        -not -regex '\./[0-9]+/((usr/)?(local/)?lib(32|64|x32)?/.*|usr/local/bin/node|etc/ssl/openssl\.cnf(\.dist)?|etc/security/access\.conf)' -print0
}
procurar() { proprios | LC_ALL=C xargs -0 -r grep -laP "$@" 2>>"$pasta/erros" || true; }

credenciais='-----BEGIN ([A-Z]+ )*PRIVATE KEY-----[[:space:]\\nr]*[A-Za-z0-9+/=]{40}'
credenciais+='|"private_key"[[:space:]]*:[[:space:]]*"-----BEGIN'
credenciais+='|(AKIA|ASIA)[0-9A-Z]{16}'
credenciais+='|AIza[0-9A-Za-z_-]{35}|GOCSPX-[0-9A-Za-z_-]{20,}|ya29\.[0-9A-Za-z_-]{30,}'
credenciais+='|gh[pousr]_[0-9A-Za-z]{36}|github_pat_[0-9A-Za-z_]{50,}'
credenciais+='|dckr_(pat|oat)_[0-9A-Za-z_-]{20,}|xox[abprs]-[0-9A-Za-z-]{20,}'
credenciais+='|discord(app)?\.com/api/webhooks/[0-9]+/[0-9A-Za-z_-]{20,}|[0-9]{8,10}:AA[0-9A-Za-z_-]{33}'
credenciais+='|eyJ[0-9A-Za-z_-]{15,}\.eyJ[0-9A-Za-z_-]{15,}\.[0-9A-Za-z_-]{20,}'
credenciais+='|(postgres(ql)?|rediss?|mongodb(\+srv)?|amqps?)://[^][:/@ "'\''`$<>{}]+:[^][/@ "'\''`$<>{}]{3,}@[^][/ "'\''`$<>{}]+'

while IFS= read -r arquivo; do
    acusar "credencial no conteúdo" "camada ${arquivo#./}"
done < <(procurar -z -- "$credenciais")

while IFS= read -r arquivo; do
    acusar "arquivo que não deve ser publicado" "camada ${arquivo#./}"
done < <(find . -type f \( \
    -name '.env' -o -name '.env.*' -o -name '.netrc' -o -name '.pgpass' -o -name '.git-credentials' \
    -o -path '*/.git/*' -o -path '*/.ssh/*' -o -path '*/.aws/*' -o -path '*/.docker/*' -o -path '*/.kube/*' \
    -o -path '*/.service-accounts/*' -o -name 'id_rsa' -o -name 'id_ed25519' -o -name 'gee*.json' \
    -o -name '*service-account*.json' -o -name '*.p12' -o -name '*.pfx' -o -name '*.jks' -o -name '*.kdbx' \
    -o -name '*.dump' -o -name '*.compose.yml' -o -name 'docker-compose*' \) )

# Endereço terminado em zero é faixa de rede, e não máquina.
internos='(?<![0-9.])(10\.[0-9]{1,3}|192\.168|172\.(1[6-9]|2[0-9]|3[01]))\.[0-9]{1,3}\.[1-9][0-9]{0,2}(?![0-9.])'
internos+='|\b(pg|mongo|redis|mysql|postgres)prod\b|\b(prod|homol|dev|db|sci)-lapig\b|/glusterfs/|/home/suporte'
while IFS= read -r arquivo; do
    acusar "endereço interno do servidor" "camada ${arquivo#./}"
done < <(procurar -- "$internos")

for regra in "$credenciais" "$internos"; do
    if printf '%s\n%s' "$configuracao" "$historico" | LC_ALL=C grep -qaP -- "$regra"; then
        acusar "configuração ou histórico da imagem" "credencial ou endereço interno"
    fi
done
while IFS= read -r nome; do
    acusar "variável com valor na imagem" "$nome"
done < <(docker image inspect "$imagem" --format '{{range .Config.Env}}{{println .}}{{end}}' \
    | sed -nE 's/^([A-Z0-9_]*(SECRET|PASSWORD|PASSWD|TOKEN|PRIVATE|API_KEY|ACCESS_KEY|DATABASE_URL)[A-Z0-9_]*)=.+$/\1/p')

if [ -s "$pasta/erros" ]; then
    echo "A busca não leu todos os arquivos. A imagem não pode ser publicada:" >&2
    cat "$pasta/erros" >&2
    exit 2
fi
if [ "$achados" -gt 0 ]; then
    echo "$achados ocorrência(s). A imagem não pode ser publicada." >&2
    exit 1
fi
echo "Imagem conferida: ${#camadas[@]} camadas, sem credenciais nem endereços internos."
