# Operations

## How a run proceeds

- Each pod runs one driver. Drivers claim shards by creating directories under `runs/<run>/claims`. `mkdir` is atomic
  on NFS, so two pods never take the same shard.
- **Oracle job** (`<shard>.oracle`): the oracle agent on every task, with `oracle_concurrency` trials at once. It is
  the first build of each task image on Dune.
- **Gen job** (`<shard>.gen`): it starts after its shard's oracle job is done (`gen_after_oracle=1`). It runs 4
  rollouts of every oracle-passing task, all at once, so a gen job is up to 200 rollouts. The rollouts reuse the image
  the oracle built.
- **Infra reruns.** After each job, infrastructure errors (sandbox, model server) are copied to `<job>.failed/` and
  rerun once. Model outcomes stay: timeouts, a full context, and the agent's own exits.
- **Restarts.** A restarted driver resumes its own unfinished jobs and attaches to Harbor processes that are still
  alive; it never resumes over a live job. `ADOPT=<hosts>` takes over the claims of pods that are gone, and
  `cluster/watch.sh` sets it automatically.

## Knobs

The knobs are files in `runs/<run>/`, read every 30 s, so they can change while the run is live.

| File | Scale-SWE run | Meaning |
|---|---|---|
| `target_live` | 400 | A new gen shard starts while this pod has fewer live rollouts than this. |
| `lookahead` | 3 | Shards per pod that are oracle-done or oracle-running and waiting for generation. |
| `oracle_concurrency` | 25 | Trials per oracle job. These are the image builds. |
| `gen_after_oracle` | 1 | Keep at 1: concurrent first builds of one image fail on Dune. |
| `build_timeout_mult` | 6 | Multiplier on the task's image-build timeout. |
| `rerun_build_failures` | 0 | Keep at 0: mass reruns flooded Dune's build queue. |
| `max_shard` | unset | Pilot fence: only shards below this index are claimed. |
| `deadline_epoch` | | No new claims after this time. Running jobs finish. |
| `stop` / `stop_now` | | No new claims, and the driver exits when idle / the driver exits right away (Harbor jobs keep running). |

Env defaults in `ops/driver.py`: `N_ATTEMPTS=4`, `AGENT_TIMEOUT_MULT=4` (3000 s becomes 12000 s),
`SANDBOX_MEMORY_MB=16384`, `ROUTER=http://127.0.0.1:8400/v1`.

## Throughput

Dune's image builds are the bottleneck, not the GPUs.

- Builds top out at about 22-23 per minute org-wide (one image per task), which is about 1,400 new tasks per hour.
- With 4 x 8 GPUs, live rollouts averaged about 160 against a 1,600 cap, and the GPUs were about 14% busy on average.
- Raising `lookahead` only lengthened build latency.
- To get more data from the same builds, run more rollouts per task, or rerun tasks with 0 of 4 resolved. Their
  images are already built.

## Known traps

- **Harbor hang.** A job with an `AgentTimeoutError` can write its `result.json` and never exit, because the
  timed-out agent's thread keeps the process alive. SIGTERM that Harbor PID; the driver then runs its infra reruns and
  marks the shard done.
- **Dune incidents.** We saw an 11-hour stop of new builds (a storage resize on Dune's side) and a 4-hour slowdown
  (build median 11 to 40 min). There were also scattered `tls: bad record MAC` and "snapshot failed" build errors.
  Watch build latency, and send sandbox IDs to Dune.
- **Zombies.** The pod's PID 1 does not reap orphans, so zombies remain; the driver treats `Z` as exited.
- **Preemption.** Pods can be preempted. All state is on the share, and `cluster/watch.sh` sets up new pods and
  restarts drivers with `ADOPT`.
- **Seeds.** With the default seed 0, first replies repeated across restarts, so each engine has its own `--seed`.
- **vLLM build.** The public ROCm vLLM nightly hangs in graph capture. Use the pinned image (see `vllm.md`).
- **Sandbox environment.** The harness prepends a login-shell prologue and the task's test-command environment
  activation to `/root/.bashrc`, so the agent's `python` is the verifier's. It also links `/testbed` to the task's
  workdir. An eval harness without this setup will see a slightly different sandbox.

## Logs

| Log | Path |
|---|---|
| Engines | `$TRACEGEN_ROOT/logs/vllm_<node>/engine_<n>.log` |
| Serving supervisor | `$TRACEGEN_ROOT/logs/serve_<node>.log` |
| Drivers | `runs/<run>/logs/driver_<node>.log` |
| Harbor job logs | `runs/<run>/logs/<job>.log` |
| Watchdog | `logs/watch.log` in the local checkout |
