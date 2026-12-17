# Sourced by the shell scripts in ops/. Sets REPO (this checkout, as the pod sees it) and T (the state folder).
# Settings come from the environment or from $REPO/config.env (no secrets in that file).
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [ -f "$REPO/config.env" ]; then
    set -a
    # shellcheck disable=SC1091
    . "$REPO/config.env"
    set +a
fi
: "${TRACEGEN_ROOT:?set TRACEGEN_ROOT (shared folder for models, cache, datasets, shards, runs, logs) in config.env}"
T="$TRACEGEN_ROOT"
