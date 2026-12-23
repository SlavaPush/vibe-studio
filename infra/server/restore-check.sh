#!/usr/bin/env bash
set -euo pipefail
umask 077

source "$(dirname "${BASH_SOURCE[0]}")/common.sh"
CONTAINER=vibe-restore-check-$$
IMAGE=postgres:17-alpine

ROLES_SQL="
CREATE ROLE registry_owner NOLOGIN;
CREATE ROLE qa_owner NOLOGIN;
CREATE ROLE registry_admin NOLOGIN;
CREATE ROLE factory NOLOGIN;
CREATE ROLE qa_api NOLOGIN;
CREATE ROLE qa_runner NOLOGIN;
CREATE ROLE chat_stage LOGIN PASSWORD :'password';
CREATE ROLE chat_prod LOGIN PASSWORD :'password';
ALTER ROLE chat_stage SET search_path = chat_stage;
ALTER ROLE chat_prod SET search_path = chat_prod;"

EVIDENCE_SQL="
SELECT source_sha256 || '  ./' || attempt_id || '/' || CASE kind
  WHEN 'attempt' THEN 'attempt.json'
  WHEN 'report' THEN 'results/report.json'
  ELSE 'results/artifacts/' || artifact END
FROM qa.evidence WHERE status IN ('pending', 'available') ORDER BY 1;"

CHAT_CHECK='
import asyncio, os, sys
import psycopg
from psycopg import sql
from app.db import apply_schema, open_pool

async def main():
    role = os.environ["CHECK_ROLE"]
    pool = await open_pool(os.environ["CHECK_URL"])
    try:
        await apply_schema(pool)
        async with pool.connection() as conn:
            rows = await (await conn.execute("""
                SELECT n.nspname AS schema, c.relname AS name FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE c.relkind IN (%s, %s) AND n.nspname = ANY(%s) ORDER BY 1, 2
            """, ("r", "p", ["access", "environments", "qa", "chat_stage", "chat_prod"]))).fetchall()
        own = [row["name"] for row in rows if row["schema"] == role]
        foreign = [row for row in rows if row["schema"] != role]
        if not own or {row["schema"] for row in foreign} | {role} != {"access", "environments", "qa", "chat_stage", "chat_prod"}:
            sys.exit("в восстановленной базе нет таблиц одной из схем")
        for name in own:
            async with pool.connection() as conn:
                await conn.execute(sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(name)))
        for row in foreign:
            table = sql.Identifier(row["schema"], row["name"])
            for query in ("SELECT 1 FROM {} LIMIT 1", "DELETE FROM {} WHERE false"):
                try:
                    async with pool.connection() as conn:
                        await conn.execute(sql.SQL(query).format(table))
                except psycopg.errors.InsufficientPrivilege:
                    continue
                sys.exit("роли {} доступна чужая таблица {schema}.{name}".format(role, **row))
        print(f"{role}: apply_schema выполнена, своих таблиц {len(own)}, чужих недоступно {len(foreign)}")
    finally:
        await pool.close()

asyncio.run(main())
'

usage() {
  cat <<'EOF'
Использование: restore-check.sh <архив> <рабочая копия vibe-chat-app>

Восстанавливает копию во временный контейнер PostgreSQL 17 и временный каталог,
сверяет данные и удаляет контейнер и каталог. Приложения не запускает.

Строку подключения скрипт не принимает: он работает только с базой, которую
создал сам. Переменные подключения из окружения он сбрасывает.
Нужны Docker, Git, Python 3 и uv. Запускается на Mac и на сервере.
EOF
}

finish() {
  local code=$?
  docker rm -f -v "$CONTAINER" >/dev/null 2>&1 || true
  rm -rf "$work"
  [[ $code -eq 0 ]] || printf '\nПроверка не пройдена\n' >&2
  exit "$code"
}

query() {
  docker exec -i "$CONTAINER" psql -h 127.0.0.1 -U postgres -d postgres -X -q -At -F $'\t' -v ON_ERROR_STOP=1 "$@"
}

same() {
  diff "$1" "$2" >&2 || fail "$3"
}

start_postgres() {
  local ready=''
  docker run -d --name "$CONTAINER" -p 127.0.0.1::5432 -e POSTGRES_PASSWORD="$password" "$IMAGE" >/dev/null
  for _ in {1..60}; do
    if query -c 'SELECT 1' >/dev/null 2>&1; then
      ready=1
      break
    fi
    sleep 0.5
  done
  [[ -n $ready ]] || fail "временная база не запустилась"
  [[ $(query -c "SELECT current_setting('server_version_num')::integer / 10000") == 17 ]] || fail "нужен PostgreSQL 17"
  [[ $(query -c "SELECT count(*) FROM pg_class WHERE relkind IN ('r', 'p') AND relnamespace::regnamespace::text NOT IN ('pg_catalog', 'information_schema')") == 0 ]] \
    || fail "временная база не пустая"
}

check_chat() {
  local environment=$1 repo=$2 sha port folder=$work/chat-$1
  sha=$(query -c "SELECT commit_sha FROM environments.versions WHERE environment = '$environment' ORDER BY version_no DESC LIMIT 1")
  [[ -n $sha ]] || fail "в копии нет версии среды $environment"
  git -C "$repo" cat-file -e "$sha^{commit}" 2>/dev/null || fail "в $repo нет commit $sha, выполните git fetch"
  mkdir "$folder"
  git -C "$repo" archive "$sha" apps/chat/api | tar -C "$folder" -xf -
  port=$(docker port "$CONTAINER" 5432/tcp | head -n 1)
  CHECK_ROLE=chat_$environment CHECK_URL="postgresql://chat_$environment:$password@127.0.0.1:${port##*:}/postgres" \
    uv run --quiet --directory "$folder/apps/chat/api" --locked --no-dev python -c "$CHAT_CHECK"
}

main() {
  case ${1:-} in
    -h | --help) usage; return 0 ;;
  esac
  [[ $# -eq 2 ]] || { usage >&2; return 1; }
  local archive=$1 repo=$2 found data environment
  [[ $archive != *://* && -f $archive ]] || fail "нужен файл архива"
  git -C "$repo" rev-parse --git-dir >/dev/null || fail "нужна рабочая копия vibe-chat-app"
  unset BACKUP_DATABASE_URL DATABASE_URL "${!PG@}"

  work=$(mktemp -d "${TMPDIR:-/tmp}/vibe-restore-XXXXXX")
  password=$(od -An -N24 -tx1 /dev/urandom | tr -d ' \n')
  trap finish EXIT
  data=$work/data
  mkdir "$data"

  log "Архив"
  if [[ -f $archive.sha256 ]]; then
    [[ $(sha256sum <"$archive" | cut -d ' ' -f 1) == $(cut -d ' ' -f 1 "$archive.sha256") ]] || fail "хеш архива не совпадает"
  fi
  tar -C "$data" -xzf "$archive"
  manifest "$data" >"$work/files"
  same "$data/SHA256SUMS" "$work/files" "состав или хеши файлов не совпадают"
  printf 'Файлов с верными хешами: %s\n' "$(wc -l <"$work/files" | tr -d ' ')"
  found=$(secret_files "$data")
  [[ -z $found ]] || fail "в копии есть запрещённые файлы:"$'\n'"${found//$data\//}"

  log "SQLite"
  python3 -I -c "$SQLITE_COUNTS" "$data/factory/factory.sqlite" "$data/factory/factory.checkpoints.sqlite" >"$work/sqlite.counts"
  same "$data/sqlite.counts" "$work/sqlite.counts" "число строк SQLite не совпадает"
  printf 'Таблиц с верным числом строк: %s\n' "$(wc -l <"$work/sqlite.counts" | tr -d ' ')"
  if [[ -d $data/factory/workspace/vibe-chat-app/.git ]]; then
    git -C "$data/factory/workspace/vibe-chat-app" fsck --no-dangling --no-progress \
      || fail "клон в рабочей области повреждён"
  fi

  log "PostgreSQL"
  start_postgres
  query -v password="$password" <<<"$ROLES_SQL"
  docker exec -i "$CONTAINER" pg_restore -h 127.0.0.1 -U postgres -d postgres --exit-on-error --single-transaction \
    <"$data/postgres.dump" || fail "схемы не восстановлены"
  query <<<"$COUNTS_SQL" >"$work/postgres.counts"
  same "$data/postgres.counts" "$work/postgres.counts" "число строк PostgreSQL не совпадает"
  printf 'Таблиц с верным числом строк: %s\n' "$(wc -l <"$work/postgres.counts" | tr -d ' ')"

  log "Доказательства QA Studio"
  query <<<"$EVIDENCE_SQL" >"$work/evidence"
  if [[ -s $work/evidence ]]; then
    (cd "$data/qa/attempts" && sha256sum -c "$work/evidence" >"$work/evidence.result" 2>&1) \
      || { grep -v ': OK$' "$work/evidence.result" >&2; fail "доказательства не совпадают с записями базы"; }
  fi
  printf 'Файлов, совпавших с записями qa.evidence: %s\n' "$(wc -l <"$work/evidence" | tr -d ' ')"

  log "Роли чатов"
  for environment in stage prod; do
    check_chat "$environment" "$repo"
  done
  query <<<"$COUNTS_SQL" >"$work/postgres.after"
  same "$work/postgres.counts" "$work/postgres.after" "после apply_schema изменилось число строк"

  log "Копия"
  cat "$data/versions.txt"
  printf '\nПроверка пройдена\n'
}

main "$@"
exit
