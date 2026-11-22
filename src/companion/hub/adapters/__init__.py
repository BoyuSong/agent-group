"""Adapter registry: codex, claudecode, antigravity (Gemini via agy), deepseek (API)."""
from pathlib import Path

from companion.hub.adapters.antigravity import AntigravityAdapter
from companion.hub.adapters.base import AdapterError, AgentAdapter, AgentEvent, TurnRequest, TurnResult
from companion.hub.adapters.claudecode import ClaudeCodeAdapter
from companion.hub.adapters.codex import CodexAdapter


def build_adapter(name: str, spec, *, data_dir: Path | None = None, project_root: Path | None = None) -> AgentAdapter:
    common = dict(model=spec.model, reasoning_effort=spec.reasoning_effort, command=spec.command,
                  extra_args=spec.extra_args)
    if spec.adapter == "codex":
        return CodexAdapter(name, mode=spec.mode, **common)
    if spec.adapter == "claudecode":
        return ClaudeCodeAdapter(name, permission_mode=spec.permission_mode, allowed_tools=spec.allowed_tools,
                                 use_subscription=spec.use_subscription, **common)
    if spec.adapter == "antigravity":
        return AntigravityAdapter(name, mode=spec.mode, skip_permissions=spec.skip_permissions,
                                  input_mode=spec.agy_input, **common)
    if spec.adapter == "deepseek":
        from companion.hub.adapters.deepseek import build_deepseek
        if data_dir is None or project_root is None:
            raise ValueError("deepseek adapter needs data_dir and project_root")
        return build_deepseek(name, spec, data_dir, project_root)
    raise ValueError(f"Unknown adapter type: {spec.adapter}")


__all__ = ["AdapterError", "AgentAdapter", "AgentEvent", "TurnRequest", "TurnResult", "CodexAdapter",
           "ClaudeCodeAdapter", "AntigravityAdapter", "build_adapter"]
