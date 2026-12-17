# Tasks and shards

`ops/driver.py` reads a shard folder: `sNNNN/` subfolders, each holding `tasks/<task>/` (Harbor task dirs),
`tasks.txt` and `.complete`. The driver writes `oracle_ok.txt` into each shard as its oracle job finishes, so every
run needs its own copy of the shards.

## Requirements for a task

- **No network for the agent.** In the task's `task.toml`, the `[agent]` section must have
  `network_mode = "no-network"`. The sandbox is offline while the agent works, so it cannot fetch the upstream fix;
  the verifier keeps the network.
- **History ends at the base commit.** The repository's git history must stop at the base commit, with no future refs
  or tags.
- **Memory.** Dune caps a sandbox at 16 GB. The driver overrides larger requests with `override_memory_mb`.
- **Leaks through the image.** Check prebuilt images for a newer installed copy of the project (in site-packages) that
  already contains the fix. We found one in Scale-SWE and dropped such tasks with a check run in the verifier.
- **Verifier.** It must score the gold patch 1, which the oracle pass checks. It should also score an empty patch 0:
  one source's eval script always exits 0 and would grade every trial as resolved.

## SWE-rebench V2.1

`ops/prepare_shards.sh` clones `ibragim-bad/SWE-rebench-V2.1-harbor` at revision
`0e0ee91c0e8b09472167ed6edc36dd22dd8e4c09` (21,272 tasks) into `$TRACEGEN_ROOT/datasets`. It then cuts
`tasks/order_python_v1.txt` into shards of 50 and sets `network_mode = "no-network"`.

The order comes from `ops/select_tasks.py`: Python tasks with no quality flags, minus the 12 SWE-bench Verified
repositories, round-robin over repositories (seed 0). Any prefix of the order therefore covers as many repositories
as possible.

```bash
bash $REPO_ON_PODS/ops/prepare_shards.sh        # on a pod after setup_pod.sh; SHARDS=<folder> to choose the output
```

## Scale-SWE

The Scale-SWE run used 16,730 tasks: PrimeIntellect/Scale-SWE-Verified, minus SWE-bench Verified repositories, minus
tasks already in V2.1. They are in 335 shards with the leak check in every verifier. The builder for these shards is
not in this repository yet. On our cluster, copy the existing shards and clear the old oracle results:

```bash
cp -r <existing shards-scaleswe> $TRACEGEN_ROOT/shards-scaleswe
find $TRACEGEN_ROOT/shards-scaleswe -name 'oracle_ok.*' -delete
```
