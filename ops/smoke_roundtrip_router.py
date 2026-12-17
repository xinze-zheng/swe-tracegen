"""Strict thinking-history and prefix-cache checks through this pod's vllm-router (client venv python):
  /root/tracegen/client/.venv/bin/python smoke_roundtrip_router.py --port 8400 --engines 8401-8408
Every request carries one X-Session-ID (sticky routing: all land on one engine); prefix-cache counters are summed over
the engines.

A. Through mini-swe-agent 2.4.6's LitellmModel (built as mini_swe_agent_host.py does): a prompt that needs some thought
   must come back with non-empty reasoning, mini-swe-agent must send it back, and the next prompt must be longer with
   the reasoning kept than with it removed (same tool replies). The old gate (growth >= completion) passed even with no
   reasoning because the tool replies alone add tokens.
C. Format-error path: mini-swe-agent appends a user message (format_error_template) after a failed turn. The earlier
   assistant turn's reasoning must still be in the next prompt (kept vs removed, with that user message last).
B. Prefix cache: the same ~6K-token prompt twice; the second must hit (hybrid model, KV block 1088 tokens, so short
   prompts never hit).
"""
import argparse
import copy
import json
import re
import urllib.request
from pathlib import Path

import minisweagent
import yaml
from minisweagent.models import get_model
from minisweagent.utils.serialize import recursive_merge

ap = argparse.ArgumentParser()
ap.add_argument("--port", type=int, default=8450)
ap.add_argument("--effort", default="high")
ap.add_argument("--engines", default="", help="engine ports for /metrics, e.g. 8401-8408 (default: --port)")
args = ap.parse_args()
base_url = f"http://127.0.0.1:{args.port}"
cfg = yaml.safe_load((Path(minisweagent.__file__).parent / "config" / "benchmarks" / "swebench.yaml").read_text())


def make_model(max_tokens):
    mc = (cfg.get("model") or {}) | {"model_name": "hosted_vllm/qwen4-35b-a3b", "model_class": "litellm",
                                     "cost_tracking": "ignore_errors"}
    mc["model_kwargs"] = recursive_merge(
        mc.get("model_kwargs") or {},
        {"temperature": 1.0, "top_p": 0.95, "max_tokens": max_tokens,
         "extra_body": {"top_k": 20, "min_p": 0.0,
                        "chat_template_kwargs": {"preserve_thinking": True, "reasoning_effort": args.effort}}},
        {"api_base": f"{base_url}/v1", "api_key": "unused", "timeout": 1800,
         "extra_headers": {"X-Session-ID": "smoke-roundtrip-router"}},
    )
    return get_model(config=mc)


def reasoning_of(msg):
    return msg.get("reasoning_content") or msg.get("reasoning") or ""


model, probe = make_model(8192), make_model(1)
messages = [
    {"role": "system", "content": cfg["agent"]["system_template"]},
    {"role": "user", "content": "tests/test_dates.py::test_week_number fails: for 2027-01-01 the function returns 53 "
                                "but the test expects 52, while the ISO week is 53 (2026-12-28..2027-01-03). "
                                "Before running anything, reason carefully about which of the two is right and why, "
                                "then run one command to look at src/dates.py."},
]
ok = True
for attempt in range(3):
    m1 = model.query(messages)
    raw = m1["extra"]["response"]["choices"][0]["message"]
    print(f"A{attempt}. raw vLLM message keys {sorted(k for k, v in raw.items() if v)}; raw reasoning "
          f"{len(reasoning_of(raw))} chars; mini-swe-agent message keys {sorted(k for k in m1 if k != 'extra')}; "
          f"reasoning {len(reasoning_of(m1))} chars; provider_specific_fields "
          f"{json.dumps(m1.get('provider_specific_fields'))[:200]}")
    if reasoning_of(m1) and m1.get("tool_calls"):
        break
else:
    print("A. FAIL: no reply with both reasoning and a tool call in 3 tries")
    raise SystemExit(1)
sent = model._prepare_messages_for_api(messages + [m1])[-1]
print(f"A. sent back with keys {sorted(sent)}; reasoning chars sent {len(reasoning_of(sent))}")
tool = [{"role": "tool", "tool_call_id": c["id"], "content": "<returncode>0</returncode>\n<output>\ndef week(d):\n    "
         "return d.isocalendar()[1]\n</output>"} for c in m1["tool_calls"]]
dropped = copy.deepcopy(m1)
for k in ("reasoning_content", "reasoning", "thinking_blocks"):
    dropped.pop(k, None)
def prompt_tokens(msgs):  # the exact request mini-swe-agent would send, 1 output token, no action parsing
    return probe._query(probe._prepare_messages_for_api(msgs)).usage.prompt_tokens


p_kept = prompt_tokens(messages + [m1] + tool)
p_drop = prompt_tokens(messages + [dropped] + tool)
u1 = m1["extra"]["response"]["usage"]
diff = p_kept - p_drop
ok_a = diff > 0 and diff >= 0.5 * len(reasoning_of(m1)) / 6  # >= half of a ~6 chars/token estimate
print(f"A. next prompt {p_kept} tokens with reasoning kept, {p_drop} with it removed (diff {diff}; first completion "
      f"{u1['completion_tokens']}, reasoning {len(reasoning_of(m1))} chars): {'PASS' if ok_a else 'FAIL'}")
ok &= ok_a

user_err = {"role": "user", "content": cfg["model"]["format_error_template"].split("{%- else -%}")[1]
            .split("{%- endif %}")[0].replace("{{error}}", "No tool calls found in the response.").strip()}
c_kept = prompt_tokens(messages + [m1] + tool + [user_err])
c_drop = prompt_tokens(messages + [dropped] + tool + [user_err])
ok_c = c_kept - c_drop > 0 and c_kept - c_drop >= 0.5 * len(reasoning_of(m1)) / 6
print(f"C. with a format-error user message last: {c_kept} tokens kept, {c_drop} removed (diff {c_kept - c_drop}): "
      f"{'PASS' if ok_c else 'FAIL'}")
ok &= ok_c

if args.engines:
    lo, hi = (int(x) for x in args.engines.split("-"))
    metric_urls = [f"http://127.0.0.1:{p}/metrics" for p in range(lo, hi + 1)]
else:
    metric_urls = [f"{base_url}/metrics"]


def metric(name):
    total = 0.0
    for u in metric_urls:
        txt = urllib.request.urlopen(u, timeout=60).read().decode()
        total += sum(float(m) for m in re.findall(rf"^vllm:{name}\{{[^}}]*\}} ([0-9.e+]+)$", txt, re.M))
    return total


filler = "\n".join(f"line {i}: def helper_{i}(x):\n    return (x * {i}) % 97" for i in range(400))
long_msgs = [{"role": "system", "content": "You review code."},
             {"role": "user", "content": filler + "\n\nWhich helper returns 0 for x=97? Answer in one word."}]
hits = []
for _ in range(2):
    h0 = metric("prefix_cache_hits_total")
    n = prompt_tokens(long_msgs)
    hits.append((n, metric("prefix_cache_hits_total") - h0))
ok_b = hits[1][1] >= 0.5 * hits[1][0]
print(f"B. prefix cache: prompt {hits[0][0]} tokens, hits first {hits[0][1]:.0f}, second {hits[1][1]:.0f}: "
      f"{'PASS' if ok_b else 'FAIL'}")
ok &= ok_b
raise SystemExit(0 if ok else 1)
