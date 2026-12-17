#!/usr/bin/env bash
# Copy this checkout (code + config.env, no .git, no logs) to $REPO_ON_PODS on the share, through the first pod.
# Re-run after every code or config change; running drivers keep the code they started with.
#   bash cluster/sync.sh [pod]
set -euo pipefail
. "$(dirname "${BASH_SOURCE[0]}")/env.sh"
POD="${1:-$(pods | head -1)}"
[ -n "$POD" ] || { echo "no running pod with prefix $POD_PREFIX" >&2; exit 1; }
tar -C "$REPO" --exclude=.git --exclude=logs --exclude=__pycache__ --exclude=.watch.stop -cf - . |
    kubectl --context "$KCTX" -n "$NS" exec -i "$POD" -- bash -c \
    "mkdir -p '$REPO_ON_PODS' && tar -xf - -C '$REPO_ON_PODS' --no-same-owner && echo synced to $REPO_ON_PODS on \$(hostname)"
