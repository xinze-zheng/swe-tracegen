"""Paths for the Python scripts in ops/: REPO (this checkout) and TRACEGEN_ROOT (the state folder).

TRACEGEN_ROOT comes from the environment, else from $REPO/config.env, the same file ops/common.sh reads.
"""
from __future__ import annotations

import os
import pathlib

REPO = pathlib.Path(__file__).resolve().parent.parent


def _config_value(name: str) -> str | None:
    path = REPO / "config.env"
    if not path.exists():
        return None
    for line in path.read_text().splitlines():
        line = line.strip()
        if line.startswith("export "):
            line = line[len("export "):]
        if line.startswith(name + "="):
            return line.split("=", 1)[1].split("#", 1)[0].strip().strip("'\"")
    return None


def root() -> pathlib.Path:
    value = os.environ.get("TRACEGEN_ROOT") or _config_value("TRACEGEN_ROOT")
    if not value:
        raise SystemExit("set TRACEGEN_ROOT (environment or config.env)")
    return pathlib.Path(os.path.expandvars(os.path.expanduser(value)))
