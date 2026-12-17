"""mini-swe-agent (host side) for trace generation on SWE-rebench V2.1 Harbor tasks with a local vLLM router.

Same agent as post_train_eval's MiniSweAgentHost (mini-swe-agent 2.4.6, swebench.yaml, tool calls, unchanged prompts and
step limit, no summarization; the reasoning of every past turn is sent back, so the Qwen4 template keeps it), plus:
  - X-Session-ID: <trial name> on every model call, so vllm-router's sticky_least_loaded policy keeps a rollout on one
    engine (its growing prefix stays in that engine's KV cache);
  - LiteLLM per-call timeout 6 h (a long reasoning turn near the 256K cap must not be cut by the client);
  - setup in the sandbox before the agent starts:
      * /testbed -> the task's workdir when the repository lives elsewhere (swebench.yaml's cwd and prompt say /testbed;
        SWE-rebench images keep the repository at e.g. /spectree);
      * the verifier's shell environment for the agent's commands (swebench.yaml runs `bash -c` with
        BASH_ENV=/root/.bashrc; the verifier runs `bash -lc "$HARBOR_TEST_CMD"`): a guarded login-shell prologue at the
        top of /root/.bashrc: /etc/profile (resets PATH, e.g. /usr/local/bin before the image's /opt/conda/bin), then
        ~/.bash_profile or ~/.profile as bash -l does (e.g. rustup's cargo env); the guard stops the recursion when
        ~/.profile sources ~/.bashrc
        and, at the end, the leading `source ...` / `conda activate ...` / `export ...` segments of the task's test
        command (tests/test.sh, read on the host). In the pilot, `python` was conda base without the repo's
        dependencies on tasks whose tests use the image's /usr/local/bin python.
Job config: agents: - import_path: tracegen_agent:TracegenAgent (the harness folder on PYTHONPATH).
"""

from __future__ import annotations

import re
import shlex
from pathlib import Path

from harbor.environments.base import BaseEnvironment
from mini_swe_agent_host import MiniSweAgentHost

LITELLM_TIMEOUT_SEC = 6 * 3600
TEST_CMD = re.compile(r"<<'HARBOR_TEST_CMD_EOF'\n(.*?)\nHARBOR_TEST_CMD_EOF", re.S)
ENV_SEGMENT = re.compile(r"(source |\. |\{ ?conda |conda |export )")


def verifier_env_setup(task_dir: Path) -> str:
    """The environment-setup prefix of the task's test command ('' if none)."""
    try:
        m = TEST_CMD.search((task_dir / "tests" / "test.sh").read_text())
    except OSError:
        return ""
    if not m:
        return ""
    out = []
    for seg in (x.strip() for x in m.group(1).split("&&")):
        if seg.startswith("cd "):
            continue
        if not ENV_SEGMENT.match(seg):
            break
        out.append(seg)
    return " && ".join(out)


class TracegenAgent(MiniSweAgentHost):
    @staticmethod
    def name() -> str:
        return "mini-swe-agent-tracegen"

    async def setup(self, environment: BaseEnvironment) -> None:
        workdir = getattr(environment.task_env_config, "workdir", None) or ""
        script = []
        if workdir and workdir.rstrip("/") != "/testbed":
            script.append(f"[ -e /testbed ] || ln -s {shlex.quote(workdir)} /testbed")
        login = ('[ -n "${TRACEGEN_LOGIN:-}" ] || { export TRACEGEN_LOGIN=1; [ -f /etc/profile ] && . /etc/profile > /dev/null 2>&1; '
                 'if [ -f ~/.bash_profile ]; then . ~/.bash_profile > /dev/null 2>&1; '
                 'elif [ -f ~/.profile ]; then . ~/.profile > /dev/null 2>&1; fi; }')
        script.append(
            "touch /root/.bashrc; grep -q TRACEGEN_LOGIN /root/.bashrc || "
            f"{{ {{ printf '%s\\n' {shlex.quote(login)}; cat /root/.bashrc; }} > /root/.bashrc.tg && "
            "cat /root/.bashrc.tg > /root/.bashrc && rm -f /root/.bashrc.tg; }"
        )
        setup = verifier_env_setup(Path(environment.environment_dir).parent)
        if setup:
            script.append(f"grep -qsxF {shlex.quote(setup)} /root/.bashrc || echo {shlex.quote(setup)} >> /root/.bashrc")
        result = await environment.exec(" ; ".join(script))
        if result.return_code != 0:
            self.logger.warning(f"tracegen setup exited {result.return_code}: {result.stdout} {result.stderr}")

    def mini_config(self) -> dict:
        config = super().mini_config()
        kwargs = config["model"]["model_kwargs"]
        kwargs["timeout"] = LITELLM_TIMEOUT_SEC
        kwargs["extra_headers"] = {**(kwargs.get("extra_headers") or {}), "X-Session-ID": self.logs_dir.parent.name}
        return config
