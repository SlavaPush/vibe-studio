#!/usr/bin/env bash
ROOT=/opt/vibe
STUDIO=$ROOT/vibe-studio
TESTS=$ROOT/vibe-chat-e2e
SERVER=$STUDIO/infra/server
QA_PYTHON=$STUDIO/apps/qa/api/.venv/bin/python
FACTORY_PYTHON=$STUDIO/apps/factory/api/.venv/bin/python
FACTORY_DATABASE=/var/lib/vibe/factory/factory.sqlite
LOG=$ROOT/deploys.log
SCHEMAS=(access environments qa chat_stage chat_prod)
SECRET_FILES=('*.pem' '*.key' '.env' '*.env' '.env.local' '.env.*.local' 'users.json')

COUNTS_SQL="
SELECT format('SELECT %L, count(*) FROM %I.%I', n.nspname || '.' || c.relname, n.nspname, c.relname)
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r', 'p') AND c.relname <> 'sessions'
  AND n.nspname IN ('access', 'environments', 'qa', 'chat_stage', 'chat_prod')
ORDER BY n.nspname COLLATE \"C\", c.relname COLLATE \"C\" \\gexec"

SQLITE_COUNTS='
import sqlite3, sys
for path in sys.argv[1:]:
    conn = sqlite3.connect(f"file:{path}?mode=rw", uri=True)
    result = conn.execute("PRAGMA integrity_check").fetchone()[0]
    if result != "ok":
        sys.exit(f"integrity_check {path}: {result}")
    names = conn.execute("SELECT name FROM sqlite_master WHERE type = ? AND name NOT IN (?, ?) ORDER BY name",
                         ("table", "sessions", "sqlite_sequence"))
    for (name,) in names.fetchall():
        count = conn.execute(f"SELECT count(*) FROM \"{name}\"").fetchone()[0]
        print(path.rsplit("/", 1)[-1], name, count, sep="\t")
'

log() {
  printf '\n==> %s\n' "$*"
}

fail() {
  printf 'Ошибка: %s\n' "$*" >&2
  exit 1
}

manifest() {
  (cd "$1" && find . -type f ! -name SHA256SUMS -print0 | LC_ALL=C sort -z | xargs -0 sha256sum)
}

secret_files() {
  local pattern args=()
  for pattern in "${SECRET_FILES[@]}"; do
    args+=(-o -name "$pattern")
  done
  find "$1" \( "${args[@]:1}" \) -print
}

run_as() {
  local name=$1
  shift
  sudo systemd-run --quiet --pipe --wait --collect --uid="$name" \
    -p "EnvironmentFile=/etc/vibe/$name.env" -p "WorkingDirectory=$STUDIO" \
    -E PYTHONDONTWRITEBYTECODE=1 -- "${@}"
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
