#!/usr/bin/env bash
set -euo pipefail
image=${1:?pass the locally built image tag}
cd "$(dirname "$0")/.."

if [[ $(docker image inspect --format '{{.Config.User}}' "$image") != '10001:10001' ]]; then
    printf '%s\n' 'Container should run as an unprivileged user.' >&2
    exit 1
fi
volume=$(docker volume create)
http_id=
cleanup() {
    if [[ -n "$http_id" ]]; then docker rm -f "$http_id" >/dev/null; fi
    docker volume rm "$volume" >/dev/null
}
trap cleanup EXIT

runtime=(--network none --read-only --cap-drop ALL --security-opt no-new-privileges:true
         --tmpfs '/tmp:mode=1777,noexec,nosuid,nodev' --mount "type=volume,source=$volume,target=/data")
python3 scripts/smoke-stdio.py -- docker run --rm -i "${runtime[@]}" "$image"
# Seed only synthetic state under the same runtime user. No container has network access.
docker run --rm "${runtime[@]}" --entrypoint python "$image" -c \
    'from speediance_mcp.config import Credentials, save_credentials; save_credentials(Credentials("athlete@example.invalid", "synthetic", "0"))'
docker run --rm "${runtime[@]}" "$image" status
http_id=$(docker run -d "${runtime[@]}" "$image" serve --http --public-url https://speediance.test)
if ! docker exec -i "$http_id" python - < scripts/smoke-http.py; then
    docker logs "$http_id"
    exit 1
fi
