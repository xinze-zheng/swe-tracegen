"""Replay check that past reasoning really was in the prompts of real rollouts (client venv, on a pod, against the
router): for sampled trajectories, rebuild the exact request of a late assistant turn from the stored messages (as
mini-swe-agent sends it: _prepare_messages_for_api), count its prompt tokens with a 1-token probe, and compare with the
prompt_tokens vLLM recorded for that turn. With past reasoning kept the count must equal the recorded one; with it
removed it must be smaller by roughly the reasoning's tokens.
  /root/tracegen/client/.venv/bin/python replay_check.py <job dir> [n]"""
import copy
import glob
import json
import random
import sys
from pathlib import Path

import minisweagent
import yaml
from minisweagent.models import get_model
from minisweagent.utils.serialize import recursive_merge

job, n = sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else 6
cfg = yaml.safe_load((Path(minisweagent.__file__).parent / "config" / "benchmarks" / "swebench.yaml").read_text())
mc = (cfg.get("model") or {}) | {"model_name": "hosted_vllm/qwen4-35b-a3b", "model_class": "litellm",
                                 "cost_tracking": "ignore_errors"}
mc["model_kwargs"] = recursive_merge(mc.get("model_kwargs") or {}, {
    "temperature": 1.0, "top_p": 0.95, "max_tokens": 1,
    "extra_body": {"top_k": 20, "chat_template_kwargs": {"preserve_thinking": True, "reasoning_effort": "high"}},
    "api_base": "http://127.0.0.1:8400/v1", "api_key": "unused", "timeout": 600,
    "extra_headers": {"X-Session-ID": "replay-check"}})
probe = get_model(config=mc)


def count(msgs):
    return probe._query(probe._prepare_messages_for_api(msgs)).usage.prompt_tokens


random.seed(0)
files = sorted(glob.glob(f"{job}/*/agent/mini-swe-agent.trajectory.json"))
random.shuffle(files)
done = 0
for f in files:
    msgs = json.load(open(f))["messages"]
    asst = [i for i, m in enumerate(msgs) if m.get("role") == "assistant"]
    if len(asst) < 4:
        continue
    k = asst[len(asst) * 2 // 3]   # a late assistant turn
    recorded = (((msgs[k].get("extra") or {}).get("response") or {}).get("usage") or {}).get("prompt_tokens")
    before = msgs[:k]
    reasoning_chars = sum(len(m.get("reasoning_content") or "") for m in before if m.get("role") == "assistant")
    if not recorded or reasoning_chars < 500:
        continue
    dropped = copy.deepcopy(before)
    for m in dropped:
        if m.get("role") == "assistant":
            for key in ("reasoning_content", "reasoning", "thinking_blocks"):
                m.pop(key, None)
            (m.get("provider_specific_fields") or {}).pop("reasoning", None)
    kept_n, drop_n = count(before), count(dropped)
    ok = kept_n == recorded and drop_n < kept_n
    print(f"{f.split('/')[-3][:40]:40s} turn {asst.index(k) + 1}/{len(asst)}: recorded {recorded}, replay kept {kept_n}, "
          f"dropped {drop_n} (past reasoning {reasoning_chars} chars): {'PASS' if ok else 'FAIL'}")
    done += 1
    if done >= n:
        break
