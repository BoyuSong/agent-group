"""P2: Claude / Antigravity / DeepSeek adapters, shared thread context, multi-AI turns."""
import json
from pathlib import Path
import sqlite3
import sys
import textwrap

import pytest

from companion.hub.adapters import AdapterError, AgentEvent, AntigravityAdapter, ClaudeCodeAdapter, TurnRequest, TurnResult
from companion.hub.adapters import antigravity as agy_module
from companion.hub.adapters import claudecode as claude_module
from companion.hub.adapters.deepseek import DeepSeekAdapter
from companion.hub.config import HubConfig
from companion.hub.core import Hub, Incoming
from companion.hub.mathrender import MathRenderer
from companion.hub.store import TaskStore
from companion.models.base import ModelResponse, ToolCall
from companion.tools.registry import Tool, ToolArguments, ToolRegistry
from test_hub import FakeTransport, OPERATOR, GUILD


def fake_cli(tmp_path, monkeypatch, module, finder, body):
    script = tmp_path / f"fake_{finder}.py"
    script.write_text(textwrap.dedent(body), encoding="utf-8")
    monkeypatch.setattr(module, finder, lambda command=None: sys.executable)
    return script


async def collect(adapter, request):
    events = []

    async def sink(event):
        events.append(event)
    return await adapter.run(request, sink), events


# ---------------------------------------------------------------- Claude Code
CLAUDE = """
    import json, os, sys
    prompt = sys.stdin.read()
    mode = os.environ.get("FAKE_MODE", "ok")
    out = lambda r: print(json.dumps(r, ensure_ascii=False), flush=True)
    out({"type": "system", "subtype": "init", "session_id": "claude-7"})
    out({"type": "assistant", "message": {"content": [{"type": "text", "text": "我先看看"},
        {"type": "tool_use", "name": "Bash", "input": {"command": "git status"}}]}})
    out({"type": "user", "message": {"content": [{"type": "tool_result", "content": "clean", "is_error": False}]}})
    if mode == "ok":
        out({"type": "result", "subtype": "success", "is_error": False, "result": "答：" + prompt[-4:],
             "session_id": "claude-7", "args": sys.argv[1:], "has_key": "ANTHROPIC_API_KEY" in os.environ})
    elif mode == "error":
        out({"type": "result", "subtype": "error_max_turns", "is_error": True, "session_id": "claude-7"})
"""


def test_claude_args(tmp_path):
    adapter = ClaudeCodeAdapter(permission_mode="bypassPermissions", model="opus", allowed_tools=["Bash(git:*)", "Read"])
    args = adapter.build_args(TurnRequest("x", "sid-1", tmp_path))
    assert args[:6] == ["-p", "--output-format", "stream-json", "--verbose", "--permission-mode", "bypassPermissions"]
    assert ["--resume", "sid-1"] == args[6:8] and "--allowedTools" in args and "Bash(git:*),Read" in args
    assert "--resume" not in adapter.build_args(TurnRequest("x", None, tmp_path))


async def test_claude_stream_and_subscription_env(tmp_path, monkeypatch):
    script = fake_cli(tmp_path, monkeypatch, claude_module, "find_claude", CLAUDE)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-should-not-leak")
    monkeypatch.setenv("CLAUDECODE", "1")
    adapter = ClaudeCodeAdapter()
    adapter.build_args = lambda request: [str(script)]
    result, events = await collect(adapter, TurnRequest("你好世界", None, tmp_path))
    assert result == TurnResult("答：你好世界", "claude-7")
    assert [(e.kind, e.tool) for e in events] == [("thinking", ""), ("tool_use", "Bash"), ("tool_result", "tool")]
    assert events[1].content == "git status" and events[2].success is True
    env = adapter.environment(TurnRequest("x", None, tmp_path))
    assert "ANTHROPIC_API_KEY" not in env and "CLAUDECODE" not in env
    assert "ANTHROPIC_API_KEY" in ClaudeCodeAdapter(use_subscription=False).environment(TurnRequest("x", None, tmp_path))


async def test_claude_failures(tmp_path, monkeypatch):
    script = fake_cli(tmp_path, monkeypatch, claude_module, "find_claude", CLAUDE)
    adapter = ClaudeCodeAdapter()
    adapter.build_args = lambda request: [str(script)]
    for mode, pattern in (("error", "error_max_turns"), ("crash", "未完成回合")):
        monkeypatch.setenv("FAKE_MODE", mode)
        with pytest.raises(AdapterError, match=pattern):
            await collect(adapter, TurnRequest("x", None, tmp_path))


# ---------------------------------------------------------------- Antigravity
AGY = """
    import json, os, sys
    line = sys.stdin.readline()
    content = json.loads(line)["message"]["content"] if line.strip() else sys.argv[sys.argv.index("-p") + 1]
    mode = os.environ.get("FAKE_MODE", "ok")
    out = lambda r: print(json.dumps(r, ensure_ascii=False), flush=True)
    out({"event": "init", "conversation_id": "conv-9", "init": {"cwd": os.getcwd()}})
    out({"event": "step_update", "step_update": {"step_index": 1, "state": "ACTIVE", "step_type": "tool", "tool_name": "run_command",
         "tool_info": {"name": "run_command", "parameters": {"CommandLine": "dir"}}}})
    out({"event": "step_update", "step_update": {"step_index": 1, "state": "DONE", "step_type": "tool", "tool_name": "run_command",
         "tool_info": {"name": "run_command", "parameters": {"CommandLine": "dir"}, "output": "ok"}}})
    out({"event": "step_update", "step_update": {"step_index": 2, "state": "ACTIVE", "step_type": "agent_response", "text_delta": "部分"}})
    if mode == "ok":
        out({"event": "result", "result": {"status": "SUCCESS", "response": "Gemini：" + content, "conversation_id": "conv-9"}})
    else:
        out({"event": "result", "result": {"status": "ERROR", "error": "quota exhausted", "conversation_id": "conv-9"}})
"""


def test_agy_args(tmp_path):
    adapter = AntigravityAdapter(mode="accept-edits", skip_permissions=True, model="gemini-x")
    args = adapter.build_args(TurnRequest("x", "conv-1", tmp_path), "x")
    assert args[:4] == ["--input-format", "stream-json", "--output-format", "stream-json"]
    for flag in (["--conversation", "conv-1"], ["--mode", "accept-edits"], ["--model", "gemini-x"]):
        assert flag[0] in args and args[args.index(flag[0]) + 1] == flag[1]
    assert "--dangerously-skip-permissions" in args
    arg_mode = AntigravityAdapter(input_mode="arg").build_args(TurnRequest("x", None, tmp_path), "hello")
    assert arg_mode[:2] == ["-p", "hello"] and "--conversation" not in arg_mode


@pytest.mark.parametrize("input_mode", ["stream", "arg"])
async def test_agy_stream(tmp_path, monkeypatch, input_mode):
    script = fake_cli(tmp_path, monkeypatch, agy_module, "find_agy", AGY)
    adapter = AntigravityAdapter(input_mode=input_mode)
    real = adapter.build_args
    adapter.build_args = lambda request, prompt: [str(script), *real(request, prompt)]
    result, events = await collect(adapter, TurnRequest("你好", None, tmp_path))
    assert result == TurnResult("Gemini：你好", "conv-9")
    assert [(e.kind, e.content) for e in events][:1] == [("tool_use", "dir")]
    assert events[1].kind == "tool_result" and events[1].success is True


async def test_agy_error_status(tmp_path, monkeypatch):
    script = fake_cli(tmp_path, monkeypatch, agy_module, "find_agy", AGY)
    monkeypatch.setenv("FAKE_MODE", "error")
    adapter = AntigravityAdapter()
    adapter.build_args = lambda request, prompt: [str(script)]
    with pytest.raises(AdapterError, match="ERROR：quota exhausted"):
        await collect(adapter, TurnRequest("x", None, tmp_path))


# ---------------------------------------------------------------- DeepSeek
class EchoArgs(ToolArguments):
    text: str


class ScriptedGateway:
    def __init__(self):
        self.calls = []

    async def generate(self, role, messages, **options):
        self.calls.append([dict(m) for m in messages])
        if messages[-1]["role"] == "user":
            return ModelResponse(content="", model="deepseek-flash", tool_calls=[ToolCall("echo", {"text": "hi"}, id="c1")])
        return ModelResponse(content=f"第{sum(m['role'] == 'user' for m in messages)}轮完成", model="deepseek-flash")


def deepseek(tmp_path, gateway):
    tools = ToolRegistry()

    async def echo(args):
        return {"echo": args.text}
    tools.register(Tool("echo", "echo", EchoArgs, echo))
    return DeepSeekAdapter("deepseek", gateway=gateway, tools=tools, model_role="web", prompt="系统提示",
                           history_dir=tmp_path / "ds", history_messages=40)


async def test_deepseek_keeps_history_and_reports_tools(tmp_path):
    gateway = ScriptedGateway()
    adapter = deepseek(tmp_path, gateway)
    first, events = await collect(adapter, TurnRequest("问题一", None, tmp_path))
    assert first.text == "第1轮完成" and len(first.session_id) == 32
    assert [(e.kind, e.tool, e.success) for e in events] == [("tool_use", "echo", None), ("tool_result", "echo", True)]
    second, _ = await collect(adapter, TurnRequest("问题二", first.session_id, tmp_path))
    assert second.text == "第2轮完成" and second.session_id == first.session_id
    sent = gateway.calls[-1]
    assert sent[0] == {"role": "system", "content": "系统提示"}
    assert [m["content"] for m in sent if m["role"] == "user"] == ["问题一", "问题二"]
    saved = json.loads((tmp_path / "ds" / f"{first.session_id}.json").read_text(encoding="utf-8"))
    assert saved[0]["role"] == "user" and all(m["role"] != "system" for m in saved)


async def test_deepseek_rejects_bogus_session_ids(tmp_path):
    adapter = deepseek(tmp_path, ScriptedGateway())
    result, _ = await collect(adapter, TurnRequest("x", "../../etc/passwd", tmp_path))
    assert result.session_id != "../../etc/passwd" and len(result.session_id) == 32


async def test_deepseek_errors_become_adapter_errors(tmp_path):
    class Broken:
        async def generate(self, role, messages, **options):
            return ModelResponse(content="  ", model="deepseek-flash")
    with pytest.raises(AdapterError, match="DeepSeek"):
        await collect(deepseek(tmp_path, Broken()), TurnRequest("x", None, tmp_path))


# ---------------------------------------------------------------- shared context in the hub
class NamedAdapter:
    def __init__(self, name):
        self.name = name
        self.prompts = []

    async def run(self, request, on_event):
        self.prompts.append(request.prompt)
        return TurnResult(f"{self.name} 的回答 {len(self.prompts)}", f"{self.name}-s")


def four_hub(tmp_path):
    agents = {name: {"adapter": adapter, "display_name": name.capitalize(), "token_env": f"DISCORD_{name.upper()}_BOT_TOKEN"}
              for name, adapter in (("codex", "codex"), ("claude", "claudecode"), ("gemini", "antigravity"), ("deepseek", "deepseek"))}
    config = HubConfig.model_validate({"work_dir": str(tmp_path), "agents": agents,
                                       "shared_memory_file": str(tmp_path / "no-shared-memory.md")})
    adapters = {name: NamedAdapter(name) for name in agents}
    transport = FakeTransport()
    hub = Hub(config, TaskStore(":memory:"), adapters, transport, MathRenderer(None, None), {OPERATOR}, GUILD)
    return hub, transport, adapters


_ids = iter(range(2_000_000, 3_000_000))


def say(content, mentions, *, channel=1, thread=False):
    return Incoming(message_id=next(_ids), author_id=OPERATOR, author_name="op", content=content, channel_id=channel,
                    guild_id=GUILD, in_thread=thread, parent_channel_id=1 if thread else None, mentioned_agents=mentions)


async def test_multi_mention_runs_in_order_with_shared_context(tmp_path):
    hub, transport, adapters = four_hub(tmp_path)
    await hub.handle(say("<@1> <@2> 设计一个缓存", ["codex", "claude"]))
    thread = next(iter(transport.threads))
    assert transport.threads[thread][0] == "codex"  # first mentioned AI owns the thread
    codex_prompt, claude_prompt = adapters["codex"].prompts[0], adapters["claude"].prompts[0]
    assert "你是 Codex" in codex_prompt and "线程上下文" not in codex_prompt
    assert "【Codex】\ncodex 的回答 1" in claude_prompt and claude_prompt.endswith("设计一个缓存")
    assert [a for a, c, t in transport.sent if c == thread and "的回答" in t] == ["codex", "claude"]

    # Gemini joins later: it sees the user's earlier request and both answers, then its own prompt.
    await hub.handle(say("<@3> 你怎么看", ["gemini"], channel=thread, thread=True))
    gemini = adapters["gemini"].prompts[0]
    assert gemini.index("【用户 op】\n设计一个缓存") < gemini.index("【Codex】") < gemini.index("【Claude】")
    assert gemini.endswith("你怎么看")

    # Codex follows up: only what happened since its own last answer.
    await hub.handle(say("<@1> 采纳意见", ["codex"], channel=thread, thread=True))
    follow = adapters["codex"].prompts[1]
    assert "codex 的回答 1" not in follow and "claude 的回答 1" in follow and "gemini 的回答 1" in follow
    assert "设计一个缓存" not in follow and "【用户 op】\n你怎么看" in follow

    # No mention: last speaker (codex) answers.
    await hub.handle(say("继续", [], channel=thread, thread=True))
    assert len(adapters["codex"].prompts) == 3


async def test_new_hides_old_context(tmp_path):
    hub, transport, adapters = four_hub(tmp_path)
    await hub.handle(say("<@1> 旧话题", ["codex"]))
    thread = next(iter(transport.threads))
    await hub.handle(say("/new", [], channel=thread, thread=True))
    await hub.handle(say("<@2> 新话题", ["claude"], channel=thread, thread=True))
    assert "旧话题" not in adapters["claude"].prompts[0] and "codex 的回答" not in adapters["claude"].prompts[0]


async def test_context_is_truncated(tmp_path):
    hub, transport, adapters = four_hub(tmp_path)
    hub.config.context_message_chars = 100
    hub.config.context_total_chars = 600
    adapters["codex"].run = lambda request, on_event: _long_answer()
    for _ in range(5):
        await hub.handle(say("<@1> 写长文", ["codex"]))
    thread = next(iter(transport.threads)) if len(transport.threads) == 1 else None
    task = hub.store.recent(1)[0]
    await hub.handle(say("<@2> 总结", ["claude"], channel=task.thread_id, thread=True))
    prompt = adapters["claude"].prompts[0]
    assert "已截断" in prompt and len(prompt) < 1500


async def _long_answer():
    return TurnResult("长" * 1000, "s")


def test_store_migrates_old_database(tmp_path):
    path = tmp_path / "old.sqlite3"
    db = sqlite3.connect(path)
    db.executescript("""CREATE TABLE tasks (id INTEGER PRIMARY KEY AUTOINCREMENT, thread_id INTEGER NOT NULL,
        parent_channel_id INTEGER NOT NULL, guild_id INTEGER, title TEXT NOT NULL, owner_agent TEXT NOT NULL,
        last_agent TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL);
        INSERT INTO tasks VALUES (1, 10, 1, NULL, 't', 'codex', 'codex', 0, 0);""")
    db.commit()
    db.close()
    store = TaskStore(path)
    assert store.get(1).context_start == 0
    store.add_message(1, "codex", "hi")
    assert [m.text for m in store.context_for(1, "claude")] == ["hi"]
    store.close()


def test_hub_yaml_loads_all_four_agents():
    config = HubConfig.load(Path(__file__).resolve().parents[1] / "config" / "hub.yaml")
    assert {name: spec.adapter for name, spec in config.agents.items()} == {
        "codex": "codex", "claude": "claudecode", "gemini": "antigravity", "deepseek": "deepseek"}


# ---------------------------------------------------------------- shared memory
async def test_shared_memory_sent_once_then_again_after_change(tmp_path):
    hub, transport, adapters = four_hub(tmp_path)
    memory_file = tmp_path / "shared_memory.md"
    memory_file.write_text("## 用户画像\n- 喜欢先给结论", encoding="utf-8")
    hub.config.shared_memory_file = str(memory_file)
    await hub.handle(say("<@1> 第一件事", ["codex"]))
    thread = next(iter(transport.threads))
    first = adapters["codex"].prompts[0]
    assert first.startswith("[共享记忆") and "喜欢先给结论" in first
    await hub.handle(say("继续", [], channel=thread, thread=True))
    assert "共享记忆" not in adapters["codex"].prompts[1]          # unchanged: not resent
    await hub.handle(say("/remember 协作：改完代码让 Claude 审查", [], channel=thread, thread=True))
    assert "已记住 #1（协作约定）" in transport.texts(thread)[-1]
    await hub.handle(say("再继续", [], channel=thread, thread=True))
    third = adapters["codex"].prompts[2]
    assert "### 协作约定\n- 改完代码让 Claude 审查" in third and "喜欢先给结论" in third
    # Another AI joining the thread gets the memory on its first turn.
    await hub.handle(say("<@2> 看看", ["claude"], channel=thread, thread=True))
    assert "改完代码让 Claude 审查" in adapters["claude"].prompts[0]


async def test_memory_commands(tmp_path):
    hub, transport, adapters = four_hub(tmp_path)
    hub.config.shared_memory_file = str(tmp_path / "missing.md")
    await hub.handle(say("<@1> /remember 画像: 常用中文", ["codex"]))
    await hub.handle(say("<@1> /remember 没有分类的一条", ["codex"]))
    await hub.handle(say("<@1> /memory", ["codex"]))
    listing = transport.texts(1)[-1]
    assert "#1 [用户画像] 常用中文" in listing and "#2 [其他] 没有分类的一条" in listing and "不存在" in listing
    await hub.handle(say("<@1> /forget 1", ["codex"]))
    assert "已删除记忆 #1" in transport.texts(1)[-1]
    await hub.handle(say("<@1> /forget 9", ["codex"]))
    assert "没有序号" in transport.texts(1)[-1]
    await hub.handle(say("<@1> /remember", ["codex"]))
    assert "用法" in transport.texts(1)[-1]
    assert [m.text for m in hub.store.memories()] == ["没有分类的一条"]
    assert not adapters["codex"].prompts  # commands never reach an AI


async def test_new_resends_memory(tmp_path):
    hub, transport, adapters = four_hub(tmp_path)
    hub.config.shared_memory_file = str(tmp_path / "missing.md")
    hub.store.add_memory("用户画像", "常用中文", "op")
    await hub.handle(say("<@1> 一", ["codex"]))
    thread = next(iter(transport.threads))
    await hub.handle(say("/new", [], channel=thread, thread=True))
    await hub.handle(say("二", [], channel=thread, thread=True))
    assert "常用中文" in adapters["codex"].prompts[1]


async def test_memory_is_capped(tmp_path):
    hub, transport, adapters = four_hub(tmp_path)
    memory_file = tmp_path / "big.md"
    memory_file.write_text("长" * 20000, encoding="utf-8")
    hub.config.shared_memory_file = str(memory_file)
    hub.config.memory_max_chars = 500
    memory, _ = hub.shared_memory()
    assert len(memory) < 600 and "已截断" in memory


# ---------------------------------------------------------------- AI-to-AI calls via "@Name request"
class ScriptedAdapter:
    def __init__(self, name, replies):
        self.name = name
        self.replies = list(replies)
        self.prompts = []

    async def run(self, request, on_event):
        self.prompts.append(request.prompt)
        reply = self.replies.pop(0) if self.replies else f"{self.name} 完成"
        return TurnResult(reply, f"{self.name}-s")


def scripted_hub(tmp_path, scripts):
    hub, transport, _ = four_hub(tmp_path)
    hub.config.shared_memory_file = str(tmp_path / "none.md")
    adapters = {name: ScriptedAdapter(name, scripts.get(name, [])) for name in hub.adapters}
    hub.adapters = adapters
    return hub, transport, adapters


async def test_ai_can_call_another_ai(tmp_path):
    hub, transport, adapters = scripted_hub(tmp_path, {
        "codex": ["我写好了 cache.py。\n\n@Claude 请审查 cache.py 的并发安全\n重点看锁\n\n以上。"],
        "claude": ["审查完毕，没问题。"],
    })
    await hub.handle(say("<@1> 写个缓存", ["codex"]))
    thread = next(iter(transport.threads))
    claude_prompt = adapters["claude"].prompts[0]
    assert "Codex 在线程里 @ 了你，请你协助：\n请审查 cache.py 的并发安全\n重点看锁" in claude_prompt
    assert "【Codex】\n我写好了 cache.py。" in claude_prompt      # sees the caller's full answer
    assert "以上。" not in claude_prompt.split("请你协助：")[1]     # blank line ends the request
    assert "🔁 Codex → Claude：请审查 cache.py 的并发安全 重点看锁" in transport.texts(thread)
    assert "@名字 具体请求" in adapters["codex"].prompts[0]         # every AI is told how to call others
    # The next plain message goes to the last speaker (Claude).
    await hub.handle(say("谢谢", [], channel=thread, thread=True))
    assert len(adapters["claude"].prompts) == 2


def test_find_handoffs_parsing(tmp_path):
    hub, _, _ = scripted_hub(tmp_path, {})
    answer = ("@Claude：看下测试\n"
              "- @gemini, 查一下文档\n"
              "@Codex 不能调用自己\n"
              "邮件地址 a@claude.com 不算\n"
              "```\n@DeepSeek 代码块里的不算\n```\n"
              "@Unknown 不存在的名字\n"
              "@claude 补充一句\n"
              "@DeepSeek")
    assert hub.find_handoffs(answer, "codex") == [("claude", "看下测试\n补充一句"), ("gemini", "查一下文档")]


async def test_handoff_depth_and_count_limits(tmp_path):
    ping = ["@Claude 继续"] * 10
    pong = ["@Codex 继续"] * 10
    hub, transport, adapters = scripted_hub(tmp_path, {"codex": ping, "claude": pong})
    hub.config.max_handoff_depth = 3
    await hub.handle(say("<@1> 开始", ["codex"]))
    # user -> codex (0) -> claude (1) -> codex (2) -> claude (3, may not call further)
    assert len(adapters["codex"].prompts) == 2 and len(adapters["claude"].prompts) == 2

    hub2, transport2, adapters2 = scripted_hub(tmp_path, {
        "codex": ["@Claude a\n\n@Gemini b\n\n@DeepSeek c"]})
    hub2.config.max_handoffs_per_message = 2
    await hub2.handle(say("<@1> 分派", ["codex"]))
    thread = next(iter(transport2.threads))
    assert adapters2["claude"].prompts and adapters2["gemini"].prompts and not adapters2["deepseek"].prompts
    assert any("已达上限" in t for t in transport2.texts(thread))


async def test_failed_turn_makes_no_handoff(tmp_path):
    hub, transport, adapters = scripted_hub(tmp_path, {})

    async def broken(request, on_event):
        raise AdapterError("quota")
    adapters["codex"].run = broken
    await hub.handle(say("<@1> 开始", ["codex"]))
    assert not adapters["claude"].prompts


# ---------------------------------------------------------------- slash commands and Discord bot names
async def test_slash_commands(tmp_path):
    hub, transport, adapters = four_hub(tmp_path)
    hub.config.shared_memory_file = str(tmp_path / "none.md")
    await hub.handle(say("<@1> 任务", ["codex"]))
    thread = next(iter(transport.threads))
    common = dict(user_id=OPERATOR, guild_id=GUILD, author_name="op")
    listing = await hub.slash_command(channel_id=1, in_thread=False, name="list", **common)
    assert "<#%d>" % thread in listing
    assert "白名单" in await hub.slash_command(**{**common, "user_id": 42}, channel_id=1, in_thread=False, name="list")
    assert "已记住 #1" in await hub.slash_command(channel_id=thread, in_thread=True, name="remember", arg="画像：常用中文", **common)
    assert "#1 [用户画像] 常用中文" in await hub.slash_command(channel_id=1, in_thread=False, name="memory", **common)
    assert "新会话" in await hub.slash_command(channel_id=thread, in_thread=True, name="new", **common)
    assert "任务线程里用" in await hub.slash_command(channel_id=1, in_thread=False, name="new", **common)
    assert "当前没有正在运行" in await hub.slash_command(channel_id=thread, in_thread=True, name="stop", **common)
    assert "线程已同步删除" in await hub.slash_command(channel_id=1, in_thread=False, name="delete", arg="1", **common)


async def test_handoff_by_discord_name_and_mention(tmp_path):
    hub, transport, adapters = scripted_hub(tmp_path, {
        "codex": ["写完了。\n\n@小帮手(工程部门)201 请审查\n\n<@301> 请补测试"]})
    hub.register_bot("claude", 201, "小帮手(工程部门)201")
    hub.register_bot("gemini", 301, "小帮手(测试部门)301")
    await hub.handle(say("<@1> 写代码", ["codex"]))
    assert "请审查" in adapters["claude"].prompts[0] and "请补测试" in adapters["gemini"].prompts[0]
    assert "Claude（Discord：小帮手(工程部门)201）" in adapters["codex"].prompts[0]


def test_alias_resolution_tolerates_model_spellings(tmp_path):
    hub, _, _ = scripted_hub(tmp_path, {})
    hub.register_bot("codex", 1001, "小帮手01")
    hub.register_bot("claude", 1002, "小帮手(工程部门)201")
    hub.register_bot("gemini", 1003, "小帮手(测试部门)301")
    cases = {
        "小帮手01（Codex）": "codex",            # trailing full-width note
        "小帮手（工程部门）201": "claude",        # full-width parentheses inside the name
        "小帮手(测试部门)301": "gemini",
        "Gemni": "gemini",                      # typo
        "CLAUDE": "claude",
        "1003": "gemini",                       # bare id from <@1003>
        "小帮手99": None,
        "Gem": None,                            # too short to guess
        "Bob": None,
    }
    for token, expected in cases.items():
        assert hub.resolve_alias(token) == expected, token
    answer = "@小帮手01（Codex） 破冰\n\n@Gemni 第二意见"
    assert [t for t, _ in hub.find_handoffs(answer, "deepseek")] == ["codex", "gemini"]


def test_single_instance_lock(tmp_path):
    from companion.hub.__main__ import single_instance
    first = single_instance(tmp_path / "hub.lock")
    try:
        with pytest.raises(SystemExit, match="已经在运行"):
            single_instance(tmp_path / "hub.lock")
    finally:
        first.close()
    single_instance(tmp_path / "hub.lock").close()   # free again once the first hub exits
