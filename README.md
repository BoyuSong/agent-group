# AI Companion

当前仓库实现的是 **云端多模型 Agent Core**：主管、Coding（编码与系统操作）、网站三个启用的功能 Bot，第四个 Agent 用途待定。每个启用角色使用独立 Discord Bot，支持用户直接调度和主管按需分派；Coding 可修改代码并调用本机开发工具验证，也能查询系统状态、下载、删除和恢复文件。按用户当前设置，Coding 操作自动执行并记录日志。内部任务数据使用独立 Discord 频道，默认全部使用云端模型。

网站 Bot 使用 DeepSeek Flash 调用独立搜索、普通网页读取、Chromium 渲染及目标字段提取工具。搜索后端复用已有 OpenAI 模型与 Key。安装、使用和测试见 [Agent 开发说明](README1.md)，角色配置和新增 Bot 见 [Discord 多模型设计](docs/cloud-multi-agent.md)。

## 多 AI 协同 Hub（`companion.hub`）

Codex、Claude、Gemini、DeepSeek 四个 AI 在同一个 Discord 任务线程里协作：你可以在线程里 @ 任意一个，它们之间也能互相 @ 调用。每个 AI 用自己的 Discord Bot，并保留各自的原生会话（续接上下文）。设计说明见 [docs/multi-ai-hub.md](docs/multi-ai-hub.md)。它取代了原来基于 cc-connect 的 Codex + Discord 方案，并保留了原有特征：一个任务一个线程、删除任务时同步删除线程、公式转图片、紧凑进度。

| AI | 接入方式 | 计费 |
|---|---|---|
| Codex | `codex exec --json`（Codex CLI） | ChatGPT 订阅登录 |
| Claude | `claude -p --output-format stream-json`（Claude Code CLI） | Claude Pro/Max 订阅登录（启动时去掉 `ANTHROPIC_API_KEY`，不走 API 计费） |
| Gemini | `agy`（Antigravity CLI；Gemini CLI 已于 2026-06 停止服务个人账户） | Google AI 订阅登录 |
| DeepSeek | API，复用本仓库的 Agent、DeepSeek 接口和网页工具 | `DEEPSEEK_API_KEY` 按量付费（`search_web` 另走 `CODING_API_KEY`） |

### 安装

1. Python 3.12 及以上，**不要用 Microsoft Store 版**（从它启动的 Codex 会报「拒绝访问」）。建立虚拟环境并安装依赖：
   ```powershell
   py -3.15 -m venv .venv
   $env:PYYAML_FORCE_LIBYAML = "0"   # 没有 C++ 编译器时让 PyYAML 走纯 Python 版
   .venv\Scripts\python.exe -m pip install -e ".[dev,browser]"
   ```
2. 安装并登录三个 CLI（各自交互登录一次，凭据缓存在本机）：Codex CLI、Claude Code（`claude auth login`，选订阅账号）、Antigravity CLI（运行 `agy`，选 Google OAuth）。
3. 公式图片需要 `tools/math-renderer`（MathJax + Sharp）：在该目录执行 `npm install`；未安装时启动脚本会改用 cc-connect 目录下的渲染器，都没有则公式保留原文。

### 配置

- 在 Discord Developer Portal 为每个 AI 建一个 Bot，打开 **Message Content Intent**，邀请进同一个服务器。
- 保存 Token（DPAPI 加密到 `secrets\<名字>.dpapi`，只有当前 Windows 用户能解开）：
  ```powershell
  .\hub_setup.bat codex
  .\hub_setup.bat claude
  .\hub_setup.bat gemini
  .\hub_setup.bat deepseek
  ```
  也可以把 `DISCORD_<名字>_BOT_TOKEN` 写进 `.env`（见 `.env.example`）。
- `.env` 里设置 `DISCORD_OPERATOR_IDS`（允许使用的 Discord 用户 ID，逗号分隔），可选 `DISCORD_GUILD_ID`（只响应这个服务器）。
- `config/hub.yaml`：各 AI 的适配器、工作目录（默认 `D:/works`）、权限模式、超时。Claude 默认 `acceptEdits`、Gemini 默认 `accept-edits`：能改文件，但无界面时需要批准的命令会被拒绝；要放开见文件内注释。
- 共享记忆：把 `config/shared_memory.example.md` 复制为 `config/shared_memory.md`，写用户画像、常用操作和协作约定。所有 AI 共享，改完不用重启；不要写机密（会发给四家服务商）。

### 启动

双击 `start_hub.bat`。它会解密 Token、找到公式渲染器，并**直接用基础解释器**启动 Hub（从 `.venv\Scripts\python.exe` 这个启动器启动时，Codex 会报「拒绝访问」）。同一时间只能运行一个 Hub，第二个会提示已在运行并退出。

### 使用

- 在频道里 @ 一个 AI 写任务 → 自动建任务线程；线程里直接发消息交给上一个回答的 AI，@ 别的 AI 换人；一条消息 @ 多个 AI 则依次回答，后面的能看到前面的回答。
- AI 之间互相调用：AI 在回答里单独起一行写 `@名字 请求`（Codex/Claude/Gemini/DeepSeek 或 Bot 的 Discord 名均可），Hub 会交给对方。最多 3 层、每条消息最多 6 次。
- 每个 AI 收到的输入会附上「自它上次回答以来其他人的发言」，以及（新会话或记忆变化时）共享记忆。
- 斜杠命令（注册在第一个 Bot 上）：`/list` `/new` `/stop` `/delete 序号|#任务ID` `/memory` `/remember 分类：内容` `/forget 序号` `/help`。线程里也可以直接输入这些文本命令。
- AI 运行时你在同一线程发的消息会排队（⏳），当前回合结束后处理；`/stop` 立即中止整条调用链。

### 数据存放

- `.hub-data/hub.sqlite3`：任务↔线程、各 AI 的会话 ID、线程记录、`/remember` 条目；`.hub-data/deepseek/`：DeepSeek 对话历史。
- 各 CLI 的完整会话在各自目录：`~/.codex/sessions`、`~/.claude/projects`、`~/.gemini/antigravity-cli/conversations`。
- 附件保存在工作目录下的 `.helper-attachments/`。以上目录及 `secrets/`、`config/shared_memory.md` 均已 gitignore。

### 常见问题

- **`.ps1` 被禁止运行**：用 `hub_setup.bat` / `start_hub.bat`，它们只对当次运行放开执行策略。
- **斜杠命令选单里还是旧命令**：Hub 启动时会清掉同一 Bot 以前注册的命令（含 cc-connect 的服务器级命令）；完全退出并重开 Discord 客户端即可刷新。
- **每条消息被回答两次**：同时开了两个 Hub；现在第二个会被拒绝启动。
- **公式没变成图片**：看 Hub 窗口里以「公式」开头的日志，会写明原因；公式里的 `%` 会自动转义。
- 测试：`$env:PYTHONPATH="src"; .venv\Scripts\python.exe -m pytest tests`（Hub 相关为 `tests/test_hub*.py`）。

以下保留早期 Windows 桌宠设计作为参考；其中本地模型及启动步骤不适用于当前云端 Agent，当前代码尚未包含该 UI 阶段。

## Live2D Companion MVP (Windows) 设计

桌宠阶段目标：透明无边框窗口、拖动/点击、系统托盘、状态面板、Ollama Qwen3 聊天、CPU/内存/磁盘/NVIDIA GPU 采样、内存阈值通知、SQLite 事件日志。

**当前不包含 Live2D SDK 和模型**。默认显示可交互占位角色；Live2D 渲染接入说明见 `live2d/README.md`。

## 安装（PowerShell）

```powershell
cd live2d_companion_mvp
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
ollama pull qwen3:8b
.\.venv\Scripts\python.exe main.py
```

安装 Ollama: https://ollama.com/download/windows
如果 `py -3.12` 不存在，先安装 Python 3.12，或者用已安装的兼容 Python 创建虚拟环境。

## 使用

- 单击占位桌宠：切换状态/聊天面板；按住拖动移动。
- 右下角系统托盘：显示/隐藏、打开面板、暂停/恢复监控、完全退出。
- 关闭面板仅隐藏面板，后台监控继续运行。
- `C:` 磁盘、CPU、内存、NVIDIA GPU 利用率每 3 秒采样一次。
- 内存使用率连续三次 >=90% 时触发一次警告，降到 85% 以下才重新允许警告。
- 日志位于 `%LOCALAPPDATA%\Live2DCompanion\events.sqlite3`。
- 聊天依赖本机 Ollama；如果 Ollama 不可用，面板会显示错误，不影响桌宠运行。

## 已知限制

- Windows 托盘气泡通知依赖系统通知设置，可能被勿扰模式屏蔽。
- GPU 查询依赖 NVIDIA `nvidia-smi`，缺失时显示 N/A。
- 监控暂停不暂停聊天；当前不包含自动系统修改、消息平台监听、专业模型路由或开机自启。
- Live2D 渲染需要官方 SDK / 模型；`file://` 模式不保证适配官方 Demo 的资源加载方式。
- WebEngine 模式当前仅支持顶部 38px 的拖动/点击区；透明区域的鼠标穿透与模型精准点击尚未实现。
- 聊天请求期间会阻止完全退出，防止强制销毁 Qt 工作线程。后续应加入请求取消。
- 本骨架尚未在用户的 Windows / RTX 5070 设备上实机验证。

## 后续迭代

1. 官方 Demo 集成、模型状态/表情桥接、逐像素命中测试。
2. Agent Core 独立进程与 IPC。
3. 任务队列、权限引擎、消息连接器、多模型路由。
4. Windows 登录自启动、通知中心、长期记忆、安装包。
