#!/usr/bin/env bash
# Serve Qwen4-35B-A3B on every GPU of this pod, for trace generation: one engine per GPU (DP=8, TP=1) on 127.0.0.1
# ports 8401..8408, and vllm-router on 127.0.0.1:8400 with the sticky_least_loaded policy (a rollout's X-Session-ID
# header pins it to one engine: its prefix stays in that engine's KV cache; new sessions go to the least loaded one).
# Nothing listens beyond 127.0.0.1. The recipe image's vLLM (unpacked by setup_pod.sh), BF16 weights (no MXFP4: the
# teacher stays exact), CUDA graphs on, prefix caching on, max_model_len 262144 (the 256K cap on a whole rollout).
# Each engine gets its own --seed (identical first replies were seen across restarts with the default seed 0).
# A supervisor loop restarts an engine that exits. Stop: touch /root/tracegen/serve.stop, or kill this script's pid.
#   setsid -f bash ops/serve_pod.sh >> $TRACEGEN_ROOT/logs/serve_<node>.log 2>&1 < /dev/null
set -uo pipefail
. "$(dirname "${BASH_SOURCE[0]}")/common.sh"
NODE="$(hostname)"
SRC="$T/models/Qwen4-35B-A3B" M=/root/tracegen/models/Qwen4-35B-A3B
# download_qwen4.sh writes REVISION last: without it the weights are missing or still downloading.
[ -f "$SRC/REVISION" ] || { echo "no complete weights at $SRC (run ops/download_qwen4.sh first)"; exit 1; }
LOGS="$T/logs/vllm_$NODE"; mkdir -p "$LOGS"
NGPU="${NGPU:-8}" BASE_PORT="${BASE_PORT:-8400}" MAX_LEN="${MAX_LEN:-262144}" EXTRA="${EXTRA:-}"
SEED_BASE="${SEED_BASE:-$(( $(printf '%d' "'${NODE: -1}") * 100 ))}"   # distinct per node (last char of the name)
rm -f /root/tracegen/serve.stop

# Weights on local disk (one read of the shared copy per pod; engine restarts then load fast).
if [ ! -f "$M/.complete" ]; then
    mkdir -p "$M" && cp -r "$SRC"/. "$M"/ && touch "$M/.complete"
fi
echo "$(date -u '+%F %T') weights $(du -sh "$M" | cut -f1) at $M (rev $(cat "$M/REVISION" 2>/dev/null))"

IMAGE_ROOT=/root/tracegen/qwen4-image/rootfs V=/root/tracegen/venv-qwen4-image
SP="$IMAGE_ROOT/usr/local/lib/python3.14/dist-packages"
source "$V/bin/activate"
export VLLM_USE_RUST_FRONTEND=0   # the image has no vllm-rs; the Python frontend renders with encoding_qwen4.py
export HIP_FORCE_DEV_KERNARG=1 SAFETENSORS_FAST_GPU=1 HSA_ENABLE_IPC_MODE_LEGACY=1 TOKENIZERS_PARALLELISM=false
export PYTORCH_NVML_BASED_CUDA_CHECK=1 ROCPROFILER_QUEUE_INTERPOSITION=0 MIOPEN_DEBUG_CONV_DIRECT=0 MIOPEN_DEBUG_CONV_GEMM=0
export PYTHONPATH="$SP/_rocm_sdk_core/share/amd_smi"
export SDK_DEV="$SP/_rocm_sdk_devel" SDK_CORE="$SP/_rocm_sdk_core"
export ROCM_PATH="$SDK_DEV" ROCM_HOME="$SDK_DEV" HIP_PATH="$SDK_DEV" HIP_PLATFORM=amd
export HIP_CLANG_PATH="$SDK_DEV/lib/llvm/bin" HIP_DEVICE_LIB_PATH="$SDK_CORE/lib/llvm/amdgcn/bitcode"
export LD_LIBRARY_PATH="$SDK_DEV/lib:$SDK_DEV/lib/rocm_sysdeps/lib:$SDK_CORE/lib:$SDK_CORE/lib/rocm_sysdeps/lib"
export PATH="$SDK_DEV/bin:$SDK_DEV/lib/llvm/bin:$SDK_CORE/bin:$PATH"
export HSA_NO_SCRATCH_RECLAIM=1 VLLM_ROCM_USE_AITER=1 VLLM_ENGINE_READY_TIMEOUT_S=3600 HF_HOME=/root/tracegen/hf
ulimit -c 0   # no core dumps (a GPU fault once wrote gigabytes into the working directory)
cd /root/tracegen

start_engine() {   # $1 = GPU index
    local g=$1 port=$((BASE_PORT + 1 + $1))
    echo "$(date -u '+%F %T') start engine GPU $g port $port seed $((SEED_BASE + g))" | tee -a "$LOGS/engine_$g.log"
    HIP_VISIBLE_DEVICES=$g setsid python -m vllm.entrypoints.cli.main serve "$M" --served-model-name qwen4-35b-a3b \
        --host 127.0.0.1 --port "$port" --trust-remote-code --enable-prefix-caching --tensor-parallel-size 1 \
        --max-model-len "$MAX_LEN" --gpu-memory-utilization 0.90 --seed $((SEED_BASE + g)) \
        --enable-auto-tool-choice --tool-call-parser qwen4 --reasoning-parser qwen4 $EXTRA >> "$LOGS/engine_$g.log" 2>&1 &
    PIDS[$g]=$!
}

declare -A PIDS
for g in $(seq 0 $((NGPU - 1))); do start_engine "$g"; done
urls=(); for g in $(seq 0 $((NGPU - 1))); do urls+=("http://127.0.0.1:$((BASE_PORT + 1 + g))"); done
/root/tracegen/venv-router/bin/vllm-router --host 127.0.0.1 --port "$BASE_PORT" --worker-urls "${urls[@]}" \
    --policy sticky_least_loaded --request-timeout-secs 21600 --disable-retries --disable-circuit-breaker \
    --worker-startup-timeout-secs 3600 --log-level warning >> "$LOGS/router.log" 2>&1 &
ROUTER=$!
echo "$(date -u '+%F %T') router pid $ROUTER on 127.0.0.1:$BASE_PORT -> ${urls[*]}"

# Supervisor: restart a dead engine or router; stop everything on serve.stop.
while [ ! -f /root/tracegen/serve.stop ]; do
    sleep 30
    for g in "${!PIDS[@]}"; do
        if ! kill -0 "${PIDS[$g]}" 2> /dev/null; then
            echo "$(date -u '+%F %T') engine GPU $g exited; restarting"; start_engine "$g"
        fi
    done
    if ! kill -0 "$ROUTER" 2> /dev/null; then
        echo "$(date -u '+%F %T') router exited; restarting"
        /root/tracegen/venv-router/bin/vllm-router --host 127.0.0.1 --port "$BASE_PORT" --worker-urls "${urls[@]}" \
            --policy sticky_least_loaded --request-timeout-secs 21600 --disable-retries --disable-circuit-breaker \
            --worker-startup-timeout-secs 3600 --log-level warning >> "$LOGS/router.log" 2>&1 &
        ROUTER=$!
    fi
done
echo "$(date -u '+%F %T') serve.stop: stopping engines and router"
kill "$ROUTER" 2> /dev/null
for g in "${!PIDS[@]}"; do kill -- -"${PIDS[$g]}" 2> /dev/null || kill "${PIDS[$g]}" 2> /dev/null; done
wait
echo "$(date -u '+%F %T') stopped"
