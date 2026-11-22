from __future__ import annotations

import re


MAX_DISCORD_LEN = 1900
FENCE = re.compile(r"^\s*(```|~~~)")


def split_message(content: str, limit: int = MAX_DISCORD_LEN) -> list[str]:
    """Split on line boundaries; a code fence cut across chunks is closed and reopened."""
    chunks: list[str] = []
    current: list[str] = []
    size = 0
    fence_open: str | None = None  # the opening fence line, e.g. "```python"

    def flush():
        nonlocal current, size
        if not current:
            return
        body = "".join(current)
        if fence_open:
            body = body.rstrip("\n") + "\n" + fence_open.strip()[:3] + "\n"
        if body.strip():
            chunks.append(body.rstrip("\n"))
        current = [fence_open.rstrip("\n") + "\n"] if fence_open else []
        size = sum(len(x) for x in current)

    for line in content.splitlines(keepends=True):
        while len(line) > limit - 16:  # a single huge line: hard cut
            room = max(limit - 16 - size, 1)
            current.append(line[:room])
            size += room
            line = line[room:]
            flush()
        if size + len(line) > limit - 16:
            flush()
        current.append(line)
        size += len(line)
        match = FENCE.match(line)
        if match:
            fence_open = None if fence_open else line
    if current and "".join(current).strip() and not (fence_open and "".join(current) == fence_open):
        chunks.append("".join(current).rstrip("\n"))
    return chunks or ([content] if content else [])


MENTION = re.compile(r"<@!?\d+>|<@&\d+>")


def thread_name(content: str, author: str) -> str:
    name = " ".join(MENTION.sub(" ", content).split())
    if not name:
        name = f"task {author}"
    return name[:90]


def shorten(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"
