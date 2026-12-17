#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"
source .env
repo=$(cd ../../../vibe-chat-app && pwd)

if [[ -z $CHAT_SHA || $(git -C "$repo" rev-parse --verify --quiet "${CHAT_SHA}^{commit}") != "$CHAT_SHA" ]]; then
  echo "CHAT_SHA должен быть полным SHA commit из $repo" >&2
  exit 1
fi

changes=$(git -C "$repo" status --porcelain -- apps/chat)
if [[ -n $changes ]]; then
  printf 'Сборка остановлена: в %s есть изменения вне commit\n%s\n' "$repo" "$changes" >&2
  exit 1
fi

source_dir=$(mktemp -d)
trap 'rm -rf "$source_dir"' EXIT
git -C "$repo" archive "$CHAT_SHA" apps/chat | tar -x -C "$source_dir"
docker build -f "$source_dir/apps/chat/infra/Dockerfile" --build-arg "RENDER_GIT_COMMIT=$CHAT_SHA" -t "vibe-chat:$CHAT_SHA" "$source_dir/apps/chat"
