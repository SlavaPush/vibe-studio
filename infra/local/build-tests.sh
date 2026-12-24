#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"
repo=$(cd ../../../vibe-chat-e2e && pwd)
test_sha=${1:-}

if [[ ! $test_sha =~ ^[0-9a-f]{40}$ || $(git -C "$repo" rev-parse --verify --quiet "${test_sha}^{commit}") != "$test_sha" ]]; then
  echo "Нужен полный SHA commit из $repo" >&2
  exit 1
fi

mkdir -p images
if [[ -e images/$test_sha ]]; then
  echo "Образ для $test_sha уже зарегистрирован" >&2
  exit 1
fi
source_dir=$(mktemp -d)
trap 'rm -rf "$source_dir"' EXIT
git -C "$repo" archive "$test_sha" | tar -x -C "$source_dir"
docker build --iidfile "$source_dir/image.id" --pull=false --build-arg "TEST_SHA=$test_sha" -t "vibe-chat-e2e:$test_sha" "$source_dir"
(
  cd "$source_dir"
  docker image inspect --format '{{.Id}}' "$(cat image.id)"
  shasum -a 256 tests/smoke.spec.ts tests/login.users.ts
  permanent=(tests/auth-session.users.ts tests/conversation-isolation.users.ts tests/model-catalog.users.ts tests/model-session-boundary.users.ts)
  for path in "${permanent[@]}"; do
    if [[ -e $path ]]; then
      shasum -a 256 "${permanent[@]}"
      break
    fi
  done
  if [[ -e research ]]; then
    shasum -a 256 research/protocol.mjs research/explore.mjs
  fi
  if [[ -e tests/qa.ts ]]; then
    shasum -a 256 tests/qa.ts tests/fixtures.ts
  fi
) > "$source_dir/manifest"
if [[ -e $source_dir/agent ]]; then
  docker build --iidfile "$source_dir/agent.id" --pull=false --build-arg "TESTS_IMAGE=vibe-chat-e2e:$test_sha" \
    -t "vibe-chat-e2e-agent:$test_sha" -f "$source_dir/agent/Dockerfile" "$source_dir"
  docker image inspect --format '{{.Id}}' "$(cat "$source_dir/agent.id")" > "images/$test_sha.agent"
fi
set -C
cat "$source_dir/manifest" > "images/$test_sha"
