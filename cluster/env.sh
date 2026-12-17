# Sourced by cluster/*.sh (run on the machine with kubectl): loads config.env and defines kx.
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
[ -f "$REPO/config.env" ] || { echo "copy config.env.example to config.env and edit it" >&2; exit 1; }
set -a
# shellcheck disable=SC1091
. "$REPO/config.env"
set +a
: "${TRACEGEN_ROOT:?}" "${REPO_ON_PODS:?}" "${KCTX:?}" "${NS:?}" "${POD_PREFIX:?}"
kx() { timeout 600 kubectl --context "$KCTX" -n "$NS" exec "$1" -- bash -c "$2" 2>&1; }
pods() { kubectl --context "$KCTX" -n "$NS" get pods --no-headers 2>/dev/null |
    awk -v p="$POD_PREFIX" 'index($1, p) == 1 && $3 == "Running" {print $1}'; }
