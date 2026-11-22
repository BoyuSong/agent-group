"""SQLite record of tasks (one per Discord thread) and each agent's native session id."""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import sqlite3
import time


SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id INTEGER NOT NULL,
    parent_channel_id INTEGER NOT NULL,
    guild_id INTEGER,
    title TEXT NOT NULL,
    owner_agent TEXT NOT NULL,
    last_agent TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS tasks_thread ON tasks(thread_id);
CREATE TABLE IF NOT EXISTS task_agents (
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    agent TEXT NOT NULL,
    session_id TEXT,
    past_session_ids TEXT NOT NULL DEFAULT '[]',
    PRIMARY KEY (task_id, agent)
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    speaker TEXT NOT NULL,      -- agent name, or "user:<display name>"
    text TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS messages_task ON messages(task_id, id);
CREATE TABLE IF NOT EXISTS memories (     -- shared by every AI; written only by operators via /remember
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    category TEXT NOT NULL,
    text TEXT NOT NULL,
    author TEXT NOT NULL,
    created_at REAL NOT NULL
);
"""


@dataclass(slots=True)
class Task:
    id: int
    thread_id: int
    parent_channel_id: int
    guild_id: int | None
    title: str
    owner_agent: str
    last_agent: str
    created_at: float
    updated_at: float
    context_start: int = 0  # messages with id <= this are hidden from shared context (/new)


@dataclass(slots=True)
class Message:
    id: int
    speaker: str
    text: str


@dataclass(slots=True)
class Memory:
    id: int
    category: str
    text: str


class TaskStore:
    def __init__(self, path: Path | str):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path))
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.executescript(SCHEMA)
        columns = {row["name"] for row in self.db.execute("PRAGMA table_info(tasks)")}
        if "context_start" not in columns:
            with self.db:
                self.db.execute("ALTER TABLE tasks ADD COLUMN context_start INTEGER NOT NULL DEFAULT 0")
        columns = {row["name"] for row in self.db.execute("PRAGMA table_info(task_agents)")}
        if "memory_hash" not in columns:
            with self.db:
                self.db.execute("ALTER TABLE task_agents ADD COLUMN memory_hash TEXT")

    # ---- shared memory -----------------------------------------------------
    def add_memory(self, category: str, text: str, author: str) -> int:
        with self.db:
            cur = self.db.execute("INSERT INTO memories (category, text, author, created_at) VALUES (?, ?, ?, ?)",
                                  (category, text, author, time.time()))
        return cur.lastrowid

    def memories(self) -> list[Memory]:
        return [Memory(row["id"], row["category"], row["text"])
                for row in self.db.execute("SELECT id, category, text FROM memories ORDER BY id")]

    def delete_memory(self, memory_id: int) -> bool:
        with self.db:
            return self.db.execute("DELETE FROM memories WHERE id = ?", (memory_id,)).rowcount > 0

    def memory_hash(self, task_id: int, agent: str) -> str | None:
        row = self.db.execute("SELECT memory_hash FROM task_agents WHERE task_id = ? AND agent = ?",
                              (task_id, agent)).fetchone()
        return row["memory_hash"] if row else None

    def set_memory_hash(self, task_id: int, agent: str, value: str):
        with self.db:
            self.db.execute(
                "INSERT INTO task_agents (task_id, agent, memory_hash) VALUES (?, ?, ?)"
                " ON CONFLICT(task_id, agent) DO UPDATE SET memory_hash = excluded.memory_hash",
                (task_id, agent, value))

    def close(self):
        self.db.close()

    @staticmethod
    def _task(row) -> Task | None:
        return Task(**dict(row)) if row else None

    def create_task(self, *, thread_id: int, parent_channel_id: int, guild_id: int | None,
                    title: str, agent: str) -> Task:
        now = time.time()
        with self.db:
            cur = self.db.execute(
                "INSERT INTO tasks (thread_id, parent_channel_id, guild_id, title, owner_agent, last_agent, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (thread_id, parent_channel_id, guild_id, title, agent, agent, now, now))
        return self.get(cur.lastrowid)

    def get(self, task_id: int) -> Task | None:
        return self._task(self.db.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone())

    def by_thread(self, thread_id: int) -> Task | None:
        return self._task(self.db.execute(
            "SELECT * FROM tasks WHERE thread_id = ? ORDER BY id DESC LIMIT 1", (thread_id,)).fetchone())

    def recent(self, limit: int = 20) -> list[Task]:
        rows = self.db.execute("SELECT * FROM tasks ORDER BY updated_at DESC, id DESC LIMIT ?", (limit,))
        return [self._task(row) for row in rows]

    def touch(self, task_id: int, agent: str):
        with self.db:
            self.db.execute("UPDATE tasks SET last_agent = ?, updated_at = ? WHERE id = ?", (agent, time.time(), task_id))

    def session(self, task_id: int, agent: str) -> str | None:
        row = self.db.execute("SELECT session_id FROM task_agents WHERE task_id = ? AND agent = ?",
                              (task_id, agent)).fetchone()
        return row["session_id"] if row else None

    def agents(self, task_id: int) -> list[str]:
        return [row["agent"] for row in self.db.execute(
            "SELECT agent FROM task_agents WHERE task_id = ? ORDER BY agent", (task_id,))]

    def set_session(self, task_id: int, agent: str, session_id: str | None):
        with self.db:
            self.db.execute(
                "INSERT INTO task_agents (task_id, agent, session_id) VALUES (?, ?, ?)"
                " ON CONFLICT(task_id, agent) DO UPDATE SET session_id = excluded.session_id",
                (task_id, agent, session_id))

    def reset_sessions(self, task_id: int):
        """/new: start fresh conversations in the same thread, keeping old ids as history."""
        with self.db:
            for row in self.db.execute("SELECT agent, session_id, past_session_ids FROM task_agents WHERE task_id = ?",
                                       (task_id,)).fetchall():
                past = json.loads(row["past_session_ids"])
                if row["session_id"]:
                    past.append(row["session_id"])
                self.db.execute("UPDATE task_agents SET session_id = NULL, memory_hash = NULL, past_session_ids = ?"
                                " WHERE task_id = ? AND agent = ?",
                                (json.dumps(past), task_id, row["agent"]))
            last = self.db.execute("SELECT COALESCE(MAX(id), 0) FROM messages WHERE task_id = ?", (task_id,)).fetchone()[0]
            self.db.execute("UPDATE tasks SET context_start = ? WHERE id = ?", (last, task_id))

    def add_message(self, task_id: int, speaker: str, text: str) -> int:
        with self.db:
            cur = self.db.execute("INSERT INTO messages (task_id, speaker, text, created_at) VALUES (?, ?, ?, ?)",
                                  (task_id, speaker, text, time.time()))
        return cur.lastrowid

    def context_for(self, task_id: int, agent: str, *, exclude_id: int | None = None) -> list[Message]:
        """What others said since `agent` last answered (or since /new), oldest first."""
        task = self.get(task_id)
        last_own = self.db.execute("SELECT COALESCE(MAX(id), 0) FROM messages WHERE task_id = ? AND speaker = ?",
                                   (task_id, agent)).fetchone()[0]
        since = max(last_own, task.context_start if task else 0)
        rows = self.db.execute(
            "SELECT id, speaker, text FROM messages WHERE task_id = ? AND id > ? AND speaker != ? AND id != ? ORDER BY id",
            (task_id, since, agent, exclude_id or 0))
        return [Message(row["id"], row["speaker"], row["text"]) for row in rows]

    def delete(self, task_id: int):
        with self.db:
            self.db.execute("DELETE FROM tasks WHERE id = ?", (task_id,))

    def thread_in_use(self, thread_id: int) -> bool:
        return self.db.execute("SELECT 1 FROM tasks WHERE thread_id = ? LIMIT 1", (thread_id,)).fetchone() is not None
