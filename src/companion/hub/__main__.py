"""Start the multi-AI Discord hub: python -m companion.hub [--config config/hub.yaml]"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
from pathlib import Path
import sys

from companion.environment import load_environment
from companion.hub.config import PROJECT_ROOT, HubConfig


def build(config: HubConfig):
    from companion.hub.adapters import build_adapter
    from companion.hub.core import Hub
    from companion.hub.discord_gateway import DiscordGateway
    from companion.hub.mathrender import MathRenderer
    from companion.hub.store import TaskStore

    gateway = DiscordGateway(list(config.agents))
    hub = Hub(config, TaskStore(config.data_path() / "hub.sqlite3"),
              {name: build_adapter(name, spec, data_dir=config.data_path(), project_root=PROJECT_ROOT)
               for name, spec in config.agents.items()},
              gateway, MathRenderer.from_spec(config.math), config.operator_ids(), config.guild_id())
    gateway.hub = hub
    return hub, gateway


async def serve(config: HubConfig):
    import discord

    tokens = {}
    for name, spec in config.agents.items():
        token = os.environ.get(spec.token_env, "").strip()
        if not token:
            raise SystemExit(f"缺少 {spec.token_env}（{name} 的 Discord Bot Token）")
        tokens[name] = token
    hub, gateway = build(config)
    logging.info("公式图片：%s", "已启用" if hub.math.available else "未启用（未找到 math-renderer）")
    try:
        await asyncio.gather(*(gateway.clients[name].start(token) for name, token in tokens.items()))
    except discord.PrivilegedIntentsRequired:
        raise SystemExit("请在 Discord Developer Portal 为每个 Bot 打开 Message Content Intent")
    finally:
        for client in gateway.clients.values():
            await client.close()
        hub.store.close()


def main(argv: list[str] | None = None):
    parser = argparse.ArgumentParser(prog="python -m companion.hub", description="多 AI Discord 协同 Hub")
    parser.add_argument("--config", type=Path, default=PROJECT_ROOT / "config" / "hub.yaml")
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("discord").setLevel(logging.WARNING)
    load_environment()
    if sys.platform == "win32" and (sys.prefix != sys.base_prefix or "WindowsApps" in sys.base_prefix):
        # Codex fails with "access denied" (in-process app-server init) when launched under
        # the venv launcher (.venv\Scripts\python.exe) or Microsoft Store Python.
        logging.warning("当前通过 venv 启动器或商店版 Python 运行：Codex 可能报「拒绝访问」。"
                        "请用 start_hub.bat 启动（它会直接调用基础解释器）。")
    config = HubConfig.load(args.config)
    lock = single_instance(config.data_path() / "hub.lock")
    try:
        asyncio.run(serve(config))
    except KeyboardInterrupt:
        pass
    finally:
        lock.close()


def single_instance(path: Path):
    """Two hubs on the same bots answer every message twice and split threads into duplicate
    tasks, so refuse to start while another hub holds the lock. The OS frees it if the hub dies."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+")
    try:
        if sys.platform == "win32":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        raise SystemExit("另一个 Hub 已经在运行（同一份数据目录）。请先关闭它，再启动新的。")
    handle.seek(0)
    handle.truncate()
    handle.write(str(os.getpid()))
    handle.flush()
    return handle


if __name__ == "__main__":
    main()
