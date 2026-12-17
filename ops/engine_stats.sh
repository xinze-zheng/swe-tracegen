#!/usr/bin/env bash
# This pod's 8 engines: running / waiting requests, KV cache use, and generated + prompt tokens per second over a
# SAMPLE-second window (from the vllm:*_tokens_total counters), plus prefix-cache hit share in the window.
SAMPLE="${SAMPLE:-30}"
snap() { for p in $(seq 8401 8408); do curl -s -m 5 "http://127.0.0.1:$p/metrics" | awk -v p=$p '
    /^vllm:num_requests_running[{ ]/ {r += $NF} /^vllm:num_requests_waiting[{ ]/ {w += $NF}
    /^vllm:kv_cache_usage_perc[{ ]/ {kv = $NF} /^vllm:generation_tokens_total[{ ]/ {g += $NF}
    /^vllm:prompt_tokens_total[{ ]/ {pt += $NF} /^vllm:prefix_cache_hits_total[{ ]/ {h += $NF}
    /^vllm:prefix_cache_queries_total[{ ]/ {q += $NF}
    END {printf "%s %d %d %.3f %.0f %.0f %.0f %.0f\n", p, r, w, kv, g, pt, h, q}'; done; }
a="$(snap)"; sleep "$SAMPLE"; b="$(snap)"
paste <(echo "$a") <(echo "$b") | awk -v s="$SAMPLE" -v host="$(hostname)" '
    # a: $1 port $2 running $3 waiting $4 kv $5 gen $6 prompt $7 hits $8 queries; b: the same in $9..$16
    {gen = ($13 - $5) / s; pr = ($14 - $6) / s; hit = ($16 - $8) > 0 ? ($15 - $7) / ($16 - $8) : 0
     printf "%s port %s running %3d waiting %3d kv %5.1f%% gen %6.0f tok/s prompt %7.0f tok/s cache-hit %4.0f%%\n",
            host, $1, $10, $11, 100 * $12, gen, pr, 100 * hit
     R += $10; W += $11; G += gen; P += pr}
    END {printf "%s total running %d waiting %d gen %.0f tok/s prompt %.0f tok/s\n", host, R, W, G, P}'
