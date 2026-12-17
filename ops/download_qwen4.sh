#!/usr/bin/env bash
# Download Qwen/Qwen4-35B-A3B at a pinned revision to $TRACEGEN_ROOT/models (114 GB: BF16 weights, MTP, N-gram table, tokenizers).
# Token from the pod-local hf.env only (never `hf auth login`, never on the share). No GPU work.
#   mkdir -p $TRACEGEN_ROOT/logs; setsid -f bash ops/download_qwen4.sh >> $TRACEGEN_ROOT/logs/download_qwen4.log 2>&1
set -euo pipefail
REV="${REV:-c93e56b88723044caa5fb44d752795e41f7a0cc8}"   # main on 2026-12-11 ("Update MTP weights (1207)")
. "$(dirname "${BASH_SOURCE[0]}")/common.sh"
DST="${DST:-$T/models/Qwen4-35B-A3B}"
HF="${HF:-/root/tracegen/client/.venv/bin/hf}"   # huggingface-hub from client/uv.lock (run setup_pod.sh first)
[ -x "$HF" ] || { echo "no $HF: run ops/setup_pod.sh first, or set HF=<path to the hf CLI>" >&2; exit 1; }
[ -f /root/.config/post_train_eval/hf.env ] && source /root/.config/post_train_eval/hf.env
export HF_HUB_ENABLE_HF_TRANSFER=0 HF_HOME=/root/tracegen/hf
mkdir -p "$DST"
echo "$(date -u '+%F %T') $(hostname) downloading Qwen/Qwen4-35B-A3B@$REV to $DST"
"$HF" download Qwen/Qwen4-35B-A3B --revision "$REV" --local-dir "$DST" --max-workers 16
echo "$REV" > "$DST/REVISION"
du -sh "$DST"
echo "$(date -u '+%F %T') download done"
