from __future__ import annotations

import os
from pathlib import Path
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
import yaml


ENV_NAME = r"^[A-Za-z_][A-Za-z0-9_]*$"
PROJECT_ROOT = Path(__file__).resolve().parents[3]


class HubAgentSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    adapter: Literal["codex", "claudecode", "antigravity", "deepseek"]
    display_name: str = Field(min_length=1, max_length=32)
    token_env: str = Field(pattern=ENV_NAME)
    work_dir: str | None = None
    # codex: suggest | full-auto | yolo.  antigravity: --mode (accept-edits | auto | plan), "" = CLI default
    mode: str | None = None
    model: str | None = None
    reasoning_effort: str | None = None
    command: str | None = None
    extra_args: list[str] = Field(default_factory=list, max_length=32)
    timeout: float = Field(default=3600, gt=0, le=6 * 3600)
    # claudecode
    permission_mode: Literal["default", "acceptEdits", "plan", "bypassPermissions"] = "acceptEdits"
    allowed_tools: list[str] = Field(default_factory=list, max_length=64)
    # Strip the backend's API key so the CLI bills the logged-in subscription.
    use_subscription: bool = True
    # antigravity
    skip_permissions: bool = False
    agy_input: Literal["stream", "arg"] = "stream"
    # deepseek (API agent built on companion.core.Agent)
    model_role: str = "web"
    tools: list[str] = Field(default_factory=list, max_length=32)
    prompt: str = Field(default="", max_length=8000)
    max_tool_rounds: int = Field(default=6, ge=0, le=12)
    max_tool_calls: int = Field(default=16, ge=0, le=32)
    history_messages: int = Field(default=40, ge=2, le=400)

    @model_validator(mode="after")
    def default_mode(self):
        if self.adapter == "codex" and self.mode is None:
            self.mode = "full-auto"
        return self


class MathSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = True
    node_env: str = Field(default="CC_MATH_NODE", pattern=ENV_NAME)
    script_env: str = Field(default="CC_MATH_SCRIPT", pattern=ENV_NAME)
    max_formulas: int = Field(default=12, ge=1, le=12)
    max_formula_chars: int = Field(default=6000, ge=1, le=6000)
    timeout: float = Field(default=20, gt=0, le=120)


class HubConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    work_dir: str
    data_dir: str = ".hub-data"
    operator_env: str = Field(default="DISCORD_OPERATOR_IDS", pattern=ENV_NAME)
    guild_env: str = Field(default="DISCORD_GUILD_ID", pattern=ENV_NAME)
    delete_thread_on_session_delete: bool = True
    thread_auto_archive_minutes: Literal[60, 1440, 4320, 10080] = 1440
    progress_edit_interval: float = Field(default=2.0, ge=0.5, le=30)
    max_attachment_bytes: int = Field(default=25 * 1024 * 1024, gt=0)
    math: MathSpec = Field(default_factory=MathSpec)
    # Shared thread context: what others said since an agent's last answer.
    context_message_chars: int = Field(default=1500, ge=100, le=20000)
    context_total_chars: int = Field(default=8000, ge=500, le=100000)
    # AI-to-AI calls: a line "@Name request" in an answer hands work to that AI.
    max_handoff_depth: int = Field(default=3, ge=0, le=8)
    max_handoffs_per_message: int = Field(default=6, ge=0, le=32)
    # Shared memory every AI receives: a hand-written file plus /remember entries.
    shared_memory_file: str = "config/shared_memory.md"
    memory_max_chars: int = Field(default=8000, ge=200, le=100000)

    def shared_memory_path(self) -> Path:
        path = Path(self.shared_memory_file)
        return path if path.is_absolute() else PROJECT_ROOT / path
    agents: dict[str, HubAgentSpec] = Field(min_length=1, max_length=16)

    @model_validator(mode="after")
    def validate_agents(self):
        if any(not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", name) for name in self.agents):
            raise ValueError("Invalid agent name")
        if len({spec.token_env for spec in self.agents.values()}) != len(self.agents):
            raise ValueError("Each agent needs its own Discord bot token")
        return self

    def agent_work_dir(self, name: str) -> Path:
        return Path(self.agents[name].work_dir or self.work_dir)

    def data_path(self) -> Path:
        path = Path(self.data_dir)
        return path if path.is_absolute() else PROJECT_ROOT / path

    def operator_ids(self) -> set[int]:
        raw = os.environ.get(self.operator_env, "")
        ids = {int(part) for part in raw.replace(" ", "").split(",") if part.isdigit()}
        if not ids:
            raise ValueError(f"{self.operator_env} 未设置：需要至少一个允许使用的 Discord 用户 ID")
        return ids

    def guild_id(self) -> int | None:
        raw = os.environ.get(self.guild_env, "").strip()
        return int(raw) if raw.isdigit() else None

    @classmethod
    def load(cls, path: Path) -> "HubConfig":
        return cls.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
