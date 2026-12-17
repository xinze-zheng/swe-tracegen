"""Progress of a trace-generation run (any pod, client venv or system python):
  python3 ops/status.py <run>
Shards claimed/done per stage, oracle pass rate, rollouts finished, resolved share, how rollouts ended (exception or
the agent's exit status), tokens, and per-host live rollouts."""
import collections
import json
import pathlib
import sys
import time

import tgconfig

T = tgconfig.root()
if len(sys.argv) < 2:
    sys.exit("usage: status.py <run>")
RUN = T / "runs" / sys.argv[1]
claims = {c.name: c for c in (RUN / "claims").iterdir()} if (RUN / "claims").exists() else {}
owner = lambda c: ((c / "owner").read_text().split() or ["?"])[0] if (c / "owner").exists() else "?"
st = collections.Counter()
for n, c in claims.items():
    st[(n.split(".")[1], "done" if (c / "done").exists() else "running")] += 1
print(time.strftime("%F %T UTC", time.gmtime()), RUN.name)
print("shards:", dict(sorted(st.items())))

oracle_tasks = oracle_ok = 0
for n, c in claims.items():
    if n.endswith(".oracle") and (c / "done").exists():
        d = json.loads((c / "done").read_text())
        oracle_tasks += d.get("trials", 0)
        oracle_ok += d.get("oracle_ok", 0)
if oracle_tasks:
    print(f"oracle: {oracle_ok}/{oracle_tasks} tasks pass ({100 * oracle_ok / oracle_tasks:.1f}%)")

ends, live, tok_in, tok_out, n, resolved = collections.Counter(), collections.Counter(), 0, 0, 0, 0
per_task = collections.defaultdict(list)
for n_, c in claims.items():
    if not n_.endswith(".gen"):
        continue
    job = RUN / "jobs" / n_
    started = len(list(job.glob("*__*/"))) if job.exists() else 0
    done = 0
    for r in job.glob("*/result.json"):
        try:
            d = json.loads(r.read_text())
        except Exception:
            continue
        done += 1
        rw = (((d.get("verifier_result") or {}).get("rewards")) or {}).get("reward") or 0
        e = (d.get("exception_info") or {}).get("exception_type")
        if not e:
            t = r.parent / "agent" / "mini-swe-agent.trajectory.json"
            try:
                e = json.loads(t.read_text()).get("info", {}).get("exit_status") or "no exit status"
            except Exception:
                e = "no trajectory"
        ends[e] += 1
        resolved += rw >= 1
        per_task[d.get("task_name")].append(rw >= 1)
        ar = d.get("agent_result") or {}
        tok_in += ar.get("n_input_tokens") or 0
        tok_out += ar.get("n_output_tokens") or 0
    if not (c / "done").exists():
        live[owner(c)] += max(started - done, 0)
    n += done
print(f"rollouts finished: {n}, resolved {resolved} ({100 * resolved / max(n, 1):.1f}%), tasks with >=1 resolved: "
      f"{sum(any(v) for v in per_task.values())}/{len(per_task)}")
print("ended:", ", ".join(f"{k} {v}" for k, v in ends.most_common()))
print(f"tokens: output {tok_out / 1e6:.1f}M, input {tok_in / 1e9:.2f}B (per rollout output {tok_out / max(n, 1) / 1e3:.1f}K)")
print("live rollouts by host:", dict(live))
