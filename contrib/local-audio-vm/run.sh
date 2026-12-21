#!/bin/sh
# Run the local-audio scenarios in a Linux VM (Docker / OrbStack).
# Usage: contrib/local-audio-vm/run.sh [extra docker run flags]
#   e.g. run.sh --cpuset-cpus=0 -e ONLY=s7
set -e
HERE=$(cd "$(dirname "$0")" && pwd)
REPO=$(cd "$HERE/../.." && pwd)
OUT=${OUT:-$HERE/out}
CREDS=${CREDS:-$HOME/.qobuz-proxy/credentials.json}
MEMORY=${MEMORY:-4g}
[ -f "$CREDS" ] || { echo "No Qobuz credentials at $CREDS (log in with qobuz-proxy first, or set CREDS)" >&2; exit 2; }
mkdir -p "$OUT"
docker build -q -t qp-local-audio-vm "$HERE" >/dev/null
exec docker run --rm --memory="$MEMORY" --memory-swap="$MEMORY" --cap-add NET_ADMIN "$@" \
  -v "$REPO":/src:ro -v "$OUT":/out -v "$CREDS":/root/.qobuz-proxy/credentials.json:ro \
  qp-local-audio-vm uv run --frozen python /work/contrib/local-audio-vm/scenarios.py
