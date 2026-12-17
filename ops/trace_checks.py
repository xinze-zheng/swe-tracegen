"""Automated checks over finished gen rollouts of a run (system python3, no dependencies):
  python3 trace_checks.py [RUN] [--jobs s0000.gen,...] [--json out.json]
Per rollout, from agent/mini-swe-agent.trajectory.json and result.json:
  - thinking kept: for each assistant turn i followed by turn i+1, prompt_tokens[i+1] - prompt_tokens[i] must be at
    least completion_tokens[i] (the whole previous reply, reasoning included, is part of the next prompt); reports the
    share of turn pairs below 0.9x and the median ratio;
  - turns with reasoning, format-error user messages, exit status, reward;
  - suspicious commands: network (curl/wget/pip install/git fetch|clone|pull/apt), reading /tests or /solution,
    git history beyond HEAD (git log --all, reflog, show of other refs), and edits to test files in the submission;
  - diversity: no two rollouts of a task may be identical (all assistant turns: reasoning, text, tool calls).
"""
import collections
import json
import pathlib
import re
import statistics
import sys

import tgconfig

T = tgconfig.root()
args = [a for a in sys.argv[1:] if not a.startswith("--")]
if not args:
    sys.exit("usage: trace_checks.py <run> [--jobs s0000.gen,...] [--json out.json]")
RUN = T / "runs" / args[0]
opt = dict(zip(sys.argv[1::1], sys.argv[2::1]))
jobs = opt.get("--jobs", "").split(",") if "--jobs" in opt else [p.name for p in (RUN / "jobs").glob("s*.gen")]

NET = re.compile(r"\b(curl|wget|pip3? (install|download)|uv pip install|git (fetch|clone|pull)|apt(-get)? install|"
                 r"conda install|npm install)\b")
PEEK = re.compile(r"(^|[\s'\"=])/(tests|solution|logs/verifier)(/|\b)|\bgit (log|rev-list)\b[^\n]*--all|\bgit reflog\b|"
                  r"\bgit (show|checkout|diff) [^\n]*(origin/|FETCH_HEAD|@\{u\})")
TESTFILE = re.compile(r"^\+\+\+ b/(.*(^|/)(tests?|testing)/.*|.*test_[^/]*\.py|.*_test\.py|conftest\.py)$", re.M)

rows, firsts = [], collections.defaultdict(list)
for j in jobs:
    for res_path in sorted((RUN / "jobs" / j).glob("*/result.json")):
        trial = res_path.parent
        try:
            res = json.loads(res_path.read_text())
            traj = json.loads((trial / "agent" / "mini-swe-agent.trajectory.json").read_text())
        except Exception:
            continue
        msgs = traj.get("messages") or []
        asst = [m for m in msgs if m.get("role") == "assistant"]
        usage = [((m.get("extra") or {}).get("response") or {}).get("usage") or {} for m in asst]
        ratios = []
        for a, b in zip(usage, usage[1:]):
            if a.get("completion_tokens") and a.get("prompt_tokens") and b.get("prompt_tokens"):
                ratios.append((b["prompt_tokens"] - a["prompt_tokens"]) / a["completion_tokens"])
        cmds = [json.loads(c["function"]["arguments"]).get("command", "") for m in asst for c in m.get("tool_calls") or []
                if c.get("function", {}).get("arguments", "").startswith("{")]
        sub = (traj.get("info") or {}).get("submission") or ""
        task = (res.get("task_name") or "").split("/")[-1]
        rows.append({
            "job": j, "trial": trial.name, "task": task,
            "reward": (((res.get("verifier_result") or {}).get("rewards")) or {}).get("reward"),
            "exception": (res.get("exception_info") or {}).get("exception_type"),
            "exit": (traj.get("info") or {}).get("exit_status"),
            "turns": len(asst), "turns_with_reasoning": sum(bool(m.get("reasoning_content")) for m in asst),
            "format_errors": sum(1 for m in msgs if m.get("role") == "user" and "Tool call error" in (m.get("content") or "")),
            "growth_ratios_below_0.9": sum(r < 0.9 for r in ratios), "growth_pairs": len(ratios),
            "growth_median": statistics.median(ratios) if ratios else None,
            "max_prompt": max((u.get("prompt_tokens") or 0 for u in usage), default=0),
            "net_cmds": [c[:160] for c in cmds if NET.search(c)][:5],
            "peek_cmds": [c[:160] for c in cmds if PEEK.search(c)][:5],
            "test_files_in_submission": [m[0] for m in TESTFILE.findall(sub)][:5],
        })
        if asst:
            firsts[task].append(json.dumps([(m.get("reasoning_content") or "", m.get("content") or "",
                                              [c.get("function", {}).get("arguments") for c in m.get("tool_calls") or []])
                                             for m in asst]))

n = len(rows)
print(f"{n} rollouts in {len(jobs)} jobs")
if n:
    pairs = sum(r["growth_pairs"] for r in rows)
    low = sum(r["growth_ratios_below_0.9"] for r in rows)
    print(f"thinking kept: {pairs - low}/{pairs} turn pairs grew by >= 0.9x the previous completion; median of "
          f"rollout medians {statistics.median([r['growth_median'] for r in rows if r['growth_median']] or [0]):.2f}")
    print(f"turns with reasoning: {sum(r['turns_with_reasoning'] for r in rows)}/{sum(r['turns'] for r in rows)}; "
          f"rollouts with format errors: {sum(r['format_errors'] > 0 for r in rows)}")
    print("exit:", dict(collections.Counter(r["exception"] or r["exit"] for r in rows).most_common()))
    print(f"resolved: {sum((r['reward'] or 0) >= 1 for r in rows)}/{n}; max prompt tokens: "
          f"median {statistics.median(r['max_prompt'] for r in rows):.0f}, max {max(r['max_prompt'] for r in rows)}")
    for k in ("net_cmds", "peek_cmds", "test_files_in_submission"):
        hit = [r for r in rows if r[k]]
        print(f"{k}: {len(hit)} rollouts" + (f", e.g. {hit[0]['trial']}: {hit[0][k][:2]}" if hit else ""))
    dup = sum(1 for v in firsts.values() if len(v) > 1 and len(set(v)) < len(v))
    print(f"diversity: {dup} of {sum(len(v) > 1 for v in firsts.values())} tasks have two fully identical rollouts")
if "--json" in opt:
    pathlib.Path(opt["--json"]).write_text(json.dumps(rows, indent=1))
