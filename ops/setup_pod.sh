#!/usr/bin/env bash
# One-time setup of a fresh pod for Qwen4 trace generation (idempotent). Everything goes to the pod's local disk:
#   1. zstd, uv; the recipe image vllm/vllm-openai-rocm:qwen4 at the digest pinned in vllm-image/, unpacked
#   2. /root/tracegen/venv-qwen4-image (uv Python 3.14 + the image's dist-packages)
#   3. /root/tracegen/client: Harbor 0.27.0 + mini-swe-agent 2.4.6 + LiteLLM (uv.lock of post_train_eval swebv)
#   4. /root/tracegen/venv-router: vllm-router
# Secrets (Dune, HF) are pushed separately from the machine with kubectl (cluster/push_secrets.sh), never via the share.
set -euo pipefail
. "$(dirname "${BASH_SOURCE[0]}")/common.sh"
S="$T"
OUT=/root/tracegen/qwen4-image
export PATH="/root/.local/bin:/usr/local/bin:$PATH" UV_CACHE_DIR=/root/tracegen/uv-cache
mkdir -p /root/tracegen
command -v zstd > /dev/null || (apt-get update -qq && apt-get install -y -qq zstd) > /dev/null
command -v uv > /dev/null || { curl -LsSf https://astral.sh/uv/install.sh | sh > /dev/null; }   # uv into /root/.local/bin
if [ ! -f "$OUT/rootfs/usr/local/lib/python3.14/dist-packages/vllm/__init__.py" ]; then
    mkdir -p "$OUT/blobs"
    # The image is pinned by the manifest and config in vllm-image/ (the tag is mutable). Layers come from the
    # content-addressed cache on the share when present, otherwise from Docker Hub by digest (sha256-checked).
    cp "$REPO/vllm-image/manifest.json" "$REPO/vllm-image/config.json" "$OUT/"
    [ -d "$S/cache/qwen4-image/blobs" ] && cp -n "$S/cache/qwen4-image/blobs/"* "$OUT/blobs/"
    SAVED=1 python3 "$REPO/ops/fetch_image.py" vllm/vllm-openai-rocm qwen4 "$OUT"
fi
bash "$REPO/ops/setup_image_venv.sh" 2>&1 | grep -v "LLVM\|duplicate\|^$" | tail -2 || true
mkdir -p /root/tracegen/client
cp "$REPO/client/pyproject.toml" "$REPO/client/uv.lock" /root/tracegen/client/
(cd /root/tracegen/client && uv sync --frozen -q --python 3.12)
/root/tracegen/client/.venv/bin/python -c 'import importlib.metadata as m; print("harbor", m.version("harbor"), "mini-swe-agent", m.version("mini-swe-agent"), "litellm", m.version("litellm"))'
[ -x /root/tracegen/venv-router/bin/vllm-router ] || { uv venv -q --python 3.12 /root/tracegen/venv-router && uv pip install -q --python /root/tracegen/venv-router/bin/python "vllm-router==${ROUTER_VERSION:-0.1.17}"; }
ls /root/tracegen/venv-router/bin | grep -i router
touch /root/tracegen/setup.done   # cluster/watch.sh waits for this marker (set -e: only reached on success)
echo "setup_pod done on $(hostname) $(date -u +%H:%M:%S)"
