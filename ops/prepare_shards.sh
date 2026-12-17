#!/usr/bin/env bash
# Download SWE-rebench V2.1 (Harbor) at a pinned revision to $TRACEGEN_ROOT/datasets and cut the ordered task list into shards of
# SHARD_SIZE tasks. Each shard is a folder of task copies with `network_mode = "no-network"` in task.toml's [agent]
# section: the sandbox has no internet while the agent works (no fetching the upstream fix), the verifier keeps it.
#   bash prepare_shards.sh   (on a pod with /root/tracegen/client)
set -euo pipefail
. "$(dirname "${BASH_SOURCE[0]}")/common.sh"
REPO=ibragim-bad/SWE-rebench-V2.1-harbor REV=0e0ee91c0e8b09472167ed6edc36dd22dd8e4c09
DATA="$T/datasets/swe-rebench-v2.1-harbor@${REV:0:12}"
ORDER="${ORDER:-$REPO/tasks/order_python_v1.txt}" SHARDS="${SHARDS:-$T/shards}" SHARD_SIZE="${SHARD_SIZE:-50}"
START="${START:-0}"   # first shard index (the non-Python list continues after the Python shards: ORDER=... START=226)
if [ ! -f "$DATA/.complete" ]; then
    # One git clone (a single pack) instead of 100K per-file HTTP requests, which the Hub rate-limits (429).
    # Cloned to the pod's local disk, checked out at REV, then copied to the share.
    G=/root/tracegen/swe-rebench-v2.1-harbor.git
    [ -d "$G/.git" ] || GIT_LFS_SKIP_SMUDGE=1 git clone -q --no-checkout "https://huggingface.co/datasets/$REPO" "$G"
    git -C "$G" -c advice.detachedHead=false checkout -q "$REV"
    [ "$(git -C "$G" rev-parse HEAD)" = "$REV" ] || { echo "checkout is not $REV"; exit 1; }
    n=$(ls "$G/tasks" | wc -l); [ "$n" = 21272 ] || { echo "incomplete clone: $n tasks"; exit 1; }
    mkdir -p "$DATA"; cp -r "$G/tasks" "$G/README.md" "$G/registry.json" "$DATA/"
    echo "$REV" > "$DATA/REVISION"; touch "$DATA/.complete"
fi
mkdir -p "$SHARDS"
i=$START
while mapfile -t -n "$SHARD_SIZE" batch && [ ${#batch[@]} -gt 0 ]; do
    s=$(printf 's%04d' $i); d="$SHARDS/$s"
    if [ ! -f "$d/.complete" ]; then
        [ -e "$d.partial" ] && mv "$d.partial" "$d.stale.$(date +%s)"
        mkdir -p "$d.partial/tasks"
        for t in "${batch[@]}"; do cp -r "$DATA/tasks/$t" "$d.partial/tasks/"; done
        sed -i '0,/^\[agent\]$/s//[agent]\nnetwork_mode = "no-network"/' "$d.partial"/tasks/*/task.toml
        [ "$(grep -l '^network_mode = "no-network"$' "$d.partial"/tasks/*/task.toml | wc -l)" = ${#batch[@]} ] \
            || { echo "$s: network patch missing in some task.toml"; exit 1; }
        printf '%s\n' "${batch[@]}" > "$d.partial/tasks.txt"
        mv "$d.partial" "$d"; touch "$d/.complete"
    fi
    i=$((i + 1))
done < "$ORDER"
echo "shards $START..$((i - 1)) of $SHARD_SIZE in $SHARDS ($(cat "$ORDER" | wc -l) tasks from $ORDER)"
