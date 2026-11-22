"""Subprocess helpers shared by CLI adapters."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Awaitable, Callable, Iterable

from companion.hub.adapters.base import AdapterError


# Hub credentials must never reach an AI backend. Backend auth (e.g. OPENAI_API_KEY
# for Codex) is left alone unless an adapter strips it explicitly.
SECRET_NAME = re.compile(r"(^DISCORD_)|(BOT_TOKEN)|(^HUB_)", re.IGNORECASE)
STREAM_LIMIT = 16 * 1024 * 1024
STDERR_KEEP = 8 * 1024


def scrub_environment(extra: dict[str, str] | None = None, *, drop: Iterable[str] = ()) -> dict[str, str]:
    dropped = {name.upper() for name in drop}
    env = {k: v for k, v in os.environ.items() if not SECRET_NAME.search(k) and k.upper() not in dropped}
    env.update(extra or {})
    return env


def kill_tree(proc) -> None:
    """Terminate a CLI and everything it spawned (shells, test runners, ...)."""
    if proc.returncode is not None:
        return
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    else:
        try:
            proc.kill()
        except ProcessLookupError:
            pass


def find_executable(label: str, command: str | None, names: list[str], extra_dirs: Iterable[Path] = ()) -> str:
    if command:
        found = shutil.which(command) or (command if Path(command).is_file() else None)
        if not found:
            raise AdapterError(f"找不到 {label} 程序：{command}")
        return found
    for name in names:
        found = shutil.which(name)
        if found:
            return found
    for folder in extra_dirs:
        for name in names:
            candidate = Path(folder) / name
            if candidate.is_file():
                return str(candidate)
    raise AdapterError(f"找不到 {label} CLI（{' / '.join(names)}）；请安装并登录，或在 hub.yaml 中设置 command")


class ProcessOutcome:
    def __init__(self, returncode: int, stderr: str):
        self.returncode = returncode
        self.stderr = stderr

    def tail(self, lines: int = 3) -> str:
        return " / ".join(self.stderr.strip().splitlines()[-lines:])


async def run_jsonl(binary: str, args: list[str], *, stdin: bytes, cwd: Path, env: dict[str, str],
                    on_record: Callable[[dict], Awaitable[None]]) -> ProcessOutcome:
    """Run a CLI that prints one JSON object per line; cancellation kills the whole tree."""
    if sys.platform == "win32" and binary.lower().endswith((".cmd", ".bat")):
        # npm-installed CLIs are batch shims; they can only start through cmd.exe.
        args = ["/d", "/c", binary, *args]
        binary = os.environ.get("COMSPEC", "cmd.exe")
    proc = await asyncio.create_subprocess_exec(
        binary, *args,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        cwd=str(cwd), env=env, limit=STREAM_LIMIT,
    )
    stderr_tail = bytearray()

    async def drain_stderr():
        while chunk := await proc.stderr.read(4096):
            stderr_tail.extend(chunk)
            del stderr_tail[:-STDERR_KEEP]

    stderr_task = asyncio.create_task(drain_stderr())
    try:
        proc.stdin.write(stdin)
        await proc.stdin.drain()
        proc.stdin.close()
        while line := await proc.stdout.readline():
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(record, dict):
                await on_record(record)
        await proc.wait()
        await stderr_task
    except BaseException:
        kill_tree(proc)
        stderr_task.cancel()
        raise
    return ProcessOutcome(proc.returncode, bytes(stderr_tail).decode("utf-8", "replace"))


def append_image_paths(prompt: str, images: list[Path]) -> str:
    """CLIs without an image flag get file paths they can open with their own tools."""
    if not images:
        return prompt
    return (prompt + "\n\n附带图片（请用文件读取工具查看）：\n" + "\n".join(f"- {p}" for p in images)).strip()
