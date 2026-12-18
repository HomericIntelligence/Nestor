#!/usr/bin/env bash
# Clean-install smoke for the packaged Nestor linux/amd64 image.
set -euo pipefail

test "$(docker image inspect --format '{{.Os}}/{{.Architecture}}' "$RELEASE_IMAGE")" = "linux/amd64"

smoke_credential="ci-smoke-only-credential"
cleanup() {
  if [ -n "${cid:-}" ]; then
    docker rm -f "$cid" >/dev/null 2>&1 || :
  fi
}
trap cleanup EXIT

cid=$(docker run -d \
  -e NATS_URL=nats://invalid.local:4222 \
  -e NESTOR_AUTH_TOKEN="$smoke_credential" \
  -e NESTOR_BIND_ADDR=0.0.0.0 \
  -p 18081:8081 \
  "$RELEASE_IMAGE")

ok=0
for _ in $(seq 1 30); do
  if curl -fsS -H "Authorization: Bearer ${smoke_credential}" \
    http://127.0.0.1:18081/v1/health >/dev/null; then
    ok=1
    break
  fi
  sleep 1
done

if [ "$ok" -ne 1 ]; then
  echo "packaged image did not serve /v1/health within 30s; logs:" >&2
  docker logs "$cid" >&2
  exit 1
fi
echo "OK: Nestor image clean-install health smoke passed"
