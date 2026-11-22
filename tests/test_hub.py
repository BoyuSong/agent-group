import asyncio
import json
from pathlib import Path
import sys
import textwrap

import pytest

from companion.hub.adapters import AdapterError, AgentEvent, CodexAdapter, TurnRequest, TurnResult
from companion.hub.adapters import codex as codex_module
from companion.hub.adapters.process import scrub_environment
from companion.hub.config import HubConfig
from companion.hub.core import Attachment, Hub, Incoming
from companion.hub.mathrender import MathPart, MathRenderer, split_math
from companion.hub.store import TaskStore
from companion.hub.text import split_message, thread_name


OPERATOR = 111
GUILD = 999


# ---------------------------------------------------------------- math / text
@pytest.mark.parametrize("text, formulas", [
    (r"Area $x^2$ and \[\frac{1}{2}\].", ["x^2", r"\frac{1}{2}"]),
    ("$$a+b=c$$", ["a+b=c"]),
    (r"\(x+y\)", ["x+y"]),
    ("```latex\n$x$\n``` and `$y$`", []),
    ("~~~latex\n$x$\n~~~", []),
    ("Costs $20 and $30.", []),
    (r"Escaped \$x\$ and unfinished $x", []),
    ("plain text", []),
])
def test_split_math_matches_cc_connect(text, formulas):
    parts = split_math(text)
    assert "".join(p.raw if p.formula else p.text for p in parts) == text
    assert [p.formula for p in parts if p.formula] == formulas


def test_split_math_caps_formula_count():
    parts = split_math(" ".join(f"$x_{i}$" for i in range(20)))
    assert len([p for p in parts if p.formula]) == 12


async def test_math_renderer_missing_keeps_text():
    renderer = MathRenderer("missing-node-executable", __file__)
    assert [p.text for p in await renderer.prepare("Result $x^2$.")] == ["Result $x^2$."]


def test_split_message_respects_limit_and_reopens_fences():
    body = "intro\n```python\n" + "\n".join(f"print({i})" for i in range(400)) + "\n```\nend"
    chunks = split_message(body, limit=500)
    assert len(chunks) > 1
    assert all(len(c) <= 500 for c in chunks)
    for chunk in chunks:
        assert chunk.count("```") % 2 == 0
    assert "".join(chunks).count("print(") == 400


def test_split_message_hard_cuts_long_lines():
    chunks = split_message("x" * 5000, limit=1000)
    assert "".join(chunks) == "x" * 5000 and all(len(c) <= 1000 for c in chunks)


def test_thread_name_strips_mentions():
    assert thread_name("<@123> 修一下  登录\nbug", "me") == "修一下 登录 bug"
    assert thread_name("<@123>", "me") == "task me"


# ---------------------------------------------------------------- codex adapter
def test_codex_args_new_and_resume(tmp_path):
    adapter = CodexAdapter(model="gpt-x", reasoning_effort="high")
    new = adapter.build_args(TurnRequest("hi", None, tmp_path))
    assert new[:2] == ["exec", "--skip-git-repo-check"]
    assert ["--sandbox", "workspace-write"] == new[2:4]
    assert new[-4:] == ["--json", "--cd", str(tmp_path), "-"]
    resume = adapter.build_args(TurnRequest("hi", "tid-1", tmp_path, images=[tmp_path / "a.png"]))
    assert resume[:3] == ["exec", "resume", "--skip-git-repo-check"]
    assert "--sandbox" not in resume and "--cd" not in resume
    assert 'sandbox_mode="workspace-write"' in resume
    assert resume[-5:] == ["tid-1", "--image", str(tmp_path / "a.png"), "--json", "-"]
    assert "--dangerously-bypass-approvals-and-sandbox" in CodexAdapter(mode="yolo").build_args(TurnRequest("x", None, tmp_path))


FAKE_CODEX = textwrap.dedent("""
    import json, sys
    prompt = sys.stdin.read()
    events = [
        {"type": "thread.started", "thread_id": "thread-42"},
        {"type": "turn.started"},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "先看看文件"}},
        {"type": "item.started", "item": {"type": "command_execution", "command": "dir"}},
        {"type": "item.completed", "item": {"type": "command_execution", "status": "completed", "exit_code": 0, "aggregated_output": "ok"}},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "回答：" + prompt}},
    ]
    mode = sys.argv[1]
    if mode == "fail":
        events.append({"type": "turn.failed", "error": {"message": "quota exceeded"}})
    elif mode == "ok":
        events.append({"type": "turn.completed"})
    for e in events:
        print(json.dumps(e, ensure_ascii=False), flush=True)
    print("garbage line")
    sys.exit(3 if mode == "crash" else 0)
""")


@pytest.fixture
def fake_codex(tmp_path, monkeypatch):
    script = tmp_path / "fake_codex.py"
    script.write_text(FAKE_CODEX, encoding="utf-8")
    monkeypatch.setattr(codex_module, "find_codex", lambda command=None: sys.executable)

    def make(mode):
        adapter = CodexAdapter()
        adapter.build_args = lambda request: [str(script), mode]
        return adapter
    return make


async def test_codex_run_parses_stream(fake_codex, tmp_path):
    events = []

    async def sink(event):
        events.append(event)
    result = await fake_codex("ok").run(TurnRequest("你好", None, tmp_path), sink)
    assert result == TurnResult("回答：你好", "thread-42")
    assert [e.kind for e in events] == ["thinking", "tool_use", "tool_result"]
    assert events[1].content == "dir" and events[2].success is True


async def test_codex_run_reports_failures(fake_codex, tmp_path):
    async def sink(event):
        pass
    with pytest.raises(AdapterError, match="quota exceeded"):
        await fake_codex("fail").run(TurnRequest("x", None, tmp_path), sink)
    with pytest.raises(AdapterError, match="退出码 3"):
        await fake_codex("crash").run(TurnRequest("x", None, tmp_path), sink)


def test_scrub_environment_removes_hub_secrets(monkeypatch):
    monkeypatch.setenv("DISCORD_CODEX_BOT_TOKEN", "secret")
    monkeypatch.setenv("OPENAI_API_KEY", "keep")
    env = scrub_environment({"EXTRA": "1"})
    assert "DISCORD_CODEX_BOT_TOKEN" not in env and env["OPENAI_API_KEY"] == "keep" and env["EXTRA"] == "1"


# ---------------------------------------------------------------- hub core
class FakeTransport:
    def __init__(self):
        self.next_id = 5000
        self.sent = []      # (agent, channel, text)
        self.images = []
        self.edits = []
        self.reactions = []
        self.threads = {}   # thread_id -> (agent, parent)
        self.deleted = []
        self.owned = True
        self.fail_delete = False

    def _id(self):
        self.next_id += 1
        return self.next_id

    async def create_thread(self, agent, channel_id, message_id, name):
        thread = self._id()
        self.threads[thread] = (agent, channel_id, name)
        return thread

    async def send(self, agent, channel_id, text):
        self.sent.append((agent, channel_id, text))
        return self._id()

    async def send_image(self, agent, channel_id, data, filename):
        self.images.append((agent, channel_id, data))
        self.sent.append((agent, channel_id, "<image>"))

    async def edit(self, agent, channel_id, message_id, text):
        self.edits.append(text)

    async def react(self, agent, channel_id, message_id, emoji):
        self.reactions.append(emoji)

    async def delete_thread(self, agent, thread_id):
        if self.fail_delete:
            raise RuntimeError("Missing Permissions")
        if self.owned:
            self.deleted.append(thread_id)
        return self.owned

    def texts(self, channel=None):
        return [t for _, c, t in self.sent if channel is None or c == channel]


class FakeAdapter:
    name = "codex"

    def __init__(self):
        self.requests = []
        self.gate: asyncio.Event | None = None
        self.reply = "完成"
        self.error = None

    async def run(self, request, on_event):
        self.requests.append(request)
        await on_event(AgentEvent("tool_use", "pytest -q", tool="Bash"))
        if self.gate:
            await self.gate.wait()
        if self.error:
            raise self.error
        return TurnResult(self.reply, f"sess-{len(self.requests)}")


def make_hub(tmp_path, math=None):
    config = HubConfig.model_validate({
        "work_dir": str(tmp_path),
        "shared_memory_file": str(tmp_path / "no-shared-memory.md"),
        "agents": {"codex": {"adapter": "codex", "display_name": "Codex", "token_env": "DISCORD_CODEX_BOT_TOKEN"}},
    })
    transport = FakeTransport()
    adapter = FakeAdapter()
    hub = Hub(config, TaskStore(":memory:"), {"codex": adapter}, transport,
              math or MathRenderer(None, None), {OPERATOR}, GUILD)
    return hub, transport, adapter


_ids = iter(range(10_000, 1_000_000))


def msg(content, *, channel=1, thread=False, mention=True, author=OPERATOR, attachments=None, guild=GUILD):
    return Incoming(message_id=next(_ids), author_id=author, author_name="op", content=content,
                    channel_id=channel, guild_id=guild, in_thread=thread, parent_channel_id=1 if thread else None,
                    mentioned_agents=["codex"] if mention else [], attachments=attachments or [])


async def start_task(hub, transport, text="<@1> 写个脚本"):
    await hub.handle(msg(text))
    return next(iter(transport.threads))


async def test_mention_in_channel_opens_thread_and_resumes_session(tmp_path):
    hub, transport, adapter = make_hub(tmp_path)
    thread = await start_task(hub, transport)
    assert transport.threads[thread][2] == "写个脚本"
    assert adapter.requests[0].session_id is None
    assert adapter.requests[0].prompt == "（你是 Codex，在 Discord 任务线程中。）\n\n写个脚本"
    assert transport.texts(thread)[-1] == "完成"
    assert transport.edits[-1].startswith("✅ **Codex**")
    # follow-up in the thread needs no mention and resumes Codex's own session
    await hub.handle(msg("再加测试", channel=thread, thread=True, mention=False))
    assert adapter.requests[1].session_id == "sess-1"
    assert hub.store.session(hub.store.by_thread(thread).id, "codex") == "sess-2"


async def test_ignores_strangers_other_guilds_duplicates_and_unmentioned(tmp_path):
    hub, transport, adapter = make_hub(tmp_path)
    await hub.handle(msg("hi", author=222))
    await hub.handle(msg("hi", guild=123))
    await hub.handle(msg("hi", mention=False))
    await hub.handle(msg("hi", guild=None))
    assert not adapter.requests and not transport.sent
    m = msg("hi")
    await hub.handle(m)
    await hub.handle(m)  # the same message seen by a second bot client
    assert len(adapter.requests) == 1


async def test_errors_are_reported_in_thread(tmp_path):
    hub, transport, adapter = make_hub(tmp_path)
    adapter.error = AdapterError("Codex 退出码 1")
    thread = await start_task(hub, transport)
    assert transport.texts(thread)[-1] == "❌ Codex 退出码 1"
    assert hub.store.session(hub.store.by_thread(thread).id, "codex") is None


async def test_timeout_aborts_turn(tmp_path):
    hub, transport, adapter = make_hub(tmp_path)
    hub.config.agents["codex"].timeout = 0.05
    adapter.gate = asyncio.Event()
    thread = await start_task(hub, transport)
    assert "超过" in transport.texts(thread)[-1]


async def test_new_resets_context_but_keeps_thread(tmp_path):
    hub, transport, adapter = make_hub(tmp_path)
    thread = await start_task(hub, transport)
    await hub.handle(msg("/new", channel=thread, thread=True, mention=False))
    assert "新会话" in transport.texts(thread)[-1]
    await hub.handle(msg("继续", channel=thread, thread=True, mention=False))
    assert adapter.requests[-1].session_id is None
    assert len(transport.threads) == 1


async def test_list_and_delete_sync_thread(tmp_path):
    hub, transport, adapter = make_hub(tmp_path)
    thread = await start_task(hub, transport)
    task = hub.store.by_thread(thread)
    await hub.handle(msg("/list"))
    assert f"#{task.id} <#{thread}>" in transport.texts(1)[-1]
    await hub.handle(msg("/delete 1", channel=thread, thread=True, mention=False))
    assert "回主频道" in transport.texts(thread)[-1]
    await hub.handle(msg("/delete 1"))
    assert "线程已同步删除" in transport.texts(1)[-1]
    assert transport.deleted == [thread] and hub.store.get(task.id) is None


async def test_delete_protects_foreign_threads_and_reports_failures(tmp_path):
    hub, transport, adapter = make_hub(tmp_path)
    await start_task(hub, transport)
    transport.owned = False
    await hub.handle(msg("/delete 1"))
    assert "已保留" in transport.texts(1)[-1] and not transport.deleted
    await start_task(hub, transport, "<@1> 第二个")
    transport.fail_delete = True
    await hub.handle(msg("/delete 1"))
    assert "手动删除" in transport.texts(1)[-1]


async def test_delete_disabled_keeps_thread(tmp_path):
    hub, transport, adapter = make_hub(tmp_path)
    hub.config.delete_thread_on_session_delete = False
    await start_task(hub, transport)
    await hub.handle(msg("/delete 1"))
    assert not transport.deleted


async def test_stop_cancels_running_turn_and_queue_marks_busy(tmp_path):
    hub, transport, adapter = make_hub(tmp_path)
    adapter.gate = asyncio.Event()
    first = asyncio.create_task(hub.handle(msg("<@1> 长任务")))
    await asyncio.sleep(0.05)
    thread = next(iter(transport.threads))
    second = asyncio.create_task(hub.handle(msg("排队", channel=thread, thread=True, mention=False)))
    await asyncio.sleep(0.05)
    assert transport.reactions == ["⏳"]
    await hub.handle(msg("/delete 1"))
    assert "正在运行" in transport.texts(1)[-1]
    await hub.handle(msg("/stop", channel=thread, thread=True, mention=False))
    await first
    assert any(e.startswith("⏹ 已停止") for e in transport.edits)
    adapter.gate.set()
    await second
    assert transport.texts(thread)[-1] == "完成"


async def test_attachments_are_staged(tmp_path):
    hub, transport, adapter = make_hub(tmp_path)

    def saver(data):
        async def save(path):
            Path(path).write_bytes(data)
        return save
    files = [Attachment("../evil name.txt", 3, "text/plain", saver(b"abc")),
             Attachment("pic.png", 3, "image/png", saver(b"png")),
             Attachment("huge.bin", 10**9, "application/octet-stream", saver(b""))]
    await hub.handle(msg("<@1> 看看", attachments=files))
    request = adapter.requests[0]
    assert len(request.images) == 1 and request.images[0].read_bytes() == b"png"
    assert "附件已保存" in request.prompt and "evil_name.txt" in request.prompt and "huge" not in request.prompt
    assert all(tmp_path in p.parents for p in request.images)


class FakeMath:
    async def prepare(self, text):
        return [MathPart(text="前文 "), MathPart(formula="x^2", raw="$x^2$", image=b"\x89PNG\r\n\x1a\nfake"),
                MathPart(text=" 后文")]


async def test_deliver_interleaves_formula_images(tmp_path):
    hub, transport, adapter = make_hub(tmp_path, math=FakeMath())
    thread = await start_task(hub, transport)
    assert [t.strip() for t in transport.texts(thread)[-3:]] == ["前文", "<image>", "后文"]


def test_escape_percent_in_formulas():
    from companion.hub.mathrender import escape_percent
    assert escape_percent(r"\times 100%") == r"\times 100\%"
    assert escape_percent(r"100\%") == r"100\%"            # already escaped
    assert escape_percent("a \\\\% b") == "a \\\\\\% b"      # "\\" is a line break, so the % is still bare
    assert escape_percent("x^2") == "x^2"
