"""Claude Code CLI adapter (`claude -p --output-format stream-json`).

The prompt goes on stdin; `--resume <session_id>` continues a conversation.
With use_subscription the Anthropic API key variables are removed from the child
environment so the CLI uses the logged-in Pro/Max account, not API billing.
"""
from __future__ import annotations

import json
from pathlib import Path

from companion.hub.adapters.base import AdapterError, AgentEvent, EventSink, TurnRequest, TurnResult
from companion.hub.adapters.process import append_image_paths, find_executable, run_jsonl, scrub_environment


API_KEY_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
# Set when the hub itself is started from inside a Claude Code session; the child would refuse to nest.
NESTING_VARS = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SSE_PORT")


def find_claude(command: str | None = None) -> str:
    return find_executable("Claude Code", command, ["claude.exe", "claude"], [Path.home() / ".local" / "bin"])


def tool_summary(name: str, data) -> str:
    if isinstance(data, dict):
        for key in ("command", "CommandLine", "file_path", "path", "AbsolutePath", "TargetFile",
                    "pattern", "url", "Url", "query", "Query", "description"):
            if isinstance(data.get(key), str) and data[key]:
                return data[key]
        return json.dumps(data, ensure_ascii=False)[:300]
    return str(data or "")


class ClaudeCodeAdapter:
    def __init__(self, name: str = "claude", *, permission_mode: str = "acceptEdits", model: str | None = None,
                 reasoning_effort: str | None = None, allowed_tools: list[str] | None = None,
                 use_subscription: bool = True, command: str | None = None, extra_args: list[str] | None = None):
        self.name = name
        self.permission_mode = permission_mode
        self.model = model
        self.reasoning_effort = reasoning_effort
        self.allowed_tools = list(allowed_tools or [])
        self.use_subscription = use_subscription
        self.command = command
        self.extra_args = list(extra_args or [])

    def build_args(self, request: TurnRequest) -> list[str]:
        args = ["-p", "--output-format", "stream-json", "--verbose", "--permission-mode", self.permission_mode]
        if request.session_id:
            args += ["--resume", request.session_id]
        if self.model:
            args += ["--model", self.model]
        if self.reasoning_effort:
            args += ["--effort", self.reasoning_effort]
        if self.allowed_tools:
            args += ["--allowedTools", ",".join(self.allowed_tools)]
        return args + self.extra_args

    def environment(self, request: TurnRequest) -> dict[str, str]:
        drop = NESTING_VARS + (API_KEY_VARS if self.use_subscription else ())
        return scrub_environment(request.env, drop=drop)

    async def run(self, request: TurnRequest, on_event: EventSink) -> TurnResult:
        binary = find_claude(self.command)
        state = _ClaudeState(request.session_id)
        prompt = append_image_paths(request.prompt, request.images)
        outcome = await run_jsonl(binary, self.build_args(request), stdin=prompt.encode("utf-8"), cwd=request.cwd,
                                  env=self.environment(request), on_record=lambda r: state.handle(r, on_event))
        if state.result is None:
            detail = outcome.tail()
            raise AdapterError(f"Claude 退出码 {outcome.returncode}，未完成回合" + ("：" + detail if detail else ""))
        if state.result.get("is_error") or state.result.get("subtype") not in (None, "success"):
            message = state.result.get("result") or state.result.get("subtype") or "Claude 回合失败"
            raise AdapterError(f"Claude：{message}")
        text = state.result.get("result")
        return TurnResult(text=text if isinstance(text, str) else state.last_text(), session_id=state.session_id)


class _ClaudeState:
    def __init__(self, session_id: str | None):
        self.session_id = session_id
        self.pending: list[str] = []
        self.texts: list[str] = []
        self.result: dict | None = None

    def last_text(self) -> str:
        return "\n\n".join(self.texts[-1:]).strip()

    async def handle(self, record: dict, on_event: EventSink):
        kind = record.get("type")
        if isinstance(record.get("session_id"), str) and record["session_id"]:
            self.session_id = record["session_id"]
        if kind == "assistant":
            content = (record.get("message") or {}).get("content") or []
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text" and block.get("text"):
                    self.pending.append(block["text"])
                    self.texts.append(block["text"])
                elif block.get("type") == "tool_use":
                    for text in self.pending:  # text before a tool call is commentary
                        await on_event(AgentEvent("thinking", text))
                    self.pending.clear()
                    name = str(block.get("name") or "tool")
                    await on_event(AgentEvent("tool_use", tool_summary(name, block.get("input")), tool=name))
        elif kind == "user":
            content = (record.get("message") or {}).get("content") or []
            for block in content if isinstance(content, list) else []:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    output = block.get("content")
                    if isinstance(output, list):
                        output = " ".join(str(part.get("text", "")) for part in output if isinstance(part, dict))
                    await on_event(AgentEvent("tool_result", str(output or "")[-500:], tool="tool",
                                              success=not block.get("is_error")))
        elif kind == "result":
            self.result = record
