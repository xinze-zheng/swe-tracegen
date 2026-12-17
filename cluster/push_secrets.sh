#!/usr/bin/env bash
# Write the Dune credentials (and the HF token, if the file exists) to one pod's LOCAL disk, mode 600, through stdin:
# they never appear in a command line or on the share. Re-run for every new pod (cluster/watch.sh does it).
#   bash cluster/push_secrets.sh <pod>
set -euo pipefail
. "$(dirname "${BASH_SOURCE[0]}")/env.sh"
POD="${1:?usage: push_secrets.sh <pod>}"
: "${DUNE_KEY_FILE:?}" "${DAYTONA_API_URL:?}"
[ -s "$DUNE_KEY_FILE" ] || { echo "missing $DUNE_KEY_FILE" >&2; exit 1; }
{ printf 'export DAYTONA_API_URL=%s\n' "$DAYTONA_API_URL"
  printf 'export DAYTONA_API_KEY=%s\n' "$(tr -d '\r\n' < "$DUNE_KEY_FILE")"
  printf 'export HARBOR_TELEMETRY=0\n'; } |
  kubectl --context "$KCTX" -n "$NS" exec -i "$POD" -- bash -c '
    umask 077; mkdir -p /root/.config/post_train_eval; cat > /root/.config/post_train_eval/dune.env
    echo "wrote dune.env ($(stat -c %a /root/.config/post_train_eval/dune.env)) on $(hostname)"'
if [ -n "${HF_TOKEN_FILE:-}" ] && [ -s "$HF_TOKEN_FILE" ]; then
    printf 'export HF_TOKEN=%s\n' "$(tr -d '\r\n' < "$HF_TOKEN_FILE")" |
      kubectl --context "$KCTX" -n "$NS" exec -i "$POD" -- bash -c '
        umask 077; mkdir -p /root/.config/post_train_eval; cat > /root/.config/post_train_eval/hf.env
        echo "wrote hf.env ($(stat -c %a /root/.config/post_train_eval/hf.env)) on $(hostname)"'
fi
