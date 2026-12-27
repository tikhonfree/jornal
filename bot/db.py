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
        # Профиль из журнала (ФИО, группа) — для списка пользователей у админа.
        columns = {r[1] for r in self.conn.execute("PRAGMA table_info(journal_accounts)")}
        for column in ("full_name", "group_name"):
            if column not in columns:
                self.conn.execute(f"ALTER TABLE journal_accounts ADD COLUMN {column} TEXT")
        self.conn.execute(
            """CREATE TABLE IF NOT EXISTS bot_users (
                tg_user_id INTEGER PRIMARY KEY,
                username TEXT,
                name TEXT,
                first_seen INTEGER NOT NULL,
                last_seen INTEGER NOT NULL,
                blocked INTEGER NOT NULL DEFAULT 0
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
        self.conn.execute("DELETE FROM journal_seen WHERE tg_user_id = ? AND kind != 'version'", (tg_user_id,))
        self.conn.commit()

    def journal_account(self, tg_user_id: int) -> tuple[str, str] | None:
        row = self.conn.execute(
            "SELECT username, password_enc FROM journal_accounts WHERE tg_user_id = ?",
            (tg_user_id,),
        ).fetchone()
        return (row[0], row[1]) if row else None

    def delete_journal_account(self, tg_user_id: int) -> None:
        self.conn.execute("DELETE FROM journal_accounts WHERE tg_user_id = ?", (tg_user_id,))
        self.conn.execute("DELETE FROM journal_seen WHERE tg_user_id = ? AND kind != 'version'", (tg_user_id,))
        self.conn.commit()

    def known_users(self) -> set[int]:
        return {r[0] for r in self.conn.execute("SELECT tg_user_id FROM bot_users")}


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

    def set_journal_setting(self, tg_user_id: int, name: str, enabled: bool | int) -> None:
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

    def set_journal_profile(self, tg_user_id: int, full_name: str | None, group_name: str | None) -> None:
        self.conn.execute(
            "UPDATE journal_accounts SET full_name = ?, group_name = ? WHERE tg_user_id = ?",
            (full_name, group_name, tg_user_id),
        )
        self.conn.commit()

    # --- Пользователи бота ----------------------------------------------------------

    def touch_user(self, tg_user_id: int, username: str | None, name: str) -> None:
        now = int(time.time())
        self.conn.execute(
            """INSERT INTO bot_users (tg_user_id, username, name, first_seen, last_seen)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(tg_user_id) DO UPDATE SET
                   username = excluded.username, name = excluded.name, last_seen = excluded.last_seen""",
            (tg_user_id, username, name, now, now),
        )
        self.conn.commit()

    def is_blocked(self, tg_user_id: int) -> bool:
        row = self.conn.execute(
            "SELECT blocked FROM bot_users WHERE tg_user_id = ?", (tg_user_id,)
        ).fetchone()
        return bool(row and row[0])

    def set_blocked(self, tg_user_id: int, blocked: bool) -> None:
        self.conn.execute(
            "UPDATE bot_users SET blocked = ? WHERE tg_user_id = ?", (int(blocked), tg_user_id)
        )
        self.conn.commit()

    def count_users(self) -> tuple[int, int, int]:
        """Всего пользователей, из них вошли в журнал, заблокировано."""
        total, blocked = self.conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(blocked), 0) FROM bot_users"
        ).fetchone()
        linked = self.conn.execute("SELECT COUNT(*) FROM journal_accounts").fetchone()[0]
        return total, linked, blocked

    def list_users(self, offset: int, limit: int) -> list[dict]:
        rows = self.conn.execute(
            """SELECT u.tg_user_id, u.username, u.name, u.blocked, a.full_name, a.group_name,
                      a.username IS NOT NULL
               FROM bot_users u LEFT JOIN journal_accounts a ON a.tg_user_id = u.tg_user_id
               ORDER BY u.last_seen DESC LIMIT ? OFFSET ?""",
            (limit, offset),
        ).fetchall()
        keys = ("id", "username", "name", "blocked", "full_name", "group_name", "linked")
        return [dict(zip(keys, r)) for r in rows]

    def find_users(self, query: str, limit: int = 20) -> list[dict]:
        # Фильтруем в Python: LOWER() в SQLite не понимает русские буквы.
        q = query.strip().lstrip("@").casefold()
        rows = self.conn.execute(
            """SELECT u.tg_user_id, u.username, u.name, u.blocked, a.full_name, a.group_name,
                      a.username IS NOT NULL, a.username
               FROM bot_users u LEFT JOIN journal_accounts a ON a.tg_user_id = u.tg_user_id
               ORDER BY u.last_seen DESC"""
        ).fetchall()
        keys = ("id", "username", "name", "blocked", "full_name", "group_name", "linked")
        found = []
        for r in rows:
            haystack = [str(r[0]), *(str(x).casefold() for x in (r[1], r[2], r[4], r[5], r[7]) if x)]
            if q == str(r[0]) or any(q in h for h in haystack[1:]):
                found.append(dict(zip(keys, r[:7])))
                if len(found) >= limit:
                    break
        return found

    def user_card(self, tg_user_id: int) -> dict | None:
        row = self.conn.execute(
            """SELECT u.tg_user_id, u.username, u.name, u.first_seen, u.last_seen, u.blocked,
                      a.username, a.full_name, a.group_name, a.created_at
               FROM bot_users u LEFT JOIN journal_accounts a ON a.tg_user_id = u.tg_user_id
               WHERE u.tg_user_id = ?""",
            (tg_user_id,),
        ).fetchone()
        if row is None:
            return None
        keys = ("id", "username", "name", "first_seen", "last_seen", "blocked",
                "journal_login", "full_name", "group_name", "journal_since")
        return dict(zip(keys, row))

    def journal_value(self, tg_user_id: int, name: str, default: int) -> int:
        """Числовая настройка пользователя (например, час вечерней сводки)."""
        row = self.conn.execute(
            "SELECT enabled FROM journal_settings WHERE tg_user_id = ? AND name = ?",
            (tg_user_id, name),
        ).fetchone()
        return int(row[0]) if row else default

    def set_journal_value(self, tg_user_id: int, name: str, value: int) -> None:
        self.set_journal_setting(tg_user_id, name, value)
