"""Formula-to-image rendering, ported from the cc-connect Discord math patch.

splitMath keeps text/formula order and skips Markdown code and currency; the
Node renderer (math-renderer/render.cjs, MathJax + Sharp, fully local) turns
each formula into a PNG. Any failure keeps the original formula text.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import re


log = logging.getLogger(__name__)
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
MAX_PNG = 8 * 1024 * 1024
OPERATOR_CHARS = set("\\^_+=*/<>{}")


@dataclass(slots=True)
class MathPart:
    text: str = ""
    formula: str = ""
    raw: str = ""
    image: bytes = b""


def split_math(s: str, *, max_formulas: int = 12, max_chars: int = 6000) -> list[MathPart]:
    parts: list[MathPart] = []
    out: list[str] = []
    count = 0
    i, n = 0, len(s)
    while i < n:
        ch = s[i]
        if ch == "`" or (ch == "~" and s.startswith("~~~", i)):
            j = i + 1
            while j < n and s[j] == ch:
                j += 1
            marker = s[i:j]
            end = s.find(marker, j)
            if end < 0:
                out.append(s[i:])
                break
            end += len(marker)
            out.append(s[i:end])
            i = end
            continue
        if ch == "\\" and i + 1 < n and s[i + 1] not in "[(":
            out.append(s[i:i + 2])
            i += 2
            continue
        if s.startswith("\\[", i):
            opener, closer = "\\[", "\\]"
        elif s.startswith("\\(", i):
            opener, closer = "\\(", "\\)"
        elif s.startswith("$$", i):
            opener, closer = "$$", "$$"
        elif ch == "$":
            opener, closer = "$", "$"
        else:
            opener = closer = ""
        if opener and count < max_formulas:
            start = i + len(opener)
            end = s.find(closer, start)
            if end >= 0:
                body = s[start:end]
                valid = bool(body.strip()) and len(body) <= max_chars
                if opener == "$" and body:
                    valid = valid and not body[0].isspace() and not body[-1].isspace() and "\n" not in body and "\r" not in body
                    if end + 1 < n and s[end + 1].isdigit():
                        valid = False
                    if body[0].isdigit() and not (set(body) & OPERATOR_CHARS):
                        valid = False  # $20 and $30 are money, not math
                if valid:
                    if out:
                        parts.append(MathPart(text="".join(out)))
                        out.clear()
                    parts.append(MathPart(formula=body, raw=s[i:end + len(closer)]))
                    count += 1
                    i = end + len(closer)
                    continue
        out.append(ch)
        i += 1
    if out:
        parts.append(MathPart(text="".join(out)))
    return parts


class MathRenderer:
    def __init__(self, node: str | None, script: str | None, *, timeout: float = 20,
                 max_formulas: int = 12, max_chars: int = 6000):
        self.node = node
        self.script = script
        self.timeout = timeout
        self.max_formulas = max_formulas
        self.max_chars = max_chars

    @classmethod
    def from_spec(cls, spec) -> "MathRenderer":
        if not spec.enabled:
            return cls(None, None)
        return cls(os.environ.get(spec.node_env) or None, os.environ.get(spec.script_env) or None,
                   timeout=spec.timeout, max_formulas=spec.max_formulas, max_chars=spec.max_formula_chars)

    @property
    def available(self) -> bool:
        return bool(self.node and self.script and Path(self.script).is_file())

    async def prepare(self, content: str) -> list[MathPart]:
        whole = [MathPart(text=content)]
        if not self.available:
            return whole
        parts = split_math(content, max_formulas=self.max_formulas, max_chars=self.max_chars)
        formulas = [escape_percent(p.formula) for p in parts if p.formula]
        if not formulas:
            return whole
        try:
            proc = await asyncio.create_subprocess_exec(
                self.node, self.script, "--separate",
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        except OSError as exc:
            log.warning("公式渲染器无法启动，保留原文：%s", exc)
            return whole
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(json.dumps(formulas).encode("utf-8")), self.timeout)
        except BaseException as exc:
            proc.kill()
            await proc.wait()
            if not isinstance(exc, asyncio.TimeoutError):
                raise
            log.warning("公式渲染超过 %s 秒，保留原文", self.timeout)
            return whole
        if proc.returncode != 0:
            log.warning("公式渲染器退出码 %s，保留原文：%s", proc.returncode,
                        stderr.decode("utf-8", "replace").strip()[-300:])
            return whole
        try:
            images = json.loads(stdout)
        except ValueError:
            log.warning("公式渲染器输出无法解析，保留原文")
            return whole
        if not isinstance(images, list) or len(images) != len(formulas):
            log.warning("公式渲染器返回的图片数量不对，保留原文")
            return whole
        index = 0
        for part in parts:
            if not part.formula:
                continue
            encoded = images[index]
            index += 1
            try:
                data = base64.b64decode(encoded, validate=True) if isinstance(encoded, str) else b""
            except (binascii.Error, ValueError):
                data = b""
            if 8 <= len(data) <= MAX_PNG and data.startswith(PNG_MAGIC):
                part.image = data
            else:
                # The renderer returns "" for TeX MathJax rejects (unknown macro, syntax error).
                log.warning("公式无法渲染（TeX 不受支持或有语法错误），保留原文：%s", part.formula.strip()[:200])
                part.text = part.raw
                part.formula = ""
        return parts


def escape_percent(formula: str) -> str:
    """In TeX "%" starts a comment, so "100%" silently drops the sign (or, on one line, the
    rest of the formula). In formulas written by AIs a bare % always means percent."""
    return re.sub(r"(?<!\\)((?:\\\\)*)%", r"\1\\%", formula)
