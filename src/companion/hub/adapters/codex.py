"""OpenAI Codex CLI adapter (`codex exec --json`).

Argument layout mirrors cc-connect's exec backend (agent/codex/session.go), which
has been in daily use with this Discord setup:
  new:    codex exec --skip-git-repo-check <mode flags> [opts] --json --cd DIR -
  resume: codex exec resume --skip-git-repo-check <mode -c flags> [opts] ID --json -
`exec resume` rejects --sandbox and --cd, so resume uses -c overrides and the
process working directory instead. The prompt always travels on stdin.
"""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import sys

from companion.hub.adapters.base import AdapterError, AgentEvent, EventSink, TurnRequest, TurnResult
from companion.hub.adapters.process import run_jsonl, scrub_environment


MODES = ("suggest", "full-auto", "auto-edit", "yolo")
TOOL_NAMES = {"web_search": "WebSearch", "file_search": "FileSearch", "mcp_tool_call": "MCP", "mcp_tool": "MCP"}


def find_codex(command: str | None = None) -> str:
    if command:
        found = shutil.which(command) or (command if Path(command).is_file() else None)
        if not found:
            raise AdapterError(f"找不到 Codex 程序：{command}")
        return found
    found = shutil.which("codex.exe" if sys.platform == "win32" else "codex")
    if found:
        return found
    # The Codex desktop app installs versioned CLIs here (same lookup as start.ps1).
    root = Path(os.environ.get("LOCALAPPDATA", "")) / "OpenAI" / "Codex" / "bin"
    if root.is_dir():
        candidates = sorted(root.rglob("codex.exe"), key=lambda p: p.stat().st_mtime, reverse=True)
        if candidates:
            return str(candidates[0])
    raise AdapterError("找不到 Codex CLI（codex.exe）；请安装或在 hub.yaml 中设置 command")


def item_text(item: dict, array_field: str, element_type: str) -> str:
    parts = []
    for element in item.get(array_field) or []:
        if isinstance(element, dict) and element.get("type") == element_type and element.get("text"):
            parts.append(element["text"])
    if parts:
        return "\n".join(parts)
    text = item.get("text")
    return text if isinstance(text, str) else ""


class CodexAdapter:
    def __init__(self, name: str = "codex", *, mode: str = "full-auto", model: str | None = None,
                 reasoning_effort: str | None = None, command: str | None = None,
                 extra_args: list[str] | None = None):
        if mode not in MODES:
            raise ValueError(f"Unsupported Codex mode: {mode}")
        self.name = name
        self.mode = mode
        self.model = model
        self.reasoning_effort = reasoning_effort
        self.command = command
        self.extra_args = list(extra_args or [])

    def build_args(self, request: TurnRequest) -> list[str]:
        resume = bool(request.session_id)
        args = ["exec", "resume", "--skip-git-repo-check"] if resume else ["exec", "--skip-git-repo-check"]
        if self.mode in ("full-auto", "auto-edit"):
            sandbox = "workspace-write"
        elif self.mode == "suggest":
            sandbox = "read-only"
        else:
            sandbox = None
        if sandbox is None:
            args.append("--dangerously-bypass-approvals-and-sandbox")
        elif resume:
            args += ["-c", f'sandbox_mode="{sandbox}"', "-c", 'approval_policy="never"']
        else:
            args += ["--sandbox", sandbox, "-c", 'approval_policy="never"']
        if self.model:
            args += ["--model", self.model]
        if self.reasoning_effort:
            args += ["-c", f'model_reasoning_effort="{self.reasoning_effort}"']
        args += self.extra_args
        if resume:
            args.append(request.session_id)
        for image in request.images:
            args += ["--image", str(image)]
        args += ["--json"] if resume else ["--json", "--cd", str(request.cwd)]
        args.append("-")
        return args

    async def run(self, request: TurnRequest, on_event: EventSink) -> TurnResult:
        binary = find_codex(self.command)
        state = _TurnState(request.session_id)
        outcome = await run_jsonl(binary, self.build_args(request), stdin=request.prompt.encode("utf-8"),
                                  cwd=request.cwd, env=scrub_environment(request.env),
                                  on_record=lambda event: state.handle(event, on_event))
        if state.failure:
            raise AdapterError(state.failure)
        if not state.completed:
            detail = outcome.tail()
            raise AdapterError(f"Codex 退出码 {outcome.returncode}，未完成回合" + ("：" + detail if detail else ""))
        return TurnResult(text=state.final_text(), session_id=state.session_id)


class _TurnState:
    def __init__(self, session_id: str | None):
        self.session_id = session_id
        self.pending: list[str] = []
        self.final: list[str] = []
        self.completed = False
        self.failure: str | None = None

    async def flush_as_thinking(self, on_event: EventSink):
        for text in self.pending:
            await on_event(AgentEvent("thinking", text))
        self.pending.clear()

    def final_text(self) -> str:
        return "\n\n".join(self.final).strip()

    async def handle(self, event: dict, on_event: EventSink):
        kind = event.get("type")
        if kind == "thread.started" and isinstance(event.get("thread_id"), str):
            self.session_id = event["thread_id"]
        elif kind == "turn.started":
            self.pending.clear()
        elif kind == "item.started":
            await self.item_started(event.get("item") or {}, on_event)
        elif kind == "item.completed":
            await self.item_completed(event.get("item") or {}, on_event)
        elif kind == "turn.completed":
            self.final = list(self.pending)
            self.pending.clear()
            self.completed = True
        elif kind == "turn.failed":
            error = event.get("error") or {}
            self.failure = (error.get("message") if isinstance(error, dict) else None) or "Codex 回合失败（无详情）"
        elif kind == "error":
            message = str(event.get("message") or "")
            if message and "Reconnecting" not in message and "Falling back" not in message:
                await on_event(AgentEvent("warning", message))

    async def item_started(self, item: dict, on_event: EventSink):
        item_type = item.get("type")
        if item_type in ("agent_message", "message", "reasoning"):
            return
        await self.flush_as_thinking(on_event)
        if item_type == "command_execution":
            await on_event(AgentEvent("tool_use", str(item.get("command") or ""), tool="Bash"))
        elif item_type == "function_call":
            await on_event(AgentEvent("tool_use", str(item.get("arguments") or ""), tool=str(item.get("name") or "tool")))

    async def item_completed(self, item: dict, on_event: EventSink):
        item_type = item.get("type")
        if item_type == "reasoning":
            text = item_text(item, "summary", "summary_text")
            if text:
                await on_event(AgentEvent("thinking", text))
        elif item_type in ("agent_message", "message"):
            text = item_text(item, "content", "output_text")
            if text:
                self.pending.append(text)
        elif item_type == "command_execution":
            status = str(item.get("status") or "")
            code = item.get("exit_code")
            ok = status == "completed" and (code in (0, None))
            await on_event(AgentEvent("tool_result", str(item.get("aggregated_output") or "")[-500:], tool="Bash", success=ok))
        elif item_type == "function_call":
            status = str(item.get("status") or "")
            await on_event(AgentEvent("tool_result", str(item.get("output") or "")[-500:],
                                      tool=str(item.get("name") or "tool"), success=status != "failed"))
        elif item_type == "file_change":
            changes = item.get("changes") or []
            paths = ", ".join(str(c.get("path")) for c in changes if isinstance(c, dict))[:300]
            await on_event(AgentEvent("tool_use", paths, tool="Edit"))
        elif item_type in TOOL_NAMES:
            await self.flush_as_thinking(on_event)
            query = item.get("query") or (item.get("action") or {}).get("query") or item.get("tool") or ""
            await on_event(AgentEvent("tool_use", str(query), tool=TOOL_NAMES[item_type]))
