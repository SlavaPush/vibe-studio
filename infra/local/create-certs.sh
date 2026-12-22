#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"
root_ca="$(mkcert -CAROOT)/rootCA.pem"

if [[ ! -f $root_ca ]]; then
  echo "Нет корневого сертификата $root_ca, его создаёт команда mkcert -install" >&2
  exit 1
fi

mkdir -p certs/caddy
for name in stage.test demo-a.test vibe.test; do
  mkcert -cert-file "certs/caddy/$name.pem" -key-file "certs/caddy/$name-key.pem" "$name"
done
cp "$root_ca" certs/rootCA.pem
