"""mini-swe-agent for Harbor, with the agent loop on this host and only its commands in the task's sandbox.

Harbor's own adapter (harbor.agents.installed.mini_swe_agent) installs mini-swe-agent inside the sandbox and runs it
there, so every model call leaves the sandbox and needs a model endpoint reachable from the sandbox provider's cloud.
This adapter runs the same package on this host, next to vLLM, unchanged:
  - mini-swe-agent's DefaultAgent;
  - its LitellmModel (tool calls) or LitellmTextbasedModel (text);
  - its SWE-bench config: swebench.yaml, or swebench_backticks.yaml in text mode.
Each command goes to the sandbox the way mini-swe-agent's docker environment sends it to a container: the config's
interpreter (`bash -c <command>`) in the config's cwd, with the config's env, stdout and stderr merged, and cut at the
config's timeout. It comes back as the same observation.

Changes to the config, which Harbor's own adapter makes too:
  - environment: the task's sandbox instead of a docker container (`environment_class`);
  - agent: `cost_limit` 0 (Harbor passes --cost-limit 0) and no cost tracking (a local model has no price);
  - model: the served model, its endpoint, the sampling settings, and LiteLLM's per-call timeout of 3600 s.
The mini-swe-agent trajectory is written to agent/mini-swe-agent.trajectory.json, and in ATIF to agent/trajectory.json.

Outcomes:
  - Model outcomes: the agent's own exits (Submitted, LimitsExceeded at the step limit, RepeatedFormatError) and a full
    context window. run() returns normally and Harbor grades the sandbox as the agent left it.
  - Infrastructure: a sandbox or model-server failure. run() raises it under its own type, so Harbor records that
    type and run.sh reruns the trial.

Job config: agents: - import_path: mini_swe_agent_host:MiniSweAgentHost (run.sh puts this folder on PYTHONPATH)
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import platform
import shlex
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import litellm
import minisweagent
import yaml
from minisweagent.agents.default import DefaultAgent
from minisweagent.exceptions import Submitted
from minisweagent.models import get_model
from minisweagent.utils.serialize import recursive_merge
from pydantic import BaseModel

from harbor.agents.base import BaseAgent
from harbor.agents.installed.mini_swe_agent import _message_usage, convert_and_save_trajectory
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext

BENCHMARK_CONFIGS = Path(minisweagent.__file__).parent / "config" / "benchmarks"
LITELLM_TIMEOUT_SEC = 3600  # as Harbor's adapter: LiteLLM's default of 600 s cuts long generations
EXEC_GRACE_SEC = 120  # one sandbox call may take this long beyond the command's own timeout before it counts as failed
TRAJECTORY = "mini-swe-agent.trajectory.json"
MODEL_OUTCOMES = (litellm.exceptions.ContextWindowExceededError,)  # raised out of the agent, but the model's doing


class Stopped(Exception):
    """The trial was cancelled (Harbor's agent timeout): the agent thread stops at its next model call or command."""


class SandboxEnvironmentConfig(BaseModel):
    """The `environment` section of a mini-swe-agent config: DockerEnvironmentConfig's command settings."""

    cwd: str = "/"
    env: dict[str, str] = {}
    timeout: int = 30
    interpreter: list[str] = ["bash", "-lc"]


class SandboxEnvironment:
    """A mini-swe-agent environment whose commands run in a Harbor sandbox; mirrors environments/docker.py."""

    def __init__(self, sandbox: BaseEnvironment, loop: asyncio.AbstractEventLoop, stop: threading.Event, **config):
        self.sandbox, self.loop, self.stop = sandbox, loop, stop
        self.config = SandboxEnvironmentConfig(**config)
        self.inflight: concurrent.futures.Future | None = None

    def execute(self, action: dict, cwd: str = "", *, timeout: int | None = None) -> dict[str, Any]:
        if self.stop.is_set():
            raise Stopped()
        command = action.get("command", "")
        cwd = cwd or self.config.cwd
        timeout = timeout or self.config.timeout
        # docker exec -w <cwd> -e K=V <container> <interpreter> <command>, stderr into stdout. `timeout` kills the
        # command's process group when the limit passes (exit 124, or 137 after the follow-up KILL).
        env = " ".join(f"{k}={shlex.quote(v)}" for k, v in self.config.env.items())
        script = (
            f"cd {shlex.quote(cwd)} && exec env {env} timeout -k 5 {timeout} "
            f"{shlex.join(self.config.interpreter)} {shlex.quote(command)} 2>&1"
        )
        start = time.monotonic()
        self.inflight = asyncio.run_coroutine_threadsafe(
            asyncio.wait_for(self.sandbox.exec(script), timeout + EXEC_GRACE_SEC), self.loop
        )
        result = self.inflight.result()  # a sandbox failure raises here: infrastructure
        text = (result.stdout or "") + (result.stderr or "")
        if result.return_code in (124, 137) and time.monotonic() - start >= timeout:
            error = f"Command '{command}' timed out after {timeout} seconds"
            output = {
                "output": text,
                "returncode": -1,
                "exception_info": f"An error occurred while executing the command: {error}",
                "extra": {"exception_type": "TimeoutExpired", "exception": error},
            }
        else:
            output = {"output": text, "returncode": result.return_code, "exception_info": ""}
        self._check_finished(output)
        return output

    def _check_finished(self, output: dict):
        """Raises Submitted if the output indicates task completion (as DockerEnvironment)."""
        lines = output.get("output", "").lstrip().splitlines(keepends=True)
        if lines and lines[0].strip() == "COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT" and output["returncode"] == 0:
            submission = "".join(lines[1:])
            raise Submitted(
                {"role": "exit", "content": submission, "extra": {"exit_status": "Submitted", "submission": submission}}
            )

    def get_template_vars(self, **kwargs) -> dict[str, Any]:
        return recursive_merge(self.config.model_dump(), platform.uname()._asdict(), kwargs)

    def serialize(self) -> dict:
        return {
            "info": {
                "config": {
                    "environment": self.config.model_dump(mode="json"),
                    "environment_type": f"{self.__class__.__module__}.{self.__class__.__name__}",
                }
            }
        }


class StoppableAgent(DefaultAgent):
    """DefaultAgent that stops before its next model call once the trial is cancelled."""

    def __init__(self, *args, stop: threading.Event, **kwargs):
        super().__init__(*args, **kwargs)
        self.stop = stop

    def query(self) -> dict:
        if self.stop.is_set():
            raise Stopped()
        return super().query()


def with_reasoning_field(messages: list[dict]) -> list[dict]:
    """The history with `reasoning_content: ""` on assistant turns that have none (K2-Horizon's template needs it)."""
    return [
        {**m, "reasoning_content": ""} if m.get("role") == "assistant" and m.get("reasoning_content") is None else m
        for m in messages
    ]


class MiniSweAgentHost(BaseAgent):
    def __init__(
        self,
        logs_dir: Path,
        model_name: str | None = None,
        *args,
        api_base: str,
        config: str = "swebench.yaml",
        model_class: str = "litellm",
        model_kwargs: dict[str, Any] | None = None,
        keep_empty_reasoning: bool = False,
        **kwargs,
    ):
        """
        Args:
            api_base: the OpenAI-compatible endpoint, e.g. http://127.0.0.1:8000/v1.
            config: a config file in mini-swe-agent's config/benchmarks/.
            model_class: mini-swe-agent's model class: litellm (tool calls) or litellm_textbased (text).
            model_kwargs: sent with every model call (sampling, extra_body, stop).
            keep_empty_reasoning: add `reasoning_content: ""` to past assistant turns that have none.
        """
        super().__init__(logs_dir, model_name, *args, **kwargs)
        self._api_base = api_base
        self._config_name = config
        self._model_class = model_class
        self._model_kwargs = model_kwargs or {}
        self._keep_empty_reasoning = keep_empty_reasoning

    @staticmethod
    def name() -> str:
        return "mini-swe-agent-host"

    def version(self) -> str:
        return minisweagent.__version__

    async def setup(self, environment: BaseEnvironment) -> None:
        """Nothing to install: the agent runs on this host."""

    def mini_config(self) -> dict:
        config = yaml.safe_load((BENCHMARK_CONFIGS / self._config_name).read_text())
        config["environment"].pop("environment_class", None)
        config["agent"] |= {"cost_limit": 0, "output_path": self.logs_dir / TRAJECTORY}
        model = config.setdefault("model", {})
        model |= {"model_name": self.model_name, "model_class": self._model_class, "cost_tracking": "ignore_errors"}
        model["model_kwargs"] = recursive_merge(
            model.get("model_kwargs") or {},
            self._model_kwargs,
            {"api_base": self._api_base, "api_key": "unused", "timeout": LITELLM_TIMEOUT_SEC},
        )
        return config

    async def run(self, instruction: str, environment: BaseEnvironment, context: AgentContext) -> None:
        config = self.mini_config()
        loop, stop = asyncio.get_running_loop(), threading.Event()
        env = SandboxEnvironment(environment, loop, stop, **config["environment"])
        model = get_model(config=config["model"])
        if self._keep_empty_reasoning:
            prepare = model._prepare_messages_for_api
            model._prepare_messages_for_api = lambda messages: with_reasoning_field(prepare(messages))
        agent = StoppableAgent(model, env, stop=stop, **config["agent"])
        # One thread per trial: the default executor caps its workers, and a trial waiting for a worker would spend
        # its agent time limit in the queue.
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="mini-swe-agent")
        try:
            await loop.run_in_executor(pool, agent.run, instruction)
        except asyncio.CancelledError:
            stop.set()
            if env.inflight is not None:
                env.inflight.cancel()
            raise
        except MODEL_OUTCOMES:
            pass  # recorded in the trajectory's exit message; Harbor grades the sandbox as it is
        finally:
            pool.shutdown(wait=False)

    def populate_context_post_run(self, context: AgentContext) -> None:
        """Token counts from the mini-swe-agent trajectory, and the trajectory in ATIF (as Harbor's adapter)."""
        path = self.logs_dir / TRAJECTORY
        try:
            trajectory = json.loads(path.read_text())
        except Exception as e:
            self.logger.debug(f"no mini-swe-agent trajectory at {path}: {e}")
            return
        usages = [_message_usage(m) for m in trajectory.get("messages") or []]
        context.n_input_tokens = sum(u["prompt_tokens"] for u in usages)
        context.n_output_tokens = sum(u["completion_tokens"] for u in usages)
        context.n_cache_tokens = sum(u["prompt_tokens_details"].get("cached_tokens") or 0 for u in usages)
        context.cost_usd = 0.0
        try:
            convert_and_save_trajectory(path, self.logs_dir / "trajectory.json", str(uuid.uuid4()))
        except Exception as e:
            self.logger.debug(f"could not convert the trajectory to ATIF: {e}")
