#!/usr/bin/env bash
set -euo pipefail
umask 022

source "$(dirname "${BASH_SOURCE[0]}")/common.sh"
export UV_PYTHON_INSTALL_DIR=$ROOT/python

usage() {
  cat <<'EOF'
Использование: deploy.sh [параметры] <SHA vibe-studio>

Собирает указанную версию и перезапускает factory-api, если служба включена.
Для возврата указать прежний SHA из /opt/vibe/deploys.log. Запускать от
пользователя deploy.

Параметры:
  --migrate <URL>        применить миграции реестра ролью postgres.
                         URL указывать без пароля: его запросит psql
  --migrations-applied   миграции уже применены или при возврате не нужны
  --force                не проверять незавершённую работу фабрики
  -h, --help             показать эту справку
EOF
}

fetch() {
  local repo=$1 sha=$2
  [[ $sha =~ ^[0-9a-f]{40}$ ]] || fail "нужен полный SHA commit: $sha"
  [[ -z $(git -C "$repo" status --porcelain --untracked-files=no) ]] || fail "в $repo есть локальные изменения"
  git -C "$repo" cat-file -e "$sha^{commit}" 2>/dev/null || git -C "$repo" fetch --quiet origin
  git -C "$repo" cat-file -e "$sha^{commit}" || fail "в $repo нет commit $sha"
}

check_http() {
  local name=$1 url=$2 expected=$3 code=
  for _ in {1..30}; do
    code=$(curl -s -o /dev/null -m 5 -w '%{http_code}' -H "Host: $domain" "$url") || true
    [[ $code != "$expected" ]] || return 0
    sleep 1
  done
  fail "$name: ожидался ответ $expected, получен $code. Журнал: journalctl -u $name"
}

build() {
  log "Зависимости Python"
  uv sync --directory "$STUDIO/apps/factory/api" --python 3.12 --managed-python --locked --no-dev

  log "Панель"
  (cd "$STUDIO/apps/factory/web" && npm ci && npm run build)

  log "Образы"
  docker build -t vibe-factory-sandbox:p4 "$STUDIO/apps/factory/docker/sandbox"
  docker build -t factory-python-sandbox:p5 "$STUDIO/apps/factory/docker/sandbox-python"
  docker image inspect postgres:17-alpine >/dev/null 2>&1 || docker pull postgres:17-alpine
}

migrate() {
  log "Миграции"
  psql "$migrate_url" -X -v ON_ERROR_STOP=1 --single-transaction \
    -c 'SET ROLE registry_owner' -f "$STUDIO/access/migrations/migrate.sql"
}

install_files() {
  log "Служба и Caddy"
  sudo install -m 0644 "$SERVER/systemd/factory-api.service" /etc/systemd/system/
  sudo install -D -m 0644 "$SERVER/systemd/caddy-vibe.conf" /etc/systemd/system/caddy.service.d/vibe.conf
  sudo systemctl daemon-reload
  VIBE_DOMAIN=$domain caddy validate --config "$SERVER/Caddyfile" --adapter caddyfile
  if ! cmp -s "$SERVER/Caddyfile" /etc/caddy/Caddyfile; then
    sudo install -m 0644 "$SERVER/Caddyfile" /etc/caddy/Caddyfile
    sudo systemctl try-restart caddy
  fi
}

stopped() {
  printf '\nОбновление не завершено, служба factory-api может быть остановлена.\nВозврат: %s --migrations-applied --force %s\n' \
    "$script" "$old_studio" >&2
}

main() {
  local applied='' force='' restart='' changed args=()
  migrate_url=''
  while [[ $# -gt 0 ]]; do
    case $1 in
      --migrate) migrate_url=${2:?не указан URL}; shift 2 ;;
      --migrations-applied) applied=1; shift ;;
      --force) force=1; shift ;;
      -h | --help) usage; return 0 ;;
      -*) fail "неизвестный параметр $1" ;;
      *) args+=("$1"); shift ;;
    esac
  done
  [[ ${#args[@]} -eq 1 ]] || { usage >&2; return 1; }
  studio_sha=${args[0]}
  script=$(realpath "$0")

  log "Проверки"
  [[ $(id -un) == deploy ]] || fail "скрипт запускается от пользователя deploy"
  docker info >/dev/null 2>&1 || fail "у пользователя deploy нет доступа к Docker"
  [[ ! $migrate_url =~ ://[^/@]*:[^/@]*@ ]] || fail "уберите пароль из URL, его запросит psql"
  domain=$(sudo sed -n 's/^VIBE_DOMAIN=//p' /etc/vibe/caddy.env)
  [[ -n $domain ]] || fail "в /etc/vibe/caddy.env не задана переменная VIBE_DOMAIN"
  [[ $(sudo stat -c '%U:%G %a' /etc/vibe/factory.env) == 'root:root 600' ]] \
    || fail "для /etc/vibe/factory.env нужны владелец root:root и права 0600"
  fetch "$STUDIO" "$studio_sha"
  old_studio=$(git -C "$STUDIO" rev-parse HEAD)
  changed=$(git -C "$STUDIO" diff --name-only "$old_studio" "$studio_sha" -- access/migrations)
  if [[ -z $migrate_url && -z $applied ]]; then
    [[ -e $LOG ]] || fail "при первой установке укажите --migrate или --migrations-applied"
    [[ -z $changed ]] || fail "миграции отличаются, укажите --migrate или --migrations-applied:"$'\n'"$changed"
  fi
  [[ -n $force ]] || check_idle
  ! enabled factory-api || restart=1

  trap stopped EXIT
  if [[ -n $restart ]]; then
    log "Остановка factory-api"
    sudo systemctl stop factory-api
  fi
  git -C "$STUDIO" checkout --quiet --detach "$studio_sha"
  build
  [[ -z $migrate_url ]] || migrate
  install_files

  if [[ -n $restart ]]; then
    log "Запуск factory-api"
    sudo systemctl start factory-api
    sleep 5
    systemctl is-active --quiet factory-api || fail "служба factory-api не работает. Журнал: journalctl -u factory-api"
    check_http factory-api http://127.0.0.1:8001/api/health 200
  fi
  trap - EXIT

  printf '%s studio=%s sandbox=%s python-sandbox=%s\n' \
    "$(date -u +%FT%TZ)" "$studio_sha" \
    "$(docker image inspect -f '{{.Id}}' vibe-factory-sandbox:p4)" \
    "$(docker image inspect -f '{{.Id}}' factory-python-sandbox:p5)" | tee -a "$LOG"
  log "Готово"
}

main "$@"
exit
