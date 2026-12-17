#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"
repo=$(cd ../../../vibe-chat-e2e && pwd)
test_sha=${1:-}

if [[ -z $test_sha || $(git -C "$repo" rev-parse --verify --quiet "${test_sha}^{commit}") != "$test_sha" ]]; then
  echo "Нужен полный SHA commit из $repo" >&2
  exit 1
fi

source_dir=$(mktemp -d)
trap 'rm -rf "$source_dir"' EXIT
git -C "$repo" archive "$test_sha" | tar -x -C "$source_dir"
docker build --build-arg "TEST_SHA=$test_sha" -t "vibe-chat-e2e:$test_sha" "$source_dir"
