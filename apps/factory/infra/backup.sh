#!/usr/bin/env bash
set -euo pipefail

HOST="factory-vps"
DEST=""

usage() {
  cat <<'EOF'
Использование: bash backup.sh [--host <ssh-хост>] [--dest <каталог>]

Копирует состояние фабрики с VPS на компьютер владельца. Запускать на компьютере
владельца, когда сервис factory-api на VPS остановлен (sudo systemctl stop factory-api):
копировать SQLite работающего сервиса нельзя.

Параметры:
  --host <ssh-хост>  хост SSH из ~/.ssh/config (по умолчанию factory-vps)
  --dest <каталог>   каталог копии (по умолчанию ~/backups/vibe-factory/<ГГГГ-ММ-ДД>);
                     хранить вне репозитория: в копии есть .env и ключ GitHub App
  -h, --help         показать эту справку

Результат:
  <каталог>/factory/        /home/factory/factory целиком, кроме *.bak-*: .env, vps.env,
                           ключ GitHub App, factory.sqlite, factory.checkpoints.sqlite
                           (с -wal и -shm), artifacts/, workspace/
  <каталог>/versions.txt   commit клона, образы Docker, ветки factory/* в workspace

Повторный запуск с тем же каталогом приводит копию в точное соответствие серверу
(файлы, которых нет на сервере, удаляются из <каталог>/factory/).
EOF
}

fail() {
  printf 'Ошибка: %s\n' "$*" >&2
  exit 1
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --host)
      [ "$#" -ge 2 ] || fail "для --host не указано значение"
      HOST="$2"
      shift 2
      ;;
    --dest)
      [ "$#" -ge 2 ] || fail "для --dest не указано значение"
      DEST="$2"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      fail "неизвестный параметр $1 (справка: --help)"
      ;;
  esac
done

[ -n "$HOST" ] || fail "пустое значение --host"
if [ -z "$DEST" ]; then
  DEST="$HOME/backups/vibe-factory/$(date +%F)"
fi

echo "Проверка сервиса factory-api на $HOST"
STATE="$(ssh "$HOST" bash -s <<'EOF'
test -d /home/factory/factory || { echo missing; exit 0; }
systemctl is-active factory-api || true
EOF
)" || fail "не удалось подключиться к $HOST по SSH"
case "$STATE" in
  missing)
    fail "на $HOST нет каталога /home/factory/factory"
    ;;
  inactive|failed)
    echo "Сервис factory-api: $STATE"
    ;;
  *)
    fail "сервис factory-api на $HOST в состоянии ${STATE:-неизвестно}; остановить его: ssh $HOST, затем sudo systemctl stop factory-api"
    ;;
esac

mkdir -p "$DEST/factory"
chmod 700 "$DEST"
VERSIONS="$DEST/versions.txt"

{
  echo "Хост: $HOST"
  echo "Дата копии: $(date '+%Y-%m-%d %H:%M:%S %z')"
  ssh "$HOST" bash -s <<'EOF'
echo "Commit клона /home/factory/vibe-studio: $(git -C /home/factory/vibe-studio rev-parse HEAD 2>/dev/null || echo 'нет клона')"
echo "Образы Docker (имя, id, дата создания, размер):"
for image in vibe-factory-sandbox:p4 factory-python-sandbox:p5 postgres:17-alpine; do
  line="$(docker image ls --format '{{.Repository}}:{{.Tag}} {{.ID}} {{.CreatedAt}} {{.Size}}' "$image" 2>/dev/null || true)"
  echo "  ${line:-$image нет}"
done
EOF
} > "$VERSIONS"

echo "Копирование $HOST:/home/factory/factory/ в $DEST/factory/"
rsync -a --delete --exclude '*.bak-*' "$HOST:/home/factory/factory/" "$DEST/factory/"
chmod 700 "$DEST/factory"

echo "Проверка целостности SQLite"
CHECK_DIR="$(mktemp -d)"
trap 'rm -rf "$CHECK_DIR"' EXIT
for db in factory.sqlite factory.checkpoints.sqlite; do
  path="$DEST/factory/$db"
  [ -f "$path" ] || fail "в копии нет $db"
  rm -f "$CHECK_DIR"/*
  cp "$path" "$CHECK_DIR/$db"
  if [ -f "$path-wal" ]; then
    cp "$path-wal" "$CHECK_DIR/$db-wal"
  fi
  result="$(python3 -c '
import sqlite3, sys
connection = sqlite3.connect(sys.argv[1])
try:
    print(connection.execute("PRAGMA integrity_check").fetchone()[0])
finally:
    connection.close()
' "$CHECK_DIR/$db")" || fail "не удалось проверить $db"
  [ "$result" = "ok" ] || fail "PRAGMA integrity_check для $db вернул: $result"
  echo "  $db: ok"
done

CLONE="$DEST/factory/workspace/vibe-chat-app"
if [ -d "$CLONE/.git" ]; then
  BRANCHES="$(git -C "$CLONE" branch --list 'factory/*')"
else
  BRANCHES="  (клона workspace/vibe-chat-app в копии нет)"
fi
{
  echo "Ветки factory/* в workspace/vibe-chat-app:"
  echo "${BRANCHES:-  (нет)}"
} >> "$VERSIONS"

echo
echo "Копия: $DEST"
echo "Размер: $(du -sh "$DEST" | cut -f1)"
echo "Ветки factory/* в workspace/vibe-chat-app:"
echo "${BRANCHES:-  (нет)}"
echo "Версии: $VERSIONS"
