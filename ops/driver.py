"""Trace-generation driver, one per pod (client venv). Shards of SWE-rebench tasks go through two Harbor jobs:
  1. <shard>.oracle: Harbor's oracle agent (gold patch + verifier) on every task, sandbox only. It is the per-task
     infrastructure check before any rollout: a task whose gold patch does not score 1 on Dune is not generated.
  2. <shard>.gen: mini-swe-agent (tracegen_agent:TracegenAgent) against this pod's vllm-router, N_ATTEMPTS rollouts of
     every oracle-passing task.
After each job its infrastructure errors (sandbox, model server) are copied to <job>.failed/ and rerun once with
`harbor job resume -f <types>`; model outcomes (timeouts, full context, the agent's own exits) stay.
Claims are directories under <run>/claims (mkdir is atomic on the NFS share), owned by a hostname; a restarted driver
resumes its own unfinished jobs (and those of the hosts in ADOPT); a job whose Harbor process is still alive (driver
restarted on a live pod) is attached to, not resumed (a resume would delete its running trials). New gen claims stop at DEADLINE (epoch seconds) or
when <run>/stop exists; running jobs finish. Concurrency: the
next gen job starts while this pod's live rollouts are below TARGET_LIVE (so live stays in [TARGET_LIVE, TARGET_LIVE +
one job)); oracle jobs run ahead by LOOKAHEAD shards. <run>/max_shard, <run>/target_live and <run>/lookahead override
MAX_SHARD, TARGET_LIVE and LOOKAHEAD while the driver runs, <run>/deadline_epoch overrides DEADLINE,
<run>/build_timeout_mult the image-build timeout multiplier of new jobs.
  RUN=<run> DEADLINE=<epoch> /root/tracegen/client/.venv/bin/python ops/driver.py   (TRACEGEN_ROOT from env or config.env)
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import shutil
import socket
import subprocess
import sys
import time

import tgconfig  # noqa: E402  (ops/ is on sys.path: this script's folder)

T = tgconfig.root()
if not os.environ.get("RUN"):
    sys.exit("set RUN=<run name> (the folder under $TRACEGEN_ROOT/runs)")
RUN = T / "runs" / os.environ["RUN"]
JOBS, CLAIMS, CONFIGS, LOGS = RUN / "jobs", RUN / "claims", RUN / "configs", RUN / "logs"
# A run's shard folder: env SHARDS, else <run>/shards_dir (one line, a path). The driver writes oracle_ok.txt into
# each shard folder, so every run needs its own copy of the shards.
if not (os.environ.get("SHARDS") or (RUN / "shards_dir").exists()):
    sys.exit(f"run {RUN.name}: write the shard folder to {RUN}/shards_dir (or set SHARDS)")
SHARDS = pathlib.Path(os.environ.get("SHARDS") or (RUN / "shards_dir").read_text().strip())
HOST = socket.gethostname()
ADOPT = [h for h in os.environ.get("ADOPT", "").split(",") if h]
DEADLINE = float(os.environ.get("DEADLINE", "inf"))
TARGET_LIVE = int(os.environ.get("TARGET_LIVE", "100"))   # a new gen job starts while live rollouts are below this
N_ATTEMPTS = int(os.environ.get("N_ATTEMPTS", "4"))
LOOKAHEAD = int(os.environ.get("LOOKAHEAD", "3"))         # oracle-done shards waiting for generation, per pod
MAX_SHARD = int(os.environ.get("MAX_SHARD", "1000000"))   # pilot: only shards below this index


def knob(name: str, default: int) -> int:
    """<run>/<name> overrides a setting while the driver runs (max_shard, target_live)."""
    try:
        return int((RUN / name).read_text().split()[0])
    except (FileNotFoundError, IndexError, ValueError):
        return default
ROUTER = os.environ.get("ROUTER", "http://127.0.0.1:8400/v1")
AGENT_TIMEOUT_MULT = float(os.environ.get("AGENT_TIMEOUT_MULT", "4"))  # task agent limit 3000 s -> 12000 s
BUILD_TIMEOUT_MULT = int(os.environ.get("BUILD_TIMEOUT_MULT", "3"))  # Dune pulls each task image from Docker Hub
# (anonymous: 100 pulls/h per IP), so builds come in bursts and queued sandboxes can wait long
SANDBOX_MEMORY_MB = int(os.environ.get("SANDBOX_MEMORY_MB", "16384"))  # Dune's per-sandbox maximum (tasks ask 24 GB)
HARNESS = tgconfig.REPO / "harness"
CLIENT = pathlib.Path("/root/tracegen/client/.venv/bin")
INFRA = ["DaytonaError", "DaytonaInternalServerError", "DaytonaProcessNotFoundError", "DaytonaTimeoutError",
         "DownloadVerifierDirError", "ServiceUnavailableError", "APIConnectionError", "TimeoutError",
         "InternalServerError", "EnvironmentStartTimeoutError", "RuntimeError",
         "SandboxBuildFailedError"]   # Dune: "The snapshot failed because of an internal error. Retry it."
MODEL_KWARGS = {   # Qwen4 card, thinking mode: temperature 1.0, top_p 0.95, top_k 20; no max_tokens (256K context cap).
    # preserve_thinking is the template default, sent explicitly anyway (past reasoning must stay in every prompt);
    # reasoning_effort "high" is the default too.
    "temperature": 1.0, "top_p": 0.95, "presence_penalty": 0.0,
    "extra_body": {"top_k": 20, "min_p": 0.0, "repetition_penalty": 1.0,
                   "chat_template_kwargs": {"preserve_thinking": True, "reasoning_effort": "high"}},
}


def log(msg: str) -> None:
    print(f"{time.strftime('%F %T', time.gmtime())} {HOST} {msg}", flush=True)


def shards() -> list[str]:
    return sorted(p.name for p in SHARDS.glob("s[0-9][0-9][0-9][0-9]") if (p / ".complete").exists()
                  and int(p.name[1:]) < knob("max_shard", MAX_SHARD))


def claim(name: str) -> bool:
    d = CLAIMS / name
    try:
        d.mkdir()
    except FileExistsError:
        return False
    (d / "owner").write_text(f"{HOST} {time.time():.0f}\n")
    return True


def owner(name: str) -> str | None:
    try:
        return (CLAIMS / name / "owner").read_text().split()[0]
    except (FileNotFoundError, IndexError):
        return None


def is_done(name: str) -> bool:
    return (CLAIMS / name / "done").exists()


def mark_done(name: str, info: dict) -> None:
    (CLAIMS / name / "done").write_text(json.dumps(info) + "\n")


def results(job: pathlib.Path) -> list[dict]:
    out = []
    for r in job.glob("*/result.json"):
        try:
            out.append(json.loads(r.read_text()))
        except Exception:
            pass
    return out


def reward(d: dict) -> float:
    return float((((d.get("verifier_result") or {}).get("rewards")) or {}).get("reward") or 0)


def exc(d: dict) -> str | None:
    return (d.get("exception_info") or {}).get("exception_type")


def write_config(name: str, kind: str, shard: str, task_names: list[str] | None) -> pathlib.Path:
    if kind == "oracle":
        agents = [{"name": "oracle"}]
        # Dune pulls each new task image from Docker Hub (anonymous limit ~100 pulls/h per IP): requesting many builds
        # at once burns the allowance and the rest fail (BUILD_FAILED "internal error"), so oracle jobs (the first
        # builders of each image) request only a few at a time.
        n_attempts, n_conc = 1, knob("oracle_concurrency", 50)
    else:
        kwargs = {"api_base": ROUTER, "config": "swebench.yaml", "model_class": "litellm",
                  "model_kwargs": MODEL_KWARGS, "keep_empty_reasoning": False}
        agents = [{"import_path": "tracegen_agent:TracegenAgent", "model_name": "hosted_vllm/qwen4-35b-a3b",
                   "kwargs": kwargs}]
        n_attempts, n_conc = N_ATTEMPTS, N_ATTEMPTS * len(task_names or [])
    ds = {"path": str(SHARDS / shard / "tasks")}
    if task_names is not None:
        ds["task_names"] = task_names
    cfg = {"job_name": name, "jobs_dir": str(JOBS), "n_attempts": n_attempts, "n_concurrent_trials": max(n_conc, 1),
           "agent_timeout_multiplier": AGENT_TIMEOUT_MULT,
           "environment_build_timeout_multiplier": knob("build_timeout_mult", BUILD_TIMEOUT_MULT), "quiet": True, "retry": {"max_retries": 0},
           "environment": {"type": "daytona", "override_memory_mb": SANDBOX_MEMORY_MB},
           "agents": agents, "datasets": [ds]}
    path = CONFIGS / f"{name}.json"
    path.write_text(json.dumps(cfg, indent=1))
    return path


def env() -> dict:
    e = dict(os.environ)
    for line in open("/root/.config/post_train_eval/dune.env"):
        if line.startswith("export ") and "=" in line:
            k, v = line[len("export "):].strip().split("=", 1)
            e[k] = v
    e["PYTHONPATH"] = str(HARNESS)
    e.update(MSWEA_CONFIGURED="true", MSWEA_SILENT_STARTUP="1", HARBOR_TELEMETRY="0")
    return e


def live_harbor_pid(name: str) -> int | None:
    """pid of a Harbor process still working on job <name> (started by an earlier driver), if any."""
    keys = (f"configs/{name}.json", f"jobs/{name}")
    for p in pathlib.Path("/proc").iterdir():
        if not p.name.isdigit():
            continue
        try:
            argv = (p / "cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        args = [a.decode(errors="replace") for a in argv]
        if any(a.endswith("/harbor") for a in args[:3]) and any(k in a for a in args for k in keys):
            return int(p.name)
    return None


class Attached:
    """A Harbor process this driver did not start: poll() is None while it runs, like Popen."""

    def __init__(self, pid: int):
        self.pid = pid

    def poll(self):
        """Exited when the pid is gone or a zombie: orphans reparent to the pod's PID 1, which never reaps them."""
        try:
            state = pathlib.Path(f"/proc/{self.pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
        except (OSError, IndexError):
            return 0
        return 0 if state in ("Z", "X") else None


class Job:
    def __init__(self, name: str, kind: str, shard: str):
        self.name, self.kind, self.shard = name, kind, shard
        self.dir = JOBS / name
        self.stage = "run"   # run -> rerun -> finished
        self.proc: subprocess.Popen | Attached | None = None

    def start(self, resume: bool = False) -> None:
        logf = open(LOGS / f"{self.name}.log", "a")
        if resume or self.dir.exists():
            cmd = [str(CLIENT / "harbor"), "job", "resume", "-p", str(self.dir)]
        else:
            names = None
            if self.kind == "gen":
                ok = SHARDS / self.shard / "oracle_ok.txt"
                names = ok.read_text().split() if ok.exists() else (SHARDS / self.shard / "tasks.txt").read_text().split()
                (CONFIGS / f"{self.name}.tasks").write_text("\n".join(names) + "\n")
            cmd = [str(CLIENT / "harbor"), "run", "-c", str(write_config(self.name, self.kind, self.shard, names))]
            if self.kind == "gen":   # which harness code this job ran (it is imported once, at job start)
                (CONFIGS / f"{self.name}.harness").write_text("".join(
                    f"{hashlib.md5(p.read_bytes()).hexdigest()}  {p.name}\n" for p in sorted(HARNESS.glob("*.py"))))
        log(f"{self.name}: {' '.join(cmd[1:3])}")
        self.proc = subprocess.Popen(cmd, stdout=logf, stderr=subprocess.STDOUT, env=env(), cwd="/root/tracegen")

    def infra_rerun(self) -> None:
        # Build failures / build-queue timeouts are rerun only with the knob rerun_build_failures=1: on Dune each rerun
        # is another Docker Hub pull, and mass reruns flooded the build queue (10:00-11:30 UTC Dec 12).
        types = [t for t in INFRA if knob("rerun_build_failures", 0) == 1
                 or t not in ("SandboxBuildFailedError", "EnvironmentStartTimeoutError")]
        failed = [r.parent for r in self.dir.glob("*/result.json") if exc(json.loads(r.read_text())) in types]
        keep = JOBS / f"{self.name}.failed"
        for t in failed:
            shutil.copytree(t, keep / t.name, dirs_exist_ok=True)
        log(f"{self.name}: {len(failed)} infrastructure errors, rerunning")
        if failed:
            cmd = [str(CLIENT / "harbor"), "job", "resume", "-p", str(self.dir)]
            for x in types:
                cmd += ["-f", x]
            self.proc = subprocess.Popen(cmd, stdout=open(LOGS / f"{self.name}.log", "a"),
                                         stderr=subprocess.STDOUT, env=env(), cwd="/root/tracegen")
        else:
            self.proc = None

    def poll(self) -> bool:
        """Advance; True when finished."""
        if self.proc is not None and self.proc.poll() is None:
            return False
        if self.stage == "run":
            # Rerun a gen job's failures only once its shard's oracle job is done: the oracle has then built the task
            # images. Concurrent first builds of one image (the oracle plus 4 rollouts) fail on Dune with
            # SandboxBuildFailedError ("snapshot failed because of an internal error").
            if self.kind == "gen" and not is_done(f"{self.shard}.oracle"):
                return False
            self.stage = "rerun"
            self.infra_rerun()
            return False
        res = results(self.dir)
        info = {"host": HOST, "time": time.time(), "trials": len(res),
                "errors": {}, "reward1": sum(reward(d) >= 1 for d in res)}
        for d in res:
            if exc(d):
                info["errors"][exc(d)] = info["errors"].get(exc(d), 0) + 1
        if self.kind == "oracle":
            # Harbor's task_name may carry the task.toml prefix (ibragim-badertdinov/<id>); the gen job's task_names
            # filter takes folder names (= <id>), so keep the part after the last "/" and check it against the shard.
            known = set((SHARDS / self.shard / "tasks.txt").read_text().split())
            ok = sorted({d["task_name"].split("/")[-1] for d in res if reward(d) >= 1 and not exc(d)})
            unknown = [t for t in ok if t not in known]
            if unknown:
                raise RuntimeError(f"{self.name}: oracle task names not in the shard: {unknown[:3]}")
            (SHARDS / self.shard / "oracle_ok.part").write_text("\n".join(ok) + "\n")
            os.replace(SHARDS / self.shard / "oracle_ok.part", SHARDS / self.shard / "oracle_ok.txt")
            info["oracle_ok"] = len(ok)
        mark_done(self.name, info)
        log(f"{self.name}: done {json.dumps(info)}")
        return True

    def live(self) -> int:
        """Rollouts requested and not finished (a gen job requests all of its trials at once; in parallel mode many
        of them wait for their image build)."""
        if self.kind != "gen":
            return 0
        try:
            n = len((CONFIGS / f"{self.name}.tasks").read_text().split()) * N_ATTEMPTS
        except FileNotFoundError:
            n = len((SHARDS / self.shard / "oracle_ok.txt").read_text().split()) * N_ATTEMPTS
        return max(n - len(list(self.dir.glob("*/result.json"))), 0)


def main() -> None:
    for d in (JOBS, CLAIMS, CONFIGS, LOGS):
        d.mkdir(parents=True, exist_ok=True)
    jobs: list[Job] = []
    # Resume this host's (and adopted hosts') unfinished jobs.
    for c in sorted(CLAIMS.iterdir()):
        if not is_done(c.name) and owner(c.name) in [HOST, *ADOPT]:
            shard, kind = c.name.split(".")
            if owner(c.name) != HOST:
                (c / "owner").write_text(f"{HOST} {time.time():.0f} adopted\n")
            j = Job(c.name, kind, shard)
            pid = live_harbor_pid(c.name)
            if pid:   # still running from an earlier driver: watch it, never resume over it
                log(f"{c.name}: attaching to running Harbor pid {pid}")
                j.proc = Attached(pid)
            else:
                j.start(resume=(JOBS / c.name).exists())
            jobs.append(j)
    while True:
        jobs = [j for j in jobs if not j.poll()]
        stop = (RUN / "stop").exists()
        open_gen = time.time() < knob("deadline_epoch", DEADLINE) and not stop
        if (RUN / "stop_now").exists():
            log("stop_now: exiting without waiting (jobs keep running until killed)")
            return
        # gen_after_oracle=1 (default; restored 09:55 UTC Dec 12): a shard's rollouts wait for its whole oracle job,
        # which has then built every task image. 0 (09:10-09:55): rollouts started with the oracle job, but concurrent
        # first builds of one image fail on Dune (SandboxBuildFailedError on ~45% of those rollouts).
        strict = knob("gen_after_oracle", 1) == 1
        mine_ready = [s for s in shards() if owner(f"{s}.oracle") == HOST and (is_done(f"{s}.oracle") or not strict)
                      and not (CLAIMS / f"{s}.gen").exists()]
        # Generation: start the next shard while within TARGET_LIVE.
        if open_gen:
            for s in mine_ready:
                ok = SHARDS / s / "oracle_ok.txt"
                n = len((ok if ok.exists() else SHARDS / s / "tasks.txt").read_text().split())
                if sum(j.live() for j in jobs) >= knob("target_live", TARGET_LIVE):
                    break
                if n and claim(f"{s}.gen"):
                    j = Job(f"{s}.gen", "gen", s)
                    j.start()
                    jobs.append(j)
                elif not n and claim(f"{s}.gen"):
                    mark_done(f"{s}.gen", {"host": HOST, "skipped": "no oracle-passing task"})
        # Oracle look-ahead.
        running_oracle = [j for j in jobs if j.kind == "oracle"]
        waiting = len(mine_ready) + len(running_oracle)
        if open_gen and waiting < knob("lookahead", LOOKAHEAD):
            for s in shards():
                if not (CLAIMS / f"{s}.oracle").exists() and claim(f"{s}.oracle"):
                    j = Job(f"{s}.oracle", "oracle", s)
                    j.start()
                    jobs.append(j)
                    break
        if not jobs and not open_gen:
            log("no running jobs and no new claims (deadline or stop): exiting")
            return
        time.sleep(30)   # with every shard claimed the driver idles (max_shard may be raised) until deadline/stop


if __name__ == "__main__":
    sys.exit(main())
