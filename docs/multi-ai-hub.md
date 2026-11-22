# 多 AI 协同 Hub 设计（草案）

目标：同一个任务对话（Discord 线程）里可以 @ 四个 AI（Codex、Claude、Gemini、DeepSeek），AI 之间也能互相调用；保留现有 Codex + Discord（cc-connect 定制版）的使用体验。

## 1. 现状盘点

### 1.1 Codex + Discord：cc-connect v1.5.0 定制版

位置：`D:\Documents\Codex\2026-10-14\ze\outputs\cc-connect`（源码在 `..\work\cc-connect-src`，补丁 `math-update.patch`）

| 特性 | 实现位置 | 迁移方式 |
|---|---|---|
| 每个会话一个 Discord 线程（`thread_isolation`） | Go，platform/discord | 用 Python 重写，设计照搬 |
| 删除会话时同步删除机器人线程，只删自己建的、且不被其他会话共用的线程 | Go 补丁 | 重写，保留三条保护规则 |
| 公式转图片：`$..$`/`$$..$$`/`\(..\)`/`\[..\]` → 本地 MathJax+Sharp PNG，按原文顺序穿插发送，跳过代码块和金额，失败时保留原文 | `math-renderer/render.cjs`（Node） | **直接复用 render.cjs**，Python 只移植切分逻辑 |
| `/new` `/list` `/delete` 会话命令 | Go core | 重写 |
| 只允许指定用户（`allow_from`）、`group_reply_all=false` | 配置 | 合并到 operator 白名单 |
| 紧凑进度显示（`progress_style=compact`），关闭逐字预览 | Go | 重写为“一条进度消息原地编辑” |
| Token 用 DPAPI 加密存储（`token.dpapi`），启动时解密进环境变量 | setup.ps1 / start.ps1 | 复用脚本思路 |
| Codex 以 `full-auto` 模式运行，工作目录 `D:/works`，按会话 ID 续接 | agent/codex | 写成 CLI 适配器 |

cc-connect 自带的多机器人中继（`/bind` 加 `cc-connect relay send --to X`）**已经能让多个 agent 在同一群聊互相调用**，但有以下问题：
- Discord 平台没有实现 `RelayGroupVisibilityTarget`（目前只有 Feishu 实现），所以中继消息会落到主频道，而不是当前任务线程。
- 中继超时固定 120 秒，不够编码类任务用。
- 绑定按 chatID 保存，和线程隔离配合得不好。
- 每加一个功能都要维护 Go 补丁，跟进上游升级时还要重新打补丁（说明文档里已经提到这一点）。

### 1.2 小帮手（Python）

| 模块 | 价值 | 处理 |
|---|---|---|
| `collaboration/protocol.py` `Envelope` | 有 job_id/task_id/step/expires_at，可以防死循环、处理过期，且有严格校验 | **保留**，作为 AI 间调用协议；加 `thread_id`、`depth` |
| `collaboration/hub.py` `JobMailbox`/`DiscordHub` | 按任务分邮箱、限制并发、隔离人类审批 | **保留思路**，改成以线程为单位 |
| `collaboration/discord.py` | 用 Bot 身份校验、按白名单把人类消息转成 `OperatorMessage`（模型文本永远进不了命令分支） | **保留这条安全边界**；REST 轮询改成 Gateway（建线程、实时响应都需要） |
| `collaboration/workflow.py` | 主管分派、max_dispatches 预算 | 保留为“coordinator”这一种调用者 |
| `core/agent.py` + `models/*` + `tools/*` | API 型 agent（DeepSeek Web、OpenAI Coding）及其工具 | **原样保留**，作为一种适配器（`api`） |
| `tools/approval.py` | 人类批准流程 | 保留，CLI agent 的权限请求也走这里 |
| `config/agents.yaml` 结构 | 角色 → 模型、token_env、tools、prompt | 扩展 `kind: api | cli` |
| 每个角色一个独立 Discord Bot | 和 cc-connect 一致 | 保留 |
| 单独的通信频道（bus channel） | 内部交接和用户对话分开 | **改成**：交接结果以摘要形式发到任务线程，完整 Envelope 只保存在本地 |

## 2. 推荐架构

在小帮手里用 Python 新写一个统一 Hub，**不再依赖 cc-connect 的 Go 二进制**。cc-connect 当作参考实现和回退方案，保留不动。

```mermaid
flowchart LR
  U[用户] -->|"@Codex / @Claude / @Gemini / @DeepSeek"| T[Discord 任务线程]
  T --> G[DiscordGateway：每个 AI 一个 Bot]
  G --> H[Hub：线程 = Task，管理会话、路由、预算]
  H --> A1[CliAdapter: codex]
  H --> A2[CliAdapter: claude]
  H --> A3[CliAdapter: antigravity（agy）]
  H --> A4[ApiAdapter: deepseek]
  A1 & A2 & A3 -->|"MCP 工具 ask_agent"| H
  A4 -->|"函数工具 ask_agent"| H
  H --> R[MathRenderer: render.cjs]
  H --> S[(SQLite：线程↔各 AI 会话 ID、Envelope 日志)]
```

### 2.0 四个 AI 与计费

四个 AI 地位平等，每个用自己的 Discord Bot，都能在同一个任务线程里被 @，也能互相调用。CLI 类都用**订阅账号登录**，从订阅额度里扣，不按 token 计费；只有 DeepSeek 没有订阅，只能按量付费。

| AI | 接入方式 | 登录 / 计费 | 擅长、默认用途 |
|---|---|---|---|
| Codex | `codex exec --json`（P1 已完成） | ChatGPT Plus/Pro 订阅登录（`~/.codex`），每 5 小时和每周有额度上限 | 编码、改项目、跑测试 |
| Claude | `claude -p --output-format stream-json` | Claude Pro/Max 订阅登录，计入订阅额度 | 编码、审查、长上下文分析 |
| Gemini | **Antigravity CLI `agy -p --output-format json`**（Gemini CLI 已于 2026-06-18 停止服务个人和 AI Pro 账户） | Google AI Pro/Ultra 订阅，账号凭据缓存在本机；不订阅的话，可退回付费或免费的 Gemini API Key | 搜索、多模态、第二意见 |
| DeepSeek | API（复用现有 `core/agent.py`、DeepSeek provider 及网页/搜索工具） | 按量付费，没有订阅；`DEEPSEEK_API_KEY` | 便宜的辅助模型：查资料、摘要、草稿 |

注意：原来 小帮手 里的 OpenAI Coding agent（`CODING_API_KEY`）按 API 计费，和 ChatGPT 订阅是分开的。Hub 里的编码任务交给订阅登录的 Codex 或 Claude，这样不额外花钱。

### 2.1 核心概念
- **Task = 一个 Discord 线程**。线程里每个 AI 各有自己的原生会话 ID（Codex thread id、Claude session id……），保存在 `task_sessions(thread_id, agent, session_id)`。所以“同一个对话栏呼叫不同 AI”时，每个 AI 都有连续的上下文。
- **共享上下文**：被 @ 的 AI 收到用户消息时，Hub 会附上“自它上次发言以来线程里其他 AI 的输出摘要”。这样不需要把全部历史塞进去，各 AI 也知道别人说过什么。
- **Adapter 接口**（参考 cc-connect 的 `Agent`/`AgentSession`）：
  ```python
  class AgentAdapter(Protocol):
      name: str
      async def run(self, prompt: str, *, session_id: str | None, cwd: Path,
                    env: dict, on_event: Callable[[AgentEvent], Awaitable]) -> AgentResult
      # AgentEvent: progress / tool_use / permission_request / text
      # AgentResult: text, session_id（用于续接）, files
  ```
  - `CodexAdapter`：`codex exec --json`，用 `resume <id>` 续接，对应原来的 `full-auto` 模式。
  - `ClaudeCodeAdapter`：`claude -p --output-format stream-json --resume <id>`。
  - `AntigravityAdapter`：`agy -p --output-format json`（或 `stream-json`，用来显示进度），用返回的 `conversation_id` 续接。已知问题：stdout 不是终端时，`agy -p` 可能丢掉输出（[google-antigravity/antigravity-cli#76](https://github.com/google-antigravity/antigravity-cli/issues/76)）。实现时先实测；必要时改走 `agy acp`，或者给它一个伪终端（Windows 上用 ConPTY / `pywinpty`）。
  - `DeepSeekAdapter`（API 类）：包装现有 `core/agent.py` 和 DeepSeek provider，沿用网站 Bot 的搜索和网页工具；会话历史由 Hub 保存（API 本身没有服务端会话 ID）。
  - CLI 的具体参数实现时对照 cc-connect `agent/*` 的源码确认，那里已经处理过版本差异。cc-connect 有 claudecode 的实现，但没有 Antigravity 的，这部分需要自己实测。
  - 所有 CLI 子进程都要由**基础解释器**启动：venv 启动器作为祖先进程时，Codex 会报「拒绝访问」（见 `scripts/hub-start.ps1`）。

### 2.2 AI 之间互相调用

**已实现（文本 @ 方式）**：AI 在回答里单独起一行写 `@名字 请求`（名字为 display_name 或 agent 名，大小写不限；代码块里的不算），Hub 在线程里显示 `🔁 甲 → 乙：请求`，再让乙回答；乙通过共享上下文看到甲的完整回答。限制：调用链最多 `max_handoff_depth`（默认 3）层，每条用户消息最多 `max_handoffs_per_message`（默认 6）次；`/stop` 会中止整条链。每个 AI 的输入开头都会告诉它可以 @ 谁、怎么 @。

**共享记忆**：`config/shared_memory.md`（手写：用户画像、常用操作、协作约定）+ `/remember` 条目，所有 AI 共享；每个 AI 在新会话开始、或记忆内容变化后收到一次。

以下 MCP 方案是后续增强（让 AI 在回合中途同步拿到对方的结果，而不是回合结束后才转交）：
- Hub 在本地起一个 **MCP server**（stdio 或 localhost HTTP），提供工具 `ask_agent(to, message)` 和 `list_agents()`。Codex 和 Claude Code 都支持挂 MCP；Antigravity CLI 沿用了 Gemini CLI 的扩展机制，MCP 支持在实现时确认。DeepSeek 不经过 MCP，而是由 Hub 直接把 `ask_agent` 注册成它的函数工具。启动子进程时通过环境变量注入 `HELPER_THREAD_ID` 和 `HELPER_CALL_TOKEN`（一次性令牌，绑定当前线程和调用深度）。
- 不支持 MCP 的 agent 用兜底命令：`python -m companion.call --to claude "..."`，和 cc-connect 的 `relay send` 等价。
- 调用会被包成 `Envelope`，由 Hub 检查：深度 ≤ 3、单个任务内调用总数 ≤ `max_dispatches`、过期时间、不能调用自己、目标 agent 存在。被调用方的回答**作为数据**返回，不当作指令。
- 线程里可见：显示 `🔁 Codex → Claude：<请求摘要>`，以及 Claude 以自己 Bot 身份发出的回答。这对应 cc-connect 的 `visibility=summary`，但会正确落在当前线程里。
- 超时可按 agent 配置（编码类默认 15 分钟）。等待超时不会杀掉被调用方的进程，这一点沿用 cc-connect 的语义。

### 2.3 Discord 层（保留原有特征）
- 在主频道 @ 任意一个 AI，就新建线程（Task），后续在线程里直接 @ 别的 AI；线程内没 @ 任何 AI 时，默认交给上一个发言的 AI。
- `/new` `/list` `/delete`；删除时同步删除线程，规则和 cc-connect 补丁一致：只删本 Bot 建的线程，线程还有其他会话时保留，删除失败给出警告。
- 公式：`MathRenderer` 调用 `math-renderer/node.exe render.cjs`，限制条件沿用原来的（每条最多 12 个公式、每个最多 6000 字符、超时 20 秒，跳过代码块和金额）。
- 进度：每个 AI 一条“进度消息”原地编辑（工具调用计数、当前步骤），结束后替换成最终回答。
- 权限：CLI 的权限请求走 `tools/approval.py`，在线程里给出 approve/deny；只有白名单用户的消息能变成审批决定（保留 `OperatorMessage` 这条边界）。
- Token：每个 Bot 的 token 用 DPAPI 保存，例如 `secrets/<agent>.dpapi`，启动脚本负责解密。

### 2.4 配置示例（config/hub.yaml）
```yaml
agents:
  codex:                 # P1 已完成
    adapter: codex
    display_name: Codex
    token_env: DISCORD_CODEX_BOT_TOKEN
    mode: full-auto
  claude:
    adapter: claudecode
    display_name: Claude
    token_env: DISCORD_CLAUDE_BOT_TOKEN
    permission_mode: acceptEdits
  gemini:
    adapter: antigravity # agy；Google AI Pro 订阅登录
    display_name: Gemini
    token_env: DISCORD_GEMINI_BOT_TOKEN
  deepseek:
    adapter: deepseek    # API，按量计费；复用 models.yaml 的 DeepSeek 配置和网站工具
    display_name: DeepSeek
    token_env: DISCORD_DEEPSEEK_BOT_TOKEN
    model_role: web
    tools: [search_web, read_webpage, browse_webpage, extract_webpage]
routing:
  max_call_depth: 3
  max_calls_per_task: 8
  default_in_thread: last_speaker
```

## 3. 目录
```
src/companion/hub/
  core.py               # Hub：路由、命令、进度、公式发送（P1）
  store.py              # SQLite：任务↔线程、各 AI 会话 ID（P1）
  discord_gateway.py    # discord.py，每个 AI 一个 Bot（P1）
  mathrender.py text.py config.py __main__.py
  adapters/             # base.py, process.py, codex.py（P1）；claudecode.py, antigravity.py, deepseek.py（P2）
  interop/              # mcp_server.py, call_cli.py（P3，AI 互调）
src/companion/collaboration/  # 保留：protocol.Envelope 等
src/companion/core/ models/ tools/   # 保留：DeepSeek API agent 与工具
```

## 4. 分阶段
1. **P1（已完成）**：Adapter 接口 + CodexAdapter + Discord Gateway（线程隔离、/new /list /delete /stop、线程同步删除、公式图片、紧凑进度、DPAPI 启动脚本）。验收标准：能替代现在的 cc-connect 日常使用。还没在真实 Discord 上实测。
2. **P2（代码已完成）**：ClaudeCodeAdapter、AntigravityAdapter、DeepSeekAdapter；一条消息 @ 多个 AI 时按顺序依次回答；共享上下文：每个 AI 收到自它上次回答以来其他人的发言（单条和总长都有上限，`/new` 之后旧内容不再带入）。DeepSeek 已用真实 API 验证；Claude 和 Antigravity 目前只用模拟进程测试，等装好独立 CLI 后再实测。
3. **P3**：MCP `ask_agent` + `companion.call` 兜底，深度/预算/可见性控制。
4. **P4**：审批联通、迁移旧会话（可选）。

## 5. 待定
- Antigravity CLI 无界面调用时的输出问题，以及 MCP 支持（P2 开始时实测）。
- 是否把 Envelope 日志从 bus 频道改为只存本地，线程里只显示摘要。
- 订阅额度用完时的处理：在线程里提示，或者自动换另一个 AI。
