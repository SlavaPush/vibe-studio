#!/usr/bin/env bash
set -euo pipefail
umask 022

ROOT=/opt/vibe
STUDIO=$ROOT/vibe-studio
TESTS=$ROOT/vibe-chat-e2e
SERVER=$STUDIO/infra/server
QA_PYTHON=$STUDIO/apps/qa/api/.venv/bin/python
FACTORY_PYTHON=$STUDIO/apps/factory/api/.venv/bin/python
FACTORY_DATABASE=/var/lib/vibe/factory/factory.sqlite
LOG=$ROOT/deploys.log
MIGRATIONS=(access/migrations apps/qa/api/migrations)
export UV_PYTHON_INSTALL_DIR=$ROOT/python

usage() {
  cat <<'EOF'
Использование: deploy.sh [параметры] <SHA vibe-studio> <SHA vibe-chat-e2e>

Собирает указанные версии и перезапускает включённые службы. Для возврата
указать прежние SHA из /opt/vibe/deploys.log. Запускать от пользователя deploy.

Параметры:
  --migrate <URL>        применить миграции реестра и QA Studio ролью postgres.
                         URL указывать без пароля: его запросит psql
  --migrations-applied   миграции уже применены или при возврате не нужны
  --force                не проверять активные задачи и запуски
  -h, --help             показать эту справку
EOF
}

log() {
  printf '\n==> %s\n' "$*"
}

fail() {
  printf 'Ошибка: %s\n' "$*" >&2
  exit 1
}

run_as() {
  local name=$1
  shift
  sudo systemd-run --quiet --pipe --wait --collect --uid="$name" \
    -p "EnvironmentFile=/etc/vibe/$name.env" -p "WorkingDirectory=$STUDIO" \
    -E PYTHONDONTWRITEBYTECODE=1 -- "${@}"
}

fetch() {
  local repo=$1 sha=$2
  [[ $sha =~ ^[0-9a-f]{40}$ ]] || fail "нужен полный SHA commit: $sha"
  [[ -z $(git -C "$repo" status --porcelain --untracked-files=no) ]] || fail "в $repo есть локальные изменения"
  git -C "$repo" cat-file -e "$sha^{commit}" 2>/dev/null || git -C "$repo" fetch --quiet origin
  git -C "$repo" cat-file -e "$sha^{commit}" || fail "в $repo нет commit $sha"
}

enabled() {
  systemctl is-enabled --quiet "$1" 2>/dev/null
}

check_idle() {
  local code=0
  if enabled factory-api; then
    sudo -u factory "$FACTORY_PYTHON" "$SERVER/active.py" "$FACTORY_DATABASE" || code=$?
    [[ $code -eq 0 ]] || fail "в фабрике есть незавершённая работа или проверка не выполнена (код $code)"
  fi
  if enabled qa-planner; then
    run_as qa-planner "$QA_PYTHON" "$SERVER/active.py" || code=$?
    [[ $code -eq 0 ]] || fail "в QA Studio есть незавершённая работа или проверка не выполнена (код $code)"
  fi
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
  uv sync --directory "$STUDIO/apps/qa/api" --python 3.12 --managed-python --locked --no-dev

  log "Панели"
  (cd "$STUDIO/apps/factory/web" && npm ci && npm run build)
  (cd "$STUDIO/apps/qa/web" && npm ci && npm run build)

  log "Образы"
  docker build -t vibe-factory-sandbox:p4 "$STUDIO/apps/factory/docker/sandbox"
  docker build -t factory-python-sandbox:p5 "$STUDIO/apps/factory/docker/sandbox-python"
  docker image inspect postgres:17-alpine >/dev/null 2>&1 || docker pull postgres:17-alpine
  local manifest=$STUDIO/infra/local/images/$tests_sha
  if [[ ! -e $manifest ]] || ! docker image inspect "vibe-chat-e2e:$tests_sha" >/dev/null 2>&1; then
    rm -f "$manifest"
    "$STUDIO/infra/local/build-tests.sh" "$tests_sha"
  fi
}

migrate() {
  log "Миграции"
  psql "$migrate_url" -X -v ON_ERROR_STOP=1 --single-transaction \
    -c 'SET ROLE registry_owner' -f "$STUDIO/access/migrations/migrate.sql" \
    -c 'SET ROLE qa_owner' -f "$STUDIO/apps/qa/api/migrations/migrate.sql"
}

install_files() {
  log "Службы и Caddy"
  sudo install -m 0644 "$SERVER"/systemd/*.service "$SERVER"/systemd/*.timer /etc/systemd/system/
  sudo install -D -m 0644 "$SERVER/systemd/caddy-vibe.conf" /etc/systemd/system/caddy.service.d/vibe.conf
  sudo systemctl daemon-reload
  VIBE_DOMAIN=$domain caddy validate --config "$SERVER/Caddyfile" --adapter caddyfile
  if ! cmp -s "$SERVER/Caddyfile" /etc/caddy/Caddyfile; then
    sudo install -m 0644 "$SERVER/Caddyfile" /etc/caddy/Caddyfile
    sudo systemctl try-restart caddy
  fi
}

stopped() {
  printf '\nОбновление не завершено, часть служб может быть остановлена.\nВозврат: %s/deploy.sh --migrations-applied --force %s %s\n' \
    "$SERVER" "$old_studio" "$old_tests" >&2
}

main() {
  local applied='' force='' file unit changed services=() args=()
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
  [[ ${#args[@]} -eq 2 ]] || { usage >&2; return 1; }
  studio_sha=${args[0]} tests_sha=${args[1]}

  log "Проверки"
  [[ $(id -un) == deploy ]] || fail "скрипт запускается от пользователя deploy"
  docker info >/dev/null 2>&1 || fail "у пользователя deploy нет доступа к Docker"
  [[ ! $migrate_url =~ ://[^/@]*:[^/@]*@ ]] || fail "уберите пароль из URL, его запросит psql"
  domain=$(sudo sed -n 's/^VIBE_DOMAIN=//p' /etc/vibe/caddy.env)
  [[ -n $domain ]] || fail "в /etc/vibe/caddy.env не задана переменная VIBE_DOMAIN"
  for file in factory qa-api qa-planner qa-runner; do
    [[ $(sudo stat -c '%U:%G %a' "/etc/vibe/$file.env") == 'root:root 600' ]] \
      || fail "для /etc/vibe/$file.env нужны владелец root:root и права 0600"
  done
  fetch "$STUDIO" "$studio_sha"
  fetch "$TESTS" "$tests_sha"
  old_studio=$(git -C "$STUDIO" rev-parse HEAD)
  old_tests=$(git -C "$TESTS" rev-parse HEAD)
  changed=$(git -C "$STUDIO" diff --name-only "$old_studio" "$studio_sha" -- "${MIGRATIONS[@]}")
  if [[ -z $migrate_url && -z $applied ]]; then
    [[ -e $LOG ]] || fail "при первой установке укажите --migrate или --migrations-applied"
    [[ -z $changed ]] || fail "миграции отличаются, укажите --migrate или --migrations-applied:"$'\n'"$changed"
  fi
  [[ -n $force ]] || check_idle
  for unit in qa-api qa-planner qa-runner factory-api; do
    ! enabled "$unit" || services+=("$unit")
  done

  trap stopped EXIT
  if [[ ${#services[@]} -gt 0 ]]; then
    log "Остановка служб: ${services[*]}"
    sudo systemctl stop "${services[@]}"
  fi
  git -C "$STUDIO" checkout --quiet --detach "$studio_sha"
  git -C "$TESTS" checkout --quiet --detach "$tests_sha"
  build
  [[ -z $migrate_url ]] || migrate
  install_files

  log "Каталог тестов"
  run_as qa-runner "$QA_PYTHON" -B "$STUDIO/infra/local/run_attempt.py" catalog --test-sha "$tests_sha"
  if [[ ${#services[@]} -gt 0 ]]; then
    log "Запуск служб: ${services[*]}"
    sudo systemctl start "${services[@]}"
    sleep 5
    for unit in "${services[@]}"; do
      systemctl is-active --quiet "$unit" || fail "служба $unit не работает. Журнал: journalctl -u $unit"
    done
    ! enabled qa-api || check_http qa-api http://127.0.0.1:8003/api/me 401
    ! enabled factory-api || check_http factory-api http://127.0.0.1:8001/api/health 200
  fi
  trap - EXIT

  printf '%s studio=%s tests=%s sandbox=%s python-sandbox=%s tests-image=%s\n' \
    "$(date -u +%FT%TZ)" "$studio_sha" "$tests_sha" \
    "$(docker image inspect -f '{{.Id}}' vibe-factory-sandbox:p4)" \
    "$(docker image inspect -f '{{.Id}}' factory-python-sandbox:p5)" \
    "$(docker image inspect -f '{{.Id}}' "vibe-chat-e2e:$tests_sha")" | tee -a "$LOG"

  log "Готовность QA Studio"
  run_as qa-runner "$QA_PYTHON" -B "$STUDIO/infra/local/run_attempt.py" check \
    || printf 'Внимание: QA Studio не готова к задачам. Действия описаны в %s/README.md, раздел «Проверка»\n' "$SERVER" >&2
  log "Готово"
}

main "$@"
exit
