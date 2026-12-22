#!/usr/bin/env bash
set -euo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
image="${PV_MINIO_IMAGE:-minio/minio:latest}"
if ! docker image inspect alpine:3.19 >/dev/null 2>&1; then
  docker pull alpine:3.19
fi
docker build --pull=false \
  -f "$root/verification/minio/Dockerfile" \
  -t "$image" \
  "$root/verification/minio"
docker run --rm "$image" --version
