#!/usr/bin/env bash
# Router stickiness check on one pod, under concurrency: 8 sessions at once, each sending 3 sequential requests of
# ~200 output tokens with its own X-Session-ID. Sticky + load-balanced means every engine's count of finished requests
# grows by a multiple of 3 (a session never splits) and the sessions spread over the engines. Round 2 repeats the same
# session ids: each engine must grow by exactly what it grew by in round 1 (same session -> same engine).
set -uo pipefail
BASE=8400 N=8 TAG="$$"
count() { for g in $(seq 1 $N); do curl -s "http://127.0.0.1:$((BASE + g))/metrics" |
    awk '/^vllm:request_success_total[{ ]/ {s += $NF} END {printf "%d ", s + 0}'; done; echo; }
session() {   # $1 session id: 3 sequential requests
    for i in 1 2 3; do
        curl -s -o /dev/null -w '%{http_code} ' "http://127.0.0.1:$BASE/v1/chat/completions" \
            -H 'Content-Type: application/json' -H "X-Session-ID: $1" \
            -d '{"model":"qwen4-35b-a3b","messages":[{"role":"user","content":"Write a 150-word note about rivers."}],"max_tokens":200,"chat_template_kwargs":{"reasoning_effort":"off"}}'
    done
}
round() {
    local before after d=()
    before=($(count))
    for s in $(seq 1 8); do session "probe-$TAG-$s" & done; wait; echo
    after=($(count))
    for g in $(seq 0 $((N - 1))); do d+=($((after[g] - before[g]))); done
    echo "${d[*]}"
}
r1=$(round | tail -1); r2=$(round | tail -1)
echo "round 1 per-engine finished requests: $r1"
echo "round 2 per-engine finished requests: $r2"
ok=1
for x in $r1; do [ $((x % 3)) = 0 ] || ok=0; done
[ "$r1" = "$r2" ] || ok=0
spread=$(for x in $r1; do [ "$x" -gt 0 ] && echo; done | wc -l)
echo "sessions never split and repeat on the same engine: $([ $ok = 1 ] && echo PASS || echo FAIL); engines used: $spread of $N"
