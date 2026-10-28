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


@dataclass(frozen=True)
class Config:
    telegram_token: str
    anthropic_api_key: str
    admin_ids: frozenset[int]
    channel_id: str
    post_times: tuple[str, ...]
    timezone: str
    model: str
    effort: str
    style_path: Path
    db_path: Path

    @classmethod
    def from_env(cls) -> "Config":
        admins = frozenset(
            int(x) for x in _required("ADMIN_IDS").replace(" ", "").split(",") if x
        )
        times = tuple(
            t.strip() for t in os.getenv("POST_TIMES", "10:00,19:00").split(",") if t.strip()
        )
        return cls(
            telegram_token=_required("TELEGRAM_BOT_TOKEN"),
            anthropic_api_key=_required("ANTHROPIC_API_KEY"),
            admin_ids=admins,
            channel_id=_required("CHANNEL_ID"),
            post_times=times,
            timezone=os.getenv("TIMEZONE", "Europe/Moscow"),
            model=os.getenv("CLAUDE_MODEL", "claude-opus-5-5"),
            effort=os.getenv("CLAUDE_EFFORT", "medium"),
            style_path=Path(os.getenv("STYLE_FILE", "prompts/channel.md")),
            db_path=Path(os.getenv("DB_PATH", "data/posts.db")),
        )
