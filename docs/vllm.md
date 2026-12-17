# vLLM: what is pinned and how to check it

## Image

We serve with the Qwen4 day-0 recipe image, unmodified, without docker. The pods have no docker, so
`ops/fetch_image.py` unpacks the layers to `/root/tracegen/qwen4-image/rootfs`, and `ops/setup_image_venv.sh` builds a
Python 3.14 venv on its dist-packages.

| Item | Value |
|---|---|
| Image | `vllm/vllm-openai-rocm:qwen4`, title "vLLM Qwen4-35B-A3B day0 (ROCm, MI355X)" |
| Image ID (config digest) | `sha256:c418d27ccabd9af268b5313bfe5a3dd4ccedb58d630dcac964566e21b57b7876` |
| Pinned files | `vllm-image/config.json` (its sha256 is the image ID) and `vllm-image/manifest.json` (37 layer digests; re-serialized, so its own sha256 `3d0c2051...` is not the registry's manifest digest) |
| vLLM version (startup log) | `0.35.0.dev0+g683f0b06219e` |
| Sources | Inferact/nur `683f0b06219e6c16bf427b2829984c058d7986c7`; Inferact/amd-kernels-nur `9015fa382a069aaa1251fbf4ef7228f43f79173b`; aiter configs `4d81942185dacbd8e4fa9ebad7068b30184541e3`; base `vllm/vllm-openai-rocm:nightly-5aea30579ad672c3c35be43112b7a1f7b293a09e` (0.34.1rc1.dev173) |
| Runtime | Python 3.14, ROCm 10.0 variant (`rocm100`), gfx950 |

The tag can move, so do not rely on it. `setup_pod.sh` always unpacks the layers listed in
`vllm-image/manifest.json`:
- It takes them from `$TRACEGEN_ROOT/cache/qwen4-image/blobs/` when present (8.6 GB, content-addressed).
- Otherwise it fetches them from Docker Hub by digest, and every layer is sha256-checked.

If Docker Hub ever drops these layers, keep a copy of `blobs/` or push it to a registry you control.

Not used: the public ROCm nightly `0.35.0rc1.dev807+gb94097132`. It hangs silently in CUDA-graph capture (batch size
256) and only works with `--enforce-eager`.

## Weights

`Qwen/Qwen4-35B-A3B` at revision `c93e56b88723044caa5fb44d752795e41f7a0cc8`, in BF16 with no quantization
(`ops/download_qwen4.sh`, 114 GB including MTP files we do not use). `serve_pod.sh` copies them once to each pod's
local disk.

## Launch (ops/serve_pod.sh)

- One engine per GPU (DP=8 via 8 processes, TP=1) on 127.0.0.1 ports 8401-8408. vllm-router 0.1.17 runs on 8400 with
  `--policy sticky_least_loaded --request-timeout-secs 21600 --disable-retries --disable-circuit-breaker`.
- Engine flags:
  - `--max-model-len 262144 --enable-prefix-caching --gpu-memory-utilization 0.90`
  - `--enable-auto-tool-choice --tool-call-parser qwen4 --reasoning-parser qwen4`
  - CUDA graphs on, and a distinct `--seed` per engine.
- `VLLM_USE_RUST_FRONTEND=0`. The image has no vllm-rs, so the Python frontend renders prompts with the checkpoint's
  `encoding_qwen4.py`.
- A supervisor loop restarts engines that exit. `touch /root/tracegen/serve.stop` stops the engines and the router.

## Host

MI355X nodes with amdgpu driver 6.16.13 and kernel 6.8.0. ROCm user-space images are sensitive to the host driver,
so record yours if it differs.

## Checks, with the values we saw

| Check | Expected |
|---|---|
| Startup log | `version 0.35.0.dev0+g683f0b06219e`; each engine ready in about 160 s; KV cache about 8.47M tokens |
| `ops/check_router.sh` | Each session's requests land on one engine, and sessions spread over the engines |
| `ops/smoke_roundtrip_router.py` | The next prompt is longer with the reasoning kept (1,554 chars of reasoning gave +596 tokens). Prefix cache: an 11,868-token prompt sent twice hits 10,880 tokens the second time (KV block 1088 tokens, so short prompts never hit) |
| `ops/replay_check.py <job dir>` (after a run) | A late turn's request, rebuilt from the stored messages, counts exactly the `prompt_tokens` vLLM recorded |
