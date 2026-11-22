"""Google Antigravity CLI adapter (`agy`, successor of Gemini CLI).

Headless contract (antigravity.google/docs/cli/headless):
  agy --input-format stream-json --output-format stream-json [--conversation ID]
stdin carries {"event":"user","message":{"content":"..."}}; stdout is NDJSON with
"init" (conversation_id), "step_update" (tools, text deltas) and "result"
({status, response, error, conversation_id}). There is no --cwd flag: the process
working directory is the workspace. Cached Google OAuth credentials (from one
interactive `agy` login) bill the personal Google AI plan.

Known issue (google-antigravity/antigravity-cli#76): `agy -p` may drop stdout
when it is not a TTY. stream-json input mode is used instead; `input: arg` falls
back to `-p <prompt>` if the streaming form misbehaves on a given CLI version.
"""
from __future__ import annotations

import json
from pathlib import Path
import os

from companion.hub.adapters.base import AdapterError, AgentEvent, EventSink, TurnRequest, TurnResult
from companion.hub.adapters.claudecode import tool_summary
from companion.hub.adapters.process import append_image_paths, find_executable, run_jsonl, scrub_environment


def find_agy(command: str | None = None) -> str:
    local = Path(os.environ.get("LOCALAPPDATA", ""))
    return find_executable("Antigravity", command, ["agy.exe", "agy"],
                           [local / "agy" / "bin", Path.home() / ".local" / "bin",
                            local / "Programs" / "Antigravity" / "bin", local / "Antigravity" / "bin"])


class AntigravityAdapter:
    def __init__(self, name: str = "gemini", *, mode: str | None = None, model: str | None = None,
                 reasoning_effort: str | None = None, skip_permissions: bool = False,
                 command: str | None = None, extra_args: list[str] | None = None, input_mode: str = "stream"):
        self.name = name
        self.mode = mode or None
        self.model = model
        self.reasoning_effort = reasoning_effort
        self.skip_permissions = skip_permissions
        self.command = command
        self.extra_args = list(extra_args or [])
        self.input_mode = input_mode

    def build_args(self, request: TurnRequest, prompt: str) -> list[str]:
        if self.input_mode == "arg":
            args = ["-p", prompt, "--output-format", "stream-json"]
        else:
            args = ["--input-format", "stream-json", "--output-format", "stream-json"]
        if request.session_id:
            args += ["--conversation", request.session_id]
        if self.mode:
            args += ["--mode", self.mode]
        if self.skip_permissions:
            args.append("--dangerously-skip-permissions")
        if self.model:
            args += ["--model", self.model]
        if self.reasoning_effort:
            args += ["--effort", self.reasoning_effort]
        return args + self.extra_args

    async def run(self, request: TurnRequest, on_event: EventSink) -> TurnResult:
        binary = find_agy(self.command)
        prompt = append_image_paths(request.prompt, request.images)
        stdin = b"" if self.input_mode == "arg" else (
            json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n").encode("utf-8")
        state = _AgyState(request.session_id)
        outcome = await run_jsonl(binary, self.build_args(request, prompt), stdin=stdin, cwd=request.cwd,
                                  env=scrub_environment(request.env), on_record=lambda r: state.handle(r, on_event))
        result = state.result
        if result is None:
            detail = outcome.tail()
            raise AdapterError(f"Antigravity 退出码 {outcome.returncode}，未返回结果" + ("：" + detail if detail else ""))
        if result.get("status") != "SUCCESS":
            raise AdapterError(f"Antigravity {result.get('status') or '失败'}：{result.get('error') or '无详情'}")
        text = result.get("response")
        return TurnResult(text=(text if isinstance(text, str) else "".join(state.deltas)).strip(),
                          session_id=result.get("conversation_id") or state.session_id)


class _AgyState:
    def __init__(self, session_id: str | None):
        self.session_id = session_id
        self.result: dict | None = None
        self.deltas: list[str] = []
        self.tools_started: set[int] = set()

    async def handle(self, record: dict, on_event: EventSink):
        kind = record.get("event")
        if kind == "init" and isinstance(record.get("conversation_id"), str):
            self.session_id = record["conversation_id"]
        elif kind == "step_update":
            step = record.get("step_update") or {}
            step_type, state, index = step.get("step_type"), step.get("state"), step.get("step_index")
            if step_type == "agent_response" and isinstance(step.get("text_delta"), str):
                self.deltas.append(step["text_delta"])
            elif step_type == "tool":
                info = step.get("tool_info") or {}
                name = str(step.get("tool_name") or info.get("name") or "tool")
                if index not in self.tools_started:
                    self.tools_started.add(index)
                    await on_event(AgentEvent("tool_use", tool_summary(name, info.get("parameters")), tool=name))
                if state == "DONE":
                    error = info.get("error")
                    output = (error or {}).get("message") if isinstance(error, dict) else info.get("output")
                    await on_event(AgentEvent("tool_result", str(output or "")[-500:], tool=name, success=not error))
        elif kind == "result":
            self.result = record.get("result") or {}
