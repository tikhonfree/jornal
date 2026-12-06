"""Учёт пользователей бота и панель администратора: список, поиск, карточка, блокировка."""

import html
import logging
from datetime import datetime
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

from aiogram import BaseMiddleware, Bot, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message, TelegramObject
from aiogram.utils.keyboard import InlineKeyboardBuilder

from .config import Config
from .db import Store
from .journal_bot import JournalHub

log = logging.getLogger(__name__)

router = Router(name="admin")
PAGE = 10
BLOCKED_TEXT = "⛔ Администратор закрыл вам доступ к боту."


class UsersMiddleware(BaseMiddleware):
    """Запоминает каждого, кто пишет боту, и не пускает заблокированных дальше."""

    def __init__(self, cfg: Config, store: Store):
        self.cfg = cfg
        self.store = store

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user = data.get("event_from_user")
        if user is None or user.is_bot:
            return await handler(event, data)
        self.store.touch_user(user.id, user.username, user.full_name)
        if not self.cfg.is_admin(user.id) and self.store.is_blocked(user.id):
            if isinstance(event, CallbackQuery):
                await event.answer(BLOCKED_TEXT, show_alert=True)
            elif isinstance(event, Message) and event.chat.type == "private":
                await event.answer(BLOCKED_TEXT)
            return None
        return await handler(event, data)


def fmt_time(ts: int | None, cfg: Config) -> str:
    if not ts:
        return "—"
    return datetime.fromtimestamp(ts, ZoneInfo(cfg.timezone)).strftime("%d.%m.%Y %H:%M")


def user_label(u: dict) -> str:
    name = u.get("full_name") or u.get("name") or str(u["id"])
    if u.get("group_name"):
        name += f", {u['group_name']}"
    mark = "⛔ " if u.get("blocked") else ("📚 " if u.get("linked") else "👤 ")
    return (mark + name)[:60]


def users_keyboard(users: list[dict], offset: int, total: int | None) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for u in users:
        kb.button(text=user_label(u), callback_data=f"a:v:{u['id']}")
    nav = 0
    if offset > 0:
        kb.button(text="◀️", callback_data=f"a:p:{max(offset - PAGE, 0)}")
        nav += 1
    if total is not None and offset + PAGE < total:
        kb.button(text="▶️", callback_data=f"a:p:{offset + PAGE}")
        nav += 1
    kb.adjust(*([1] * len(users)), *([nav] if nav else []))
    return kb.as_markup()


def users_text(store: Store, offset: int) -> str:
    total, linked, blocked = store.count_users()
    return (
        "👥 <b>Пользователи бота</b>\n"
        f"Всего: {total} · вошли в журнал: {linked} · заблокировано: {blocked}\n\n"
        "📚 — вошёл в журнал, 👤 — только запустил бота, ⛔ — заблокирован.\n"
        "Поиск: /find &lt;имя, @username, ID, группа или логин&gt;"
        + (f"\n\nС {offset + 1}-го:" if offset else "")
    )


async def show(target: Message | CallbackQuery, text: str, kb: InlineKeyboardMarkup | None) -> None:
    if isinstance(target, CallbackQuery):
        if isinstance(target.message, Message):
            try:
                await target.message.edit_text(text, reply_markup=kb)
                return
            except TelegramBadRequest as e:
                if "not modified" in str(e):
                    return
        target = target.message
    await target.answer(text, reply_markup=kb)


@router.message(F.text == "👥 Пользователи")
@router.message(Command("users"))
async def users_cmd(message: Message, store: Store) -> None:
    total = store.count_users()[0]
    await show(message, users_text(store, 0), users_keyboard(store.list_users(0, PAGE), 0, total))


@router.callback_query(F.data.startswith("a:p:"))
async def users_page(callback: CallbackQuery, store: Store) -> None:
    offset = int(callback.data.split(":")[2])
    total = store.count_users()[0]
    await callback.answer()
    await show(callback, users_text(store, offset), users_keyboard(store.list_users(offset, PAGE), offset, total))


@router.message(Command("find"))
async def find_cmd(message: Message, command: CommandObject, store: Store) -> None:
    query = (command.args or "").strip()
    if not query:
        await message.answer("Напишите, кого искать: /find Иванов, /find @username, /find П-101")
        return
    users = store.find_users(query)
    text = f"🔎 Найдено: {len(users)}" if users else "Никого не нашёл."
    await message.answer(text, reply_markup=users_keyboard(users, 0, None) if users else None)


def card(u: dict, cfg: Config) -> tuple[str, InlineKeyboardMarkup]:
    e = html.escape
    lines = [
        f"👤 <b>{e(u.get('name') or '—')}</b>"
        + (f" (@{e(u['username'])})" if u.get("username") else ""),
        f"ID: <code>{u['id']}</code>",
        f"В боте с {fmt_time(u.get('first_seen'), cfg)}, последний раз {fmt_time(u.get('last_seen'), cfg)}",
        "",
    ]
    if u.get("journal_login"):
        lines += [
            "📚 <b>Журнал подключён</b>",
            f"Логин: <code>{e(u['journal_login'])}</code>",
            f"ФИО: {e(u.get('full_name') or '—')}",
            f"Группа: {e(u.get('group_name') or '—')}",
            f"Вошёл: {fmt_time(u.get('journal_since'), cfg)}",
        ]
    else:
        lines.append("📚 Журнал не подключён")
    if cfg.is_admin(u["id"]):
        lines.append("\n👑 Администратор")
    else:
        lines.append("\nСтатус: " + ("⛔ заблокирован" if u.get("blocked") else "✅ активен"))

    kb = InlineKeyboardBuilder()
    if not cfg.is_admin(u["id"]):
        if u.get("blocked"):
            kb.button(text="✅ Разблокировать", callback_data=f"a:ub:{u['id']}", style="success")
        else:
            kb.button(text="⛔ Заблокировать", callback_data=f"a:b:{u['id']}", style="danger")
    if u.get("journal_login"):
        kb.button(text="🔓 Отвязать журнал", callback_data=f"a:ul:{u['id']}", style="danger")
    kb.button(text="⬅️ К списку", callback_data="a:p:0")
    kb.adjust(1)
    return "\n".join(lines), kb.as_markup()


async def show_card(callback: CallbackQuery, cfg: Config, store: Store, user_id: int) -> None:
    u = store.user_card(user_id)
    if u is None:
        await callback.answer("Пользователь не найден.", show_alert=True)
        return
    text, kb = card(u, cfg)
    await show(callback, text, kb)


@router.callback_query(F.data.startswith("a:v:"))
async def user_view(callback: CallbackQuery, cfg: Config, store: Store) -> None:
    await callback.answer()
    await show_card(callback, cfg, store, int(callback.data.split(":")[2]))


async def _tell(bot: Bot, user_id: int, text: str) -> None:
    try:
        await bot.send_message(user_id, text)
    except TelegramAPIError as e:
        log.info("Не удалось уведомить %s: %s", user_id, e)


@router.callback_query(F.data.startswith("a:b:") | F.data.startswith("a:ub:"))
async def user_block(callback: CallbackQuery, bot: Bot, cfg: Config, store: Store) -> None:
    action, user_id = callback.data.split(":")[1], int(callback.data.split(":")[2])
    if cfg.is_admin(user_id):
        await callback.answer("Администратора заблокировать нельзя.", show_alert=True)
        return
    block = action == "b"
    store.set_blocked(user_id, block)
    await callback.answer("⛔ Заблокирован" if block else "✅ Разблокирован")
    await _tell(bot, user_id, BLOCKED_TEXT if block else "✅ Администратор снова открыл вам доступ к боту. /start")
    await show_card(callback, cfg, store, user_id)


@router.callback_query(F.data.startswith("a:ul:"))
async def user_unlink(callback: CallbackQuery, bot: Bot, cfg: Config, store: Store, hub: JournalHub) -> None:
    user_id = int(callback.data.split(":")[2])
    hub.logout(user_id)
    await callback.answer("Журнал отвязан, пароль удалён")
    await _tell(bot, user_id, "🔓 Администратор отвязал ваш журнал от бота. Войти снова: /login")
    await show_card(callback, cfg, store, user_id)
