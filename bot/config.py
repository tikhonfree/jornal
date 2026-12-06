import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()


def _required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise SystemExit(f"Не задана переменная окружения {name} (см. .env.example)")
    return value


def _ids(value: str) -> frozenset[int]:
    return frozenset(int(x) for x in value.replace(" ", "").split(",") if x)


@dataclass(frozen=True)
class Config:
    telegram_token: str
    admin_ids: frozenset[int]
    # Без ключа Claude и канала бот работает только как электронный журнал.
    anthropic_api_key: str | None
    channel_id: str | None
    post_times: tuple[str, ...]
    timezone: str
    model: str
    effort: str
    style_path: Path
    db_path: Path
    journal_enabled: bool
    # Кто кроме администраторов может пользоваться журналом; None — все.
    journal_users: frozenset[int] | None
    journal_api_url: str
    journal_app_key: str
    journal_secret: str
    journal_check_minutes: int
    # Сайт журнала, который открывается кнопкой-мини-приложением. Пусто — кнопки нет.
    journal_webapp_url: str

    @classmethod
    def from_env(cls) -> "Config":
        from .journal import API_URL, DEFAULT_APP_KEY

        token = _required("TELEGRAM_BOT_TOKEN")
        times = tuple(
            t.strip() for t in os.getenv("POST_TIMES", "10:00,19:00").split(",") if t.strip()
        )
        # По умолчанию бот открыт всем; админ может заблокировать любого через /users.
        journal_users_raw = os.getenv("JOURNAL_USERS", "*").strip()
        return cls(
            telegram_token=token,
            admin_ids=_ids(_required("ADMIN_IDS")),
            anthropic_api_key=os.getenv("ANTHROPIC_API_KEY", "").strip() or None,
            channel_id=os.getenv("CHANNEL_ID", "").strip() or None,
            post_times=times,
            timezone=os.getenv("TIMEZONE", "Europe/Moscow"),
            model=os.getenv("CLAUDE_MODEL", "claude-opus-5-5"),
            effort=os.getenv("CLAUDE_EFFORT", "medium"),
            style_path=Path(os.getenv("STYLE_FILE", "prompts/channel.md")),
            db_path=Path(os.getenv("DB_PATH", "data/posts.db")),
            journal_enabled=os.getenv("JOURNAL_ENABLED", "1").strip() not in ("0", "false", "no"),
            journal_users=None if journal_users_raw == "*" else _ids(journal_users_raw),
            journal_api_url=os.getenv("JOURNAL_API_URL", API_URL),
            journal_app_key=os.getenv("JOURNAL_APP_KEY", DEFAULT_APP_KEY),
            # Ключ шифрования паролей в базе. Если не задан — выводится из токена бота.
            journal_secret=os.getenv("JOURNAL_SECRET", "").strip() or token,
            journal_check_minutes=int(os.getenv("JOURNAL_CHECK_MINUTES", "30")),
            journal_webapp_url=os.getenv("JOURNAL_WEBAPP_URL", "https://journal.top-academy.ru").strip(),
        )

    def is_admin(self, user_id: int) -> bool:
        return user_id in self.admin_ids

    def can_use_journal(self, user_id: int) -> bool:
        if not self.journal_enabled:
            return False
        return self.journal_users is None or user_id in self.admin_ids or user_id in self.journal_users
