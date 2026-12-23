#!/usr/bin/env bash
set -euo pipefail
umask 077

source "$(dirname "${BASH_SOURCE[0]}")/common.sh"
FACTORY_DATA=/var/lib/vibe/factory
QA_DATA=/var/lib/vibe/qa
REPOS=/var/lib/vibe/repos
DEST=/var/backups/vibe

SQLITE_COPY='
import shutil, sqlite3, sys, tempfile
with tempfile.TemporaryDirectory() as folder:
    source = sqlite3.connect(f"file:{sys.argv[1]}?mode=rw", uri=True)
    target = sqlite3.connect(folder + "/copy")
    source.backup(target)
    target.execute("PRAGMA journal_mode = DELETE")
    if target.execute("SELECT 1 FROM sqlite_master WHERE name = ?", ("sessions",)).fetchone():
        target.execute("DELETE FROM sessions")
        target.commit()
        target.execute("VACUUM")
    target.close()
    with open(folder + "/copy", "rb") as file:
        shutil.copyfileobj(file, sys.stdout.buffer)
'

SECRET_VALUES='
import glob, re, sys
values = set()
for path in glob.glob("/etc/vibe/*.env"):
    for line in open(path, encoding="utf-8"):
        name, _, value = line.strip().partition("=")
        value = value.strip("\"" + chr(39))
        if name.startswith("#"):
            continue
        if name.endswith(("_KEY", "_TOKEN", "_SECRET", "_PASSWORD")):
            values.add(value)
        password = re.search(r"://[^/@:]*:([^/@]+)@", value)
        if password:
            values.add(password[1])
for path in glob.glob("/etc/vibe/*.pem"):
    values.update(line for line in open(path, encoding="utf-8").read().splitlines()[1:-1])
values = [value for value in values if len(value) >= 16]
if not values:
    sys.exit("в /etc/vibe не найдены значения секретов")
print(*values, sep="\n")
'

usage() {
  cat <<'EOF'
Использование: backup.sh [параметры]

Копирует пять схем PostgreSQL, данные фабрики и доказательства QA Studio в один
архив. На время копирования останавливает factory-api и qa-runner, затем
запускает их снова. Запускать от пользователя deploy.

Окружение:
  BACKUP_DATABASE_URL   подключение ролью postgres, без пароля
  PGPASSWORD            пароль роли. Если не задан, скрипт запросит его

Параметры:
  --dest <каталог>   каталог архива, по умолчанию /var/backups/vibe
  --force            не проверять активные задачи и запуски
  -h, --help         показать эту справку
EOF
}

finish() {
  local code=$?
  if [[ ${#stopped[@]} -gt 0 ]]; then
    sudo systemctl start "${stopped[@]}" \
      || { printf 'Ошибка: службы не запущены: %s\n' "${stopped[*]}" >&2; code=1; }
  fi
  rm -rf "$stage" "$archive.partial"
  exit "$code"
}

copy_tree() {
  local user=$1 source=$2 target=$3 name pattern names=() excludes=()
  shift 3
  mkdir -p "$target"
  for name in "$@"; do
    ! sudo test -d "$source/$name" || names+=("$name")
  done
  [[ ${#names[@]} -gt 0 ]] || return 0
  for pattern in "${SECRET_FILES[@]}"; do
    excludes+=("--exclude=$pattern")
  done
  sudo -u "$user" tar -C "$source" "${excludes[@]}" -cf - "${names[@]}" | tar -C "$target" --no-same-owner -xf -
}

copy_postgres() {
  local schema args=()
  for schema in "${SCHEMAS[@]}"; do
    args+=("--schema=$schema")
  done
  export DUMP_ARGS="${args[*]}" DUMP_FILE=$stage/postgres.dump
  {
    printf '%s\n' \
      'BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;' \
      'SET LOCAL row_security = off;' \
      '\o /dev/null' \
      'SELECT pg_export_snapshot() AS snapshot \gset' \
      '\setenv DUMP_SNAPSHOT :snapshot' \
      '\! pg_dump "$BACKUP_DATABASE_URL" --format=custom --compress=0 --snapshot="$DUMP_SNAPSHOT" $DUMP_ARGS --exclude-table-data="*.sessions" --file="$DUMP_FILE" || rm -f "$DUMP_FILE"' \
      "\\o $stage/postgres.counts" \
      "$COUNTS_SQL" \
      "\\o $stage/environments.txt" \
      'SELECT DISTINCT ON (environment) environment, commit_sha FROM environments.versions ORDER BY environment, version_no DESC;' \
      'COMMIT;'
  } | psql "$BACKUP_DATABASE_URL" -X -q -At -F $'\t' -v ON_ERROR_STOP=1
  [[ -s $DUMP_FILE ]] || fail "pg_dump завершился ошибкой"
}

versions() {
  local value tests repo image
  printf 'copied_at\t%s\n' "$(date -u +%FT%TZ)"
  value=$(git -C "$STUDIO" rev-parse HEAD)
  tests=$(git -C "$TESTS" rev-parse HEAD)
  printf '%s\t%s\n' vibe-studio "$value" vibe-chat-e2e "$tests"
  for repo in vibe-chat-app vibe-chat-e2e; do
    value=$(sudo -u qa-planner git -C "$REPOS/$repo" rev-parse origin/main)
    printf 'origin/main %s\t%s\n' "$repo" "$value"
  done
  sed 's/^/chat /' "$stage/environments.txt"
  for image in vibe-factory-sandbox:p4 factory-python-sandbox:p5 postgres:17-alpine "vibe-chat-e2e:$tests"; do
    value=$(docker image inspect -f '{{.Id}}' "$image")
    printf 'image %s\t%s\n' "$image" "$value"
  done
}

main() {
  local force='' unit code found secrets
  while [[ $# -gt 0 ]]; do
    case $1 in
      --dest) DEST=${2:?не указан каталог}; shift 2 ;;
      --force) force=1; shift ;;
      -h | --help) usage; return 0 ;;
      *) fail "неизвестный параметр $1" ;;
    esac
  done

  log "Проверки"
  [[ $(id -un) == deploy ]] || fail "скрипт запускается от пользователя deploy"
  [[ -n ${BACKUP_DATABASE_URL:-} ]] || fail "не задана переменная BACKUP_DATABASE_URL"
  [[ $BACKUP_DATABASE_URL =~ ^postgres(ql)?:// ]] || fail "BACKUP_DATABASE_URL должна начинаться с postgresql://"
  [[ ! $BACKUP_DATABASE_URL =~ ://[^/@]*:[^/@]*@ && $BACKUP_DATABASE_URL != *password=* ]] \
    || fail "уберите пароль из BACKUP_DATABASE_URL и передайте его в PGPASSWORD"
  if [[ -z ${PGPASSWORD:-} ]]; then
    read -rsp 'Пароль роли базы: ' PGPASSWORD
    printf '\n'
  fi
  export BACKUP_DATABASE_URL PGPASSWORD
  [[ -d $DEST ]] || sudo install -d -o deploy -g deploy -m 0700 "$DEST"
  [[ $(stat -c '%U %a' "$DEST") == 'deploy 700' ]] || fail "для $DEST нужны владелец deploy и права 0700"
  psql "$BACKUP_DATABASE_URL" -X -q -At -c 'SELECT 1' >/dev/null || fail "нет подключения к базе"
  [[ -n $force ]] || check_idle

  stage=$(mktemp -d "$DEST/.stage-XXXXXX")
  archive=$DEST/vibe-$(date -u +%Y%m%dT%H%M%SZ).tar.gz
  stopped=()
  trap finish EXIT
  for unit in factory-api qa-runner; do
    ! systemctl is-active --quiet "$unit" || stopped+=("$unit")
  done
  if [[ ${#stopped[@]} -gt 0 ]]; then
    log "Остановка служб: ${stopped[*]}"
    sudo systemctl stop "${stopped[@]}"
  fi

  log "Данные фабрики"
  local databases=("$FACTORY_DATABASE" "${FACTORY_DATABASE%.sqlite}.checkpoints.sqlite")
  copy_tree factory "$FACTORY_DATA" "$stage/factory" artifacts workspace
  for unit in "${databases[@]}"; do
    sudo -u factory python3 -I -c "$SQLITE_COPY" "$unit" >"$stage/factory/${unit##*/}"
  done
  sudo -u factory python3 -I -c "$SQLITE_COUNTS" "${databases[@]}" >"$stage/sqlite.counts"

  log "Доказательства QA Studio"
  copy_tree qa-runner "$QA_DATA" "$stage/qa" attempts researches

  log "PostgreSQL"
  copy_postgres

  log "Версии"
  versions >"$stage/versions.txt"
  rm "$stage/environments.txt"
  cp "$LOG" "$stage/deploys.log"

  if [[ ${#stopped[@]} -gt 0 ]]; then
    log "Запуск служб: ${stopped[*]}"
    sudo systemctl start "${stopped[@]}"
    stopped=()
  fi

  log "Поиск секретов"
  found=$(secret_files "$stage")
  [[ -z $found ]] || fail "в копии есть запрещённые файлы:"$'\n'"${found//$stage\//}"
  secrets=$(sudo python3 -I -c "$SECRET_VALUES") || fail "не удалось прочитать секреты для проверки"
  code=0
  found=$(grep -rlaF -f <(printf '%s\n' "$secrets") "$stage") || code=$?
  [[ $code -eq 1 ]] || fail "в копии найдены значения секретов или поиск не выполнен:"$'\n'"${found//$stage\//}"

  log "Архив"
  manifest "$stage" >"$stage/SHA256SUMS"
  tar -C "$stage" -czf "$archive.partial" .
  mv "$archive.partial" "$archive"
  (cd "$DEST" && sha256sum "${archive##*/}" >"${archive##*/}.sha256")
  du -h "$archive"
  cat "$archive.sha256"
}

main "$@"
exit
