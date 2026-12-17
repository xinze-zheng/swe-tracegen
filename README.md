# swe-tracegen

Generate SWE agent traces with a local teacher model. It is built for Kubernetes pods with 8 AMD MI355X GPUs each and
a shared filesystem, with sandboxes on Dune (Daytona API) driven by Harbor.

- **Teacher:** Qwen4-35B-A3B served by vLLM, one engine per GPU, behind a sticky router.
- **Agent:** mini-swe-agent 2.4.6 with its stock `swebench.yaml`, the same harness as our SWE-bench Verified eval. It
  has a single `bash` tool, uses no summarization, and has a 256K context per rollout.
- **Past reasoning is kept in every prompt**, and this is verified (see [docs/thinking.md](docs/thinking.md)).
- **Per task:**
  1. An oracle pass on Dune (gold patch + verifier) checks the environment.
  2. Only if it passes, 4 rollouts run.
  3. Every rollout is graded by the task's verifier.

This code produced the Qwen4 trace runs on SWE-rebench V2.1 (38.7K rollouts) and Scale-SWE (62.6K rollouts) on
4 pods x 8 GPUs.

## Layout

| Path | Runs on | What it does |
|---|---|---|
| `config.env.example` | — | The only settings file. Copy it to `config.env`. |
| `cluster/sync.sh` | kubectl machine | Copy this checkout and `config.env` to the share, where the pods run it. |
| `cluster/push_secrets.sh` | kubectl machine | Write the Dune key and HF token to a pod's local disk, never to the share. |
| `cluster/watch.sh` | kubectl machine | Launcher and watchdog: per pod, it runs setup, serving and the driver, and it survives preemption. |
| `k8s/tracegen-job.yaml` | — | Job template: N idle pods x 8 GPUs with the share mounted. |
| `ops/setup_pod.sh` | pod | One-time setup on local disk: the vLLM image venv, the Harbor client (`client/uv.lock`) and vllm-router. |
| `ops/serve_pod.sh` | pod | 8 vLLM engines plus the router on 127.0.0.1:8400. |
| `ops/driver.py` | pod | Runs per-shard Harbor jobs (oracle, then gen), with claims, resume, infra reruns and live knobs. |
| `harness/` | pod (via Harbor) | Host-side mini-swe-agent with a session header and the sandbox environment fix. |
| `ops/status.py` | pod | Run progress. |
| `ops/check_router.sh`, `ops/smoke_roundtrip_router.py` | pod | Pre-run checks: router stickiness, thinking round trip and prefix cache. |
| `ops/trace_checks.py`, `ops/replay_check.py` | pod | Post-run checks: past reasoning really was in the prompts, plus suspicious-command flags. |
| `ops/engine_stats.sh` | pod | Live engine load. |
| `ops/prepare_shards.sh`, `ops/select_tasks.py`, `tasks/` | pod | Build SWE-rebench V2.1 shards (see [docs/tasks.md](docs/tasks.md)). |
| `ops/download_qwen4.sh`, `ops/fetch_image.py`, `vllm-image/` | pod | Fetch the pinned weights and the vLLM image, which is pinned by its manifest and config in `vllm-image/` (see [docs/vllm.md](docs/vllm.md)). |
| `examples/run/` | — | Run knob values used for the Scale-SWE run. |

## Quick start

On the machine with kubectl:

```bash
cp config.env.example config.env     # set TRACEGEN_ROOT, REPO_ON_PODS, KCTX, POD_PREFIX, secret file paths
set -a; . ./config.env; set +a       # the commands below use these variables
kubectl --context $KCTX apply -f k8s/tracegen-job.yaml    # or reuse pods whose names start with POD_PREFIX
bash cluster/sync.sh                 # code + config.env -> $REPO_ON_PODS on the share
```

**Set up the pods.** The first pass on a fresh pod pushes the secrets and runs `ops/setup_pod.sh`. Without
`cache/qwen4-image/blobs` under `$TRACEGEN_ROOT`, it downloads the pinned vLLM image from Docker Hub (8.6 GB per pod).

```bash
RUN=<run> DRIVERS=0 ONCE=1 bash cluster/watch.sh     # re-run until every pod reports setup done (logs/watch.log)
```

**Inputs**, once, under `$TRACEGEN_ROOT` (details in [docs/vllm.md](docs/vllm.md) and [docs/tasks.md](docs/tasks.md)):
- `models/Qwen4-35B-A3B`: run `bash $REPO_ON_PODS/ops/download_qwen4.sh` on one pod, or copy an existing copy.
- Shards: `bash $REPO_ON_PODS/ops/prepare_shards.sh` for SWE-rebench V2.1, or a copy of existing shards. Every run
  needs its own copy.

**Run folder.** Create it on the share. The deadline is when new claims stop.

```bash
R=$TRACEGEN_ROOT/runs/<run>; POD=$(kubectl --context $KCTX get pods -o name | grep -m1 "/$POD_PREFIX")
kubectl --context $KCTX exec ${POD#pod/} -- bash -c "mkdir -p $R/logs && echo <shard folder> > $R/shards_dir &&
  cp $REPO_ON_PODS/examples/run/* $R/ && echo \$(( \$(date +%s) + 24*3600 )) > $R/deadline_epoch"
```

**Bring up the engines and check them.** `DRIVERS=0` means setup and serving only:

```bash
RUN=<run> DRIVERS=0 ONCE=1 bash cluster/watch.sh     # repeat until every pod has 8 healthy engines
kubectl --context $KCTX exec <pod> -- bash $REPO_ON_PODS/ops/check_router.sh
kubectl --context $KCTX exec <pod> -- /root/tracegen/client/.venv/bin/python $REPO_ON_PODS/ops/smoke_roundtrip_router.py --port 8400 --engines 8401-8408
```

**Generate**, and keep the watchdog running for the whole run:

```bash
RUN=<run> DRIVERS=1 setsid -f bash cluster/watch.sh   # log: logs/watch.log
kubectl --context $KCTX exec <pod> -- python3 $REPO_ON_PODS/ops/status.py <run>
```

**Stop:**
- `touch $TRACEGEN_ROOT/runs/<run>/stop` (on a pod). No new shards are claimed, the drivers exit when their jobs
  end, and then the watchdog stops the engines.
- `touch .watch.stop` here ends the watchdog.

**Outputs.** Each rollout lands in `$TRACEGEN_ROOT/runs/<run>/jobs/<shard>.gen/<trial>/`:
- `result.json`: reward, timing, exceptions;
- `agent/mini-swe-agent.trajectory.json`: the full message list, with `reasoning_content` and per-call usage;
- the verifier logs.

The oracle results are in `<shard>.oracle/`.

## Settings that matter

| Setting | Value | Where |
|---|---|---|
| Teacher | Qwen4-35B-A3B, revision `c93e56b8`, BF16 | `ops/download_qwen4.sh` |
| Server | vLLM `0.35.0.dev0+g683f0b06219e` (pinned recipe image), `--max-model-len 262144`, qwen4 reasoning and tool parsers, per-engine seed | `ops/serve_pod.sh`, [docs/vllm.md](docs/vllm.md) |
| Sampling | temperature 1.0, top_p 0.95, top_k 20, no per-call max_tokens | `MODEL_KWARGS` in `ops/driver.py` |
| Thinking | `preserve_thinking=true`, `reasoning_effort=high`; past reasoning sent back on every call | `ops/driver.py`, harness, [docs/thinking.md](docs/thinking.md) |
| Agent | mini-swe-agent 2.4.6, `swebench.yaml` unchanged (250 steps), agent offline, time limit 4 x 3000 s | `harness/`, `ops/driver.py` |
| Rollouts | 4 per oracle-passing task | `N_ATTEMPTS` |
| Sandboxes | Dune, 16 GB each (the Dune maximum) | `SANDBOX_MEMORY_MB` |

Operations, knobs and known traps: [docs/operations.md](docs/operations.md).
