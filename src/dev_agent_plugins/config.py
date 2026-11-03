"""从环境变量读取配置。只读一次，显式传给各组件。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

ENV_DATA_DIR = "DAP_DATA_DIR"
ENV_REPO = "DAP_REPO"
ENV_TEST_COMMAND = "DAP_TEST_COMMAND"
ENV_OFFLINE = "DAP_OFFLINE"
ENV_MEMORY_IN_INSTRUCTIONS = "DAP_MEMORY_IN_INSTRUCTIONS"

ENV_KEYS = (ENV_DATA_DIR, ENV_REPO, ENV_TEST_COMMAND, ENV_OFFLINE, ENV_MEMORY_IN_INSTRUCTIONS)


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    repo: Path
    test_command: str
    offline: bool
    memory_in_instructions: bool


def _env(environ: dict[str, str], name: str) -> str:
    # DSH 适配器显式转交变量，未设置时是空串；空串视为未设置。
    return environ.get(name, "").strip()


def _flag(environ: dict[str, str], name: str, default: bool) -> bool:
    value = _env(environ, name).lower()
    if not value:
        return default
    if value not in {"1", "0", "true", "false", "yes", "no", "on", "off"}:
        raise ValueError(f"{name} 只能是 1/0/true/false/yes/no/on/off，现在是 {value!r}")
    return value in {"1", "true", "yes", "on"}


def load_settings(environ: dict[str, str] | None = None, cwd: Path | None = None) -> Settings:
    env = dict(os.environ if environ is None else environ)
    data_dir = _env(env, ENV_DATA_DIR)
    repo = _env(env, ENV_REPO)
    return Settings(
        data_dir=Path(data_dir).expanduser() if data_dir else Path.home() / ".dev-agent-plugins",
        repo=Path(repo).expanduser() if repo else (cwd or Path.cwd()),
        test_command=_env(env, ENV_TEST_COMMAND),
        offline=_flag(env, ENV_OFFLINE, False),
        memory_in_instructions=_flag(env, ENV_MEMORY_IN_INSTRUCTIONS, True),
    )
