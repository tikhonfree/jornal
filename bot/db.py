import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path


@dataclass
class Post:
    id: int
    text: str
    topic: str
    sources: list[str]
    status: str  # draft | published | rejected


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path)
        self.conn.execute(
            """CREATE TABLE IF NOT EXISTS posts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                text TEXT NOT NULL,
                topic TEXT NOT NULL,
                sources TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'draft',
                created_at INTEGER NOT NULL,
                channel_message_id INTEGER
            )"""
        )
        self.conn.commit()

    def add(self, text: str, topic: str, sources: list[str]) -> int:
        cur = self.conn.execute(
            "INSERT INTO posts (text, topic, sources, created_at) VALUES (?, ?, ?, ?)",
            (text, topic, "\n".join(sources), int(time.time())),
        )
        self.conn.commit()
        return cur.lastrowid

    def get(self, post_id: int) -> Post | None:
        row = self.conn.execute(
            "SELECT id, text, topic, sources, status FROM posts WHERE id = ?", (post_id,)
        ).fetchone()
        if row is None:
            return None
        return Post(row[0], row[1], row[2], [s for s in row[3].split("\n") if s], row[4])

    def set_text(self, post_id: int, text: str) -> None:
        self.conn.execute("UPDATE posts SET text = ? WHERE id = ?", (text, post_id))
        self.conn.commit()

    def set_status(self, post_id: int, status: str, channel_message_id: int | None = None) -> None:
        self.conn.execute(
            "UPDATE posts SET status = ?, channel_message_id = ? WHERE id = ?",
            (status, channel_message_id, post_id),
        )
        self.conn.commit()

    def recent(self, limit: int = 40) -> list[Post]:
        """Последние посты (любого статуса) — чтобы не писать об одном и том же дважды."""
        rows = self.conn.execute(
            "SELECT id, text, topic, sources, status FROM posts ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [Post(r[0], r[1], r[2], [s for s in r[3].split("\n") if s], r[4]) for r in rows]
