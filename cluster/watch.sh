#!/usr/bin/env bash
# Launcher and watchdog for a trace-generation run, on the machine with kubectl. Every 5 minutes (one pass with
# ONCE=1), for each Running pod whose name starts with $POD_PREFIX:
#   - fresh pod (no Harbor client or no dune.env): push the secrets (cluster/push_secrets.sh), start ops/setup_pod.sh
#     in the background (it can take a while: image unpack, uv sync); later passes wait for it;
#   - ops/serve_pod.sh not running, the weights complete (REVISION file) and not stopped on purpose
#     (/root/tracegen/serve.stop): start it;
#   - DRIVERS=1, no driver, all 8 engines healthy, run not stopped, before the deadline (or with unfinished claims of
#     this host): start ops/driver.py. The first pod started in a pass adopts the claims of hosts that are gone (ADOPT),
#     which is how a run survives preempted pods;
#   - run over on a pod (deadline passed or runs/<RUN>/stop, no driver, no Harbor job, no unfinished claim of that
#     host): touch /root/tracegen/serve.stop, so the engines exit and the GPUs are free.
# Start with DRIVERS=0 (setup and serving only) to check the engines, then DRIVERS=1.
#   RUN=<run> DRIVERS=1 setsid -f bash cluster/watch.sh       stop: touch .watch.stop (in this checkout)
# Log: logs/watch.log in this checkout.
set -uo pipefail
. "$(dirname "${BASH_SOURCE[0]}")/env.sh"
RUN="${RUN:?set RUN=<run name>}" DRIVERS="${DRIVERS:-0}" ONCE="${ONCE:-0}"
T="$TRACEGEN_ROOT" P="$REPO_ON_PODS" R="$TRACEGEN_ROOT/runs/$RUN"
LOG="$REPO/logs/watch.log"; mkdir -p "$(dirname "$LOG")"
say() { echo "$(date -u '+%F %T') $*" | tee -a "$LOG"; }
while [ ! -f "$REPO/.watch.stop" ]; do
    ps_=$(pods)
    [ -z "$ps_" ] && { say "no running pods with prefix $POD_PREFIX"; [ "$ONCE" = 1 ] && break; sleep 300; continue; }
    # Claim owners are the drivers' hostnames (the node name with hostNetwork, else the pod name): ask each pod.
    hosts=""; for p in $ps_; do hosts="$hosts $(kx "$p" hostname | tail -1)"; done
    first="$(echo $ps_ | awk '{print $1}')"
    owners=$(kx "$first" "cat $R/claims/*/owner 2>/dev/null | awk '{print \$1}' | sort -u")
    orphans=""; for o in $owners; do [[ " $hosts " == *" $o "* ]] || orphans="$orphans,$o"; done
    orphans="${orphans#,}"
    adopted=0
    for p in $ps_; do
        st=$(kx "$p" "[ -f /root/tracegen/setup.done ] && [ -f /root/.config/post_train_eval/dune.env ] && echo setup-ok;
            [ -f $T/models/Qwen4-35B-A3B/REVISION ] && echo weights-ok;
            pgrep -f 'ops/setup_pod[.]sh' > /dev/null && echo setup-running;
            pgrep -f '^bash $P/ops/serve_pod[.]sh' > /dev/null && echo serve-ok;
            pgrep -f 'ops/driver[.]py' > /dev/null && echo driver-ok;
            pgrep -f '^/root/tracegen/client/.venv/bin/python /root/tracegen/client/.venv/bin/harbor (run|job)' > /dev/null && echo harbor-alive;
            n=0; for q in \$(seq 8401 8408); do curl -sf -m 5 http://127.0.0.1:\$q/health > /dev/null && n=\$((n+1)); done; echo engines-\$n;
            [ -f $R/stop ] && echo run-stopped; [ -f /root/tracegen/serve.stop ] && echo serve-stopped;
            h=\$(hostname); n=0; for c in $R/claims/*; do [ -f \$c/done ] && continue; grep -qs \"^\$h \" \$c/owner && n=\$((n+1)); done; echo unfinished-\$n;
            cat $R/deadline_epoch 2>/dev/null")
        if ! grep -q setup-ok <<< "$st"; then
            if grep -q setup-running <<< "$st"; then say "$p: setup still running"; continue; fi
            say "$p: fresh pod, pushing secrets and starting setup (log: $T/logs/setup_pod_<node>.log)"
            bash "$REPO/cluster/push_secrets.sh" "$p" >> "$LOG" 2>&1
            kx "$p" "mkdir -p $T/logs; setsid -f bash $P/ops/setup_pod.sh > $T/logs/setup_pod_\$(hostname).log 2>&1 < /dev/null"
            continue
        fi
        dl=$(grep -E '^[0-9]+$' <<< "$st" | tail -1)
        if grep -q serve-ok <<< "$st" && ! grep -q driver-ok <<< "$st" && ! grep -q harbor-alive <<< "$st" \
            && grep -q unfinished-0 <<< "$st" && { grep -q run-stopped <<< "$st" || { [ -n "$dl" ] && [ "$(date +%s)" -gt "$dl" ]; }; }; then
            say "$p: run over on this pod; stopping the engines (serve.stop)"
            kx "$p" "touch /root/tracegen/serve.stop"
            continue
        fi
        if ! grep -q serve-ok <<< "$st"; then
            grep -q serve-stopped <<< "$st" && continue   # stopped on purpose: never restarted
            if ! grep -q weights-ok <<< "$st"; then say "$p: no weights yet ($T/models/Qwen4-35B-A3B/REVISION)"; continue; fi
            say "$p: starting serve_pod.sh"
            kx "$p" "mkdir -p $T/logs; setsid -f bash $P/ops/serve_pod.sh >> $T/logs/serve_\$(hostname).log 2>&1 < /dev/null"
            continue
        fi
        if [ "$DRIVERS" = 1 ] && ! grep -q driver-ok <<< "$st" && grep -q engines-8 <<< "$st" && ! grep -q run-stopped <<< "$st"; then
            if [ -n "$dl" ] && [ "$(date +%s)" -gt "$dl" ] && grep -q unfinished-0 <<< "$st"; then
                continue
            fi
            adopt=""; [ $adopted = 0 ] && [ -n "$orphans" ] && { adopt="$orphans"; adopted=1; }
            say "$p: starting driver (ADOPT=$adopt)"
            kx "$p" "mkdir -p $R/logs; cd /root/tracegen; RUN=$RUN DEADLINE=\$(cat $R/deadline_epoch 2>/dev/null || echo inf) ADOPT=$adopt setsid -f /root/tracegen/client/.venv/bin/python $P/ops/driver.py >> $R/logs/driver_\$(hostname).log 2>&1 < /dev/null"
        fi
    done
    say "pods: $(echo $ps_) hosts:$hosts orphans: ${orphans:-none}"
    [ "$ONCE" = 1 ] && break
    sleep 300
done
[ -f "$REPO/.watch.stop" ] && say ".watch.stop: exiting"
