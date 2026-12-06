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
        self.conn.execute(
            """CREATE TABLE IF NOT EXISTS journal_accounts (
                tg_user_id INTEGER PRIMARY KEY,
                username TEXT NOT NULL,
                password_enc TEXT NOT NULL,
                created_at INTEGER NOT NULL
            )"""
        )
        # Какие задания и оценки пользователь уже видел — чтобы уведомлять только о новых.
        self.conn.execute(
            """CREATE TABLE IF NOT EXISTS journal_seen (
                tg_user_id INTEGER NOT NULL,
                kind TEXT NOT NULL,
                item_id INTEGER NOT NULL,
                PRIMARY KEY (tg_user_id, kind, item_id)
            )"""
        )
        self.conn.execute(
            """CREATE TABLE IF NOT EXISTS journal_settings (
                tg_user_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                enabled INTEGER NOT NULL,
                PRIMARY KEY (tg_user_id, name)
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

    # --- Журнал -------------------------------------------------------------------

    def save_journal_account(self, tg_user_id: int, username: str, password_enc: str) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO journal_accounts (tg_user_id, username, password_enc, created_at)"
            " VALUES (?, ?, ?, ?)",
            (tg_user_id, username, password_enc, int(time.time())),
        )
        self.conn.execute("DELETE FROM journal_seen WHERE tg_user_id = ?", (tg_user_id,))
        self.conn.commit()

    def journal_account(self, tg_user_id: int) -> tuple[str, str] | None:
        row = self.conn.execute(
            "SELECT username, password_enc FROM journal_accounts WHERE tg_user_id = ?",
            (tg_user_id,),
        ).fetchone()
        return (row[0], row[1]) if row else None

    def delete_journal_account(self, tg_user_id: int) -> None:
        self.conn.execute("DELETE FROM journal_accounts WHERE tg_user_id = ?", (tg_user_id,))
        self.conn.execute("DELETE FROM journal_seen WHERE tg_user_id = ?", (tg_user_id,))
        self.conn.commit()

    def journal_user_ids(self) -> list[int]:
        return [r[0] for r in self.conn.execute("SELECT tg_user_id FROM journal_accounts")]

    def journal_seen(self, tg_user_id: int, kind: str) -> set[int]:
        rows = self.conn.execute(
            "SELECT item_id FROM journal_seen WHERE tg_user_id = ? AND kind = ?", (tg_user_id, kind)
        )
        return {r[0] for r in rows}

    def add_journal_seen(self, tg_user_id: int, kind: str, item_ids: list[int]) -> None:
        self.conn.executemany(
            "INSERT OR IGNORE INTO journal_seen (tg_user_id, kind, item_id) VALUES (?, ?, ?)",
            [(tg_user_id, kind, i) for i in item_ids],
        )
        self.conn.commit()

    def journal_settings(self, tg_user_id: int, defaults: dict[str, bool]) -> dict[str, bool]:
        settings = dict(defaults)
        rows = self.conn.execute(
            "SELECT name, enabled FROM journal_settings WHERE tg_user_id = ?", (tg_user_id,)
        )
        for name, enabled in rows:
            if name in settings:
                settings[name] = bool(enabled)
        return settings

    def set_journal_setting(self, tg_user_id: int, name: str, enabled: bool) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO journal_settings (tg_user_id, name, enabled) VALUES (?, ?, ?)",
            (tg_user_id, name, int(enabled)),
        )
        self.conn.commit()

    def clear_journal_seen(self, tg_user_id: int, kind: str) -> None:
        self.conn.execute(
            "DELETE FROM journal_seen WHERE tg_user_id = ? AND kind = ?", (tg_user_id, kind)
        )
        self.conn.commit()
