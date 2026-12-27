"""Электронный журнал Top Academy в Telegram.

Домашки и лабораторные (списки, карточки, скачивание файлов, сдача ответа, удаление),
расписание, оценки, публикация задания в канал и уведомления с настройками.
"""

import asyncio
import base64
import hashlib
import html
import logging
import re
import time
import zlib
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from . import widget, grades
import aiohttp
from aiogram import Bot, F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command, CommandObject, ExceptionTypeFilter, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    ErrorEvent,
    InlineKeyboardMarkup,
    KeyboardButton,
    LinkPreviewOptions,
    Message,
    ReplyKeyboardMarkup,
    WebAppInfo,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder
from cryptography.fernet import Fernet, InvalidToken

from .config import Config
from .db import Store
from .journal import (
    CHECKED,
    CURRENT,
    HOMEWORK,
    LAB,
    ON_REVIEW,
    OVERDUE,
    AuthError,
    DownloadedFile,
    JournalClient,
    JournalError,
)

log = logging.getLogger(__name__)

router = Router(name="journal")

# Меняется с каждым обновлением: по ней видно, что на сервере свежая версия (/check, /help).
BOT_VERSION = "2026-12-27.1"
STATUS_TITLES = {
    CURRENT: "📝 Текущие",
    OVERDUE: "⏰ Просроченные",
    ON_REVIEW: "🔍 На проверке",
    CHECKED: "✅ Проверенные",
}
TYPE_TITLES = {HOMEWORK: "домашние задания", LAB: "лабораторные работы"}

# Настройки уведомлений: ключ → подпись кнопки. По умолчанию всё включено.
NOTIFY_OPTIONS = {
    "homework": "🆕 Новые домашние задания",
    "labs": "🧪 Новые лабораторные",
    "weekly": "📊 Итоги недели по воскресеньям в 20:00",
    "marks": "⭐ Новые оценки",
    "checked": "✅ ДЗ проверено (оценка и комментарий)",
    "deadlines": "⏰ Напоминание о дедлайне за сутки",
    "morning": "☀️ Утренняя сводка: уроки и ДЗ на сегодня",
    "digest": "🌙 Вечерняя сводка: уроки и ДЗ на завтра",
}
NOTIFY_DEFAULTS = {name: True for name in NOTIFY_OPTIONS}
# Какие записи «уже видел» сбрасывать при включении настройки,
# чтобы после долгого перерыва не прилетела пачка старых уведомлений.
NOTIFY_KINDS = {
    "homework": ["new0"],
    "labs": ["new1"],
    "weekly": [],
    "marks": ["marks"],
    "checked": ["checked0", "checked1"],
    "deadlines": [],
    "morning": [],
    "digest": [],
}


class Summary:
    """Сводка по расписанию: какой день показывать и когда присылать."""

    def __init__(self, name: str, offset: int, hours: tuple[int, ...], default_hour: int, label: str):
        self.name = name  # ключ настройки и отметки «уже отправлено сегодня»
        self.offset = offset  # 0 — сегодня, 1 — завтра
        self.hours = hours  # из чего выбирать время (кнопка переключает по кругу)
        self.default_hour = default_hour
        self.label = label

    @property
    def hour_key(self) -> str:
        return f"{self.name}_hour"

    def hour(self, store: Store, user_id: int) -> int:
        return store.journal_value(user_id, self.hour_key, self.default_hour)


SUMMARIES = {
    "morning": Summary("morning", 0, (6, 7, 8, 9), 7, "утренней сводки"),
    "digest": Summary("digest", 1, (16, 17, 18, 19, 20, 21, 22), 19, "вечерней сводки"),
}

MARK_FIELDS = (
    ("home_work_mark", "ДЗ"),
    ("lab_work_mark", "лабораторная"),
    ("class_work_mark", "работа на уроке"),
    ("control_work_mark", "контрольная"),
    ("practical_work_mark", "практическая"),
    ("final_work_mark", "итоговая"),
)

TIME_CHOICES = ((15, "15 мин"), (30, "30 мин"), (60, "1 ч"), (90, "1,5 ч"), (120, "2 ч"), (180, "3 ч"))
# Ботам Telegram отдаёт на скачивание файлы не больше 20 МБ.
TG_DOWNLOAD_LIMIT = 20 * 1024 * 1024
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)


class JournalLogin(StatesGroup):
    username = State()
    password = State()


class Submitting(StatesGroup):
    answer = State()  # выбрано задание, ждём файл/текст
    choose = State()  # файл прислали сразу, ждём выбор задания
    time = State()  # всё есть, ждём «сколько времени заняло»


# --- Хранилище сессий -----------------------------------------------------------------


class Vault:
    """Шифрует пароли от журнала в базе: без ключа из .env файл базы бесполезен."""

    def __init__(self, secret: str):
        key = base64.urlsafe_b64encode(hashlib.sha256(secret.encode()).digest())
        self._fernet = Fernet(key)

    def encrypt(self, value: str) -> str:
        return self._fernet.encrypt(value.encode()).decode()

    def decrypt(self, value: str) -> str | None:
        try:
            return self._fernet.decrypt(value.encode()).decode()
        except InvalidToken:
            return None


class JournalHub:
    def __init__(self, cfg: Config, store: Store):
        self.cfg = cfg
        self.store = store
        self.vault = Vault(cfg.journal_secret)
        self.http: aiohttp.ClientSession | None = None
        self._clients: dict[int, JournalClient] = {}
        # Последние показанные задания: user → id → (задание, (type, status, page)).
        self._items: dict[int, dict[int, tuple[dict, tuple[int, int, int]]]] = {}
        # Кому уже сообщили, что пароль перестал подходить.
        self.auth_warned: set[int] = set()

    async def start(self) -> None:
        self.http = aiohttp.ClientSession(
            trust_env=True, timeout=aiohttp.ClientTimeout(total=90, connect=20)
        )

    async def close(self) -> None:
        if self.http:
            await self.http.close()

    def _new_client(self, username: str, password: str) -> JournalClient:
        return JournalClient(
            self.http,
            username,
            password,
            api_url=self.cfg.journal_api_url,
            app_key=self.cfg.journal_app_key,
        )

    def client(self, user_id: int) -> JournalClient | None:
        if user_id in self._clients:
            return self._clients[user_id]
        account = self.store.journal_account(user_id)
        if account is None:
            return None
        password = self.vault.decrypt(account[1])
        if password is None:
            log.warning("Не удалось расшифровать пароль пользователя %s (сменился ключ?)", user_id)
            return None
        self._clients[user_id] = self._new_client(account[0], password)
        return self._clients[user_id]

    async def login(self, user_id: int, username: str, password: str) -> JournalClient:
        client = self._new_client(username, password)
        await client.login()
        self.store.save_journal_account(user_id, client.username, self.vault.encrypt(password))
        self._clients[user_id] = client
        self.auth_warned.discard(user_id)
        await self.update_profile(user_id, client)
        return client

    async def update_profile(self, user_id: int, client: JournalClient) -> None:
        """ФИО и группа из журнала — чтобы админ видел, кто есть кто."""
        try:
            info = await client.user_info()
        except JournalError:
            return
        self.store.set_journal_profile(user_id, info.get("full_name"), info.get("group_name"))

    def logout(self, user_id: int) -> None:
        self.store.delete_journal_account(user_id)
        self._clients.pop(user_id, None)
        self._items.pop(user_id, None)

    def remember(self, user_id: int, items: list[dict], ctx: tuple[int, int, int]) -> None:
        cache = self._items.setdefault(user_id, {})
        if len(cache) > 300:
            cache.clear()
        for item in items:
            if "id" in item:
                cache[int(item["id"])] = (item, ctx)

    def lookup(self, user_id: int, hw_id: int) -> tuple[dict, tuple[int, int, int]] | None:
        return self._items.get(user_id, {}).get(hw_id)


# --- Форматирование ---------------------------------------------------------------------


def clean(value, limit: int = 1500) -> str:
    """Текст из журнала → безопасный HTML для Telegram (теги убираем, длину режем)."""
    if value is None:
        return ""
    text = re.sub(r"<br\s*/?>|</p>", "\n", str(value), flags=re.I)
    text = html.unescape(re.sub(r"<[^>]+>", "", text)).strip()
    text = re.sub(r"\n{3,}", "\n\n", text)
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return html.escape(text)


def parse_date(value) -> date | None:
    if not value:
        return None
    try:
        return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def fmt_date(value) -> str:
    day = parse_date(value)
    return day.strftime("%d.%m.%Y") if day else clean(value)


def stud(item: dict) -> dict:
    return item.get("homework_stud") or {}


def subject(item: dict) -> str:
    return item.get("name_spec") or "Без предмета"


def item_line(n: int, item: dict, status: int) -> str:
    line = f"<b>{n}. {clean(subject(item), 80)}</b>\n{clean(item.get('theme'), 200) or '—'}\n"
    details = []
    if status in (CURRENT, OVERDUE) and item.get("completion_time"):
        details.append(f"🗓 до {fmt_date(item['completion_time'])}")
    mark = stud(item).get("mark")
    if mark is not None:
        details.append(f"⭐ {clean(mark)}")
    if item.get("fio_teach"):
        details.append(f"👤 {clean(item['fio_teach'], 60)}")
    return line + " · ".join(details)


def card_text(item: dict, status: int) -> str:
    lines = [
        f"<b>{clean(subject(item), 100)}</b> · {STATUS_TITLES.get(status, '')}",
        f"📌 <b>Тема:</b> {clean(item.get('theme'), 500) or '—'}",
    ]
    if item.get("fio_teach"):
        lines.append(f"👤 {clean(item['fio_teach'])}")
    dates = []
    if item.get("creation_time"):
        dates.append(f"выдано {fmt_date(item['creation_time'])}")
    if item.get("completion_time"):
        dates.append(f"сдать до {fmt_date(item['completion_time'])}")
    if dates:
        lines.append("🗓 " + ", ".join(dates))
    if item.get("comment"):
        lines.append(f"💬 {clean(item['comment'], 1200)}")
    if item.get("file_path"):
        lines.append("📎 К заданию приложен файл")

    answer = stud(item)
    if answer:
        lines.append("\n<b>Ваша работа</b>")
        if answer.get("creation_time"):
            lines.append(f"📤 Сдано {fmt_date(answer['creation_time'])}")
        if answer.get("stud_answer"):
            lines.append(f"✍️ {clean(answer['stud_answer'], 800)}")
        if answer.get("file_path"):
            lines.append("📎 Файл ответа загружен")
        if answer.get("mark") is not None:
            lines.append(f"⭐ <b>Оценка: {clean(answer['mark'])}</b>")
    comment = item.get("homework_comment") or {}
    if comment.get("text_comment"):
        lines.append(f"🗨 <b>Преподаватель:</b> {clean(comment['text_comment'], 800)}")
    return "\n".join(lines)


def channel_text(item: dict) -> str:
    lines = [
        "📚 <b>Домашнее задание</b>",
        f"<b>{clean(subject(item), 100)}</b>",
        f"📌 {clean(item.get('theme'), 500) or '—'}",
    ]
    if item.get("completion_time"):
        lines.append(f"🗓 Сдать до: {fmt_date(item['completion_time'])}")
    if item.get("fio_teach"):
        lines.append(f"👤 {clean(item['fio_teach'])}")
    if item.get("comment"):
        lines.append(f"💬 {clean(item['comment'], 2500)}")
    return "\n".join(lines)


# --- Клавиатуры ---------------------------------------------------------------------------


def site_button(kb: InlineKeyboardBuilder, cfg: Config, private: bool) -> None:
    """Сайт журнала внутри Telegram (мини-приложение); в группах — обычная ссылка."""
    if not cfg.journal_webapp_url:
        return
    if private:
        kb.button(text="🌐 Открыть сайт журнала", web_app=WebAppInfo(url=cfg.journal_webapp_url))
    else:
        kb.button(text="🌐 Открыть сайт журнала", url=cfg.journal_webapp_url)


def menu_keyboard(type_: int, counts: dict[int, int], cfg: Config, private: bool) -> InlineKeyboardMarkup:
    def label(status: int) -> str:
        n = counts.get(status)
        return STATUS_TITLES[status] + (f" ({n})" if n is not None else "")

    colors = {CURRENT: "primary", OVERDUE: "danger", ON_REVIEW: None, CHECKED: "success"}
    kb = InlineKeyboardBuilder()
    for status in (CURRENT, OVERDUE, ON_REVIEW, CHECKED):
        kb.button(text=label(status), callback_data=f"j:l:{type_}:{status}:1", style=colors[status])
    if type_ == HOMEWORK:
        kb.button(text="🧪 Лабораторные", callback_data=f"j:m:{LAB}")
    else:
        kb.button(text="📚 Домашние задания", callback_data=f"j:m:{HOMEWORK}")
    kb.button(text="🌙 Что на завтра", callback_data="j:tm", style="primary")
    kb.button(text="📤 Сдать домашку", callback_data="j:sub", style="success")
    kb.button(text="📅 Расписание", callback_data="j:s:0")
    kb.button(text="⭐ Оценки", callback_data="j:mk")
    kb.button(text="⚙️ Уведомления", callback_data="j:set")
    kb.button(text="🔄 Обновить", callback_data=f"j:m:{type_}")
    site_button(kb, cfg, private)
    kb.button(text="🚪 Выйти из журнала", callback_data="j:out", style="danger")
    kb.adjust(2, 2, 1, 1, 1, 2, 2, *([1] if cfg.journal_webapp_url else []), 1)
    return kb.as_markup()


def card_keyboard(item: dict, ctx: tuple[int, int, int], cfg: Config, user_id: int) -> InlineKeyboardMarkup:
    type_, status, page = ctx
    hw_id = item["id"]
    kb = InlineKeyboardBuilder()
    sizes = []
    if item.get("file_path"):
        kb.button(text="📥 Скачать задание", callback_data=f"j:dt:{hw_id}", style="primary")
        sizes.append(1)
    if stud(item).get("file_path"):
        kb.button(text="📎 Мой ответ", callback_data=f"j:ds:{hw_id}")
        sizes.append(1)
    if status in (CURRENT, OVERDUE):
        kb.button(text="📤 Сдать работу", callback_data=f"j:sb:{hw_id}", style="success")
        sizes.append(1)
    if status == ON_REVIEW and stud(item).get("id"):
        kb.button(text="🗑 Удалить ответ", callback_data=f"j:rm:{hw_id}", style="danger")
        sizes.append(1)
    if cfg.channel_id and cfg.is_admin(user_id):
        kb.button(text="📢 Опубликовать в канал", callback_data=f"j:ch:{hw_id}")
        sizes.append(1)
    kb.button(text="⬅️ К списку", callback_data=f"j:l:{type_}:{status}:{page}")
    sizes.append(1)
    kb.adjust(*sizes)
    return kb.as_markup()


def settings_keyboard(settings: dict[str, bool], hours: dict[str, int]) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for name, title in NOTIFY_OPTIONS.items():
        kb.button(
            text=("🔔 " if settings[name] else "🔕 ") + title,
            callback_data=f"j:tg:{name}",
            style="success" if settings[name] else None,
        )
        summary = SUMMARIES.get(name)
        if summary and settings[name]:
            kb.button(
                text=f"    🕗 Время {summary.label}: {hours[name]}:00 — сменить",
                callback_data=f"j:dh:{name}",
            )
    kb.button(text="⬅️ Меню", callback_data=f"j:m:{HOMEWORK}")
    kb.adjust(1)
    return kb.as_markup()


def back_to_menu() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="⬅️ Меню", callback_data=f"j:m:{HOMEWORK}")
    return kb.as_markup()


# --- Общие помощники ---------------------------------------------------------------------


def fit(text: str, limit: int = 4000) -> str:
    """Telegram принимает до 4096 символов. Режем по целой строке, чтобы не порвать HTML-тег."""
    if len(text) <= limit:
        return text
    cut = text.rfind("\n", 0, limit - 20)
    return text[: cut if cut > 0 else limit - 20] + "\n…"


async def show(target: Message | CallbackQuery, text: str, kb: InlineKeyboardMarkup | None = None) -> None:
    """В ответ на кнопку редактирует сообщение, в ответ на команду присылает новое."""
    text = fit(text)
    if isinstance(target, CallbackQuery):
        # Сообщения старше 48 часов Telegram отдаёт без текста — их не отредактировать.
        if isinstance(target.message, Message):
            try:
                await target.message.edit_text(text, reply_markup=kb, link_preview_options=NO_PREVIEW)
                return
            except TelegramBadRequest as e:
                if "not modified" in str(e):
                    return
        target = target.message
    await target.answer(text, reply_markup=kb, link_preview_options=NO_PREVIEW)


async def require_client(target: Message | CallbackQuery, hub: JournalHub) -> JournalClient | None:
    client = hub.client(target.from_user.id)
    if client is None:
        text = "Сначала войдите в журнал: /login"
        if isinstance(target, CallbackQuery):
            await target.answer(text, show_alert=True)
        else:
            await target.answer(text)
    return client


async def cached_item(callback: CallbackQuery, hub: JournalHub) -> tuple[dict, tuple[int, int, int]] | None:
    found = hub.lookup(callback.from_user.id, int(callback.data.rsplit(":", 1)[1]))
    if found is None:
        await callback.answer("Список устарел — откройте его заново.", show_alert=True)
    return found


@router.errors(ExceptionTypeFilter(JournalError, aiohttp.ClientError, asyncio.TimeoutError))
async def journal_failed(event: ErrorEvent) -> None:
    exc = event.exception
    if isinstance(exc, AuthError):
        text = f"🔐 {exc}\nВойдите заново: /login"
    elif isinstance(exc, JournalError) and (exc.status or 0) >= 500:
        text = (
            f"⚠️ Сайт журнала сейчас сбоит (ошибка {exc.status}) — это на стороне академии, "
            "бот трижды пробовал. Попробуйте через пару минут.\n"
            "Если не проходит долго — нажмите «🩺 Проверка» и пришлите результат."
        )
    elif isinstance(exc, JournalError):
        text = f"⚠️ {exc}"
    else:
        log.warning("Журнал недоступен: %r", exc)
        text = "⚠️ Журнал не отвечает. Попробуйте чуть позже."
    update = event.update
    message = update.message or (update.callback_query and update.callback_query.message)
    if update.callback_query:
        try:
            await update.callback_query.answer()
        except TelegramAPIError:
            pass
    if message:
        await message.answer(text, parse_mode=None)


# --- Клавиатура внизу экрана: одна кнопка — одно действие -----------------------------------

BTN_TOMORROW = "🌙 Что на завтра"
BTN_HW = "📝 Домашки"
BTN_SUBMIT = "📤 Сдать домашку"
BTN_SCHEDULE = "📅 Расписание"
BTN_CALC = "🧮 Калькулятор оценок"
BTN_MARKS = "⭐ Оценки"
BTN_MENU = "📚 Меню журнала"
BTN_SETTINGS = "⚙️ Уведомления"
BTN_SITE = "🌐 Сайт журнала"
BTN_LOGIN = "🔐 Войти в журнал"
BTN_WIDGET = "📱 Добавить виджет"
BTN_HELP = "❓ Помощь"
BTN_USERS = "👥 Пользователи"
BTN_CHECK = "🩺 Проверка"
# Старые надписи: у кого-то клавиатура ещё от прошлой версии.
OLD_TOMORROW = "🌙 На завтра"


def main_keyboard(cfg: Config, user_id: int, logged_in: bool) -> ReplyKeyboardMarkup:
    """Большие кнопки под полем ввода. Главное — на всю ширину и цветом."""
    rows: list[list[KeyboardButton]] = []
    if logged_in:
        rows.append([KeyboardButton(text=BTN_TOMORROW, style="primary")])
        rows.append([KeyboardButton(text=BTN_HW), KeyboardButton(text=BTN_SUBMIT, style="success")])
        rows.append([KeyboardButton(text=BTN_SCHEDULE), KeyboardButton(text=BTN_MARKS)])
        rows.append([KeyboardButton(text=BTN_CALC)])
        rows.append([KeyboardButton(text=BTN_MENU), KeyboardButton(text=BTN_SETTINGS)])
    else:
        rows.append([KeyboardButton(text=BTN_LOGIN, style="success")])
    extra = []
    if cfg.journal_webapp_url:
        extra.append(KeyboardButton(text=BTN_SITE, web_app=WebAppInfo(url=cfg.journal_webapp_url)))
    if logged_in:
        extra.append(KeyboardButton(text=BTN_CHECK))
    if extra:
        rows.append(extra)
    if logged_in and widget.URL:
        rows.append([KeyboardButton(text=BTN_WIDGET)])
    last = [KeyboardButton(text=BTN_HELP)]
    if cfg.is_admin(user_id):
        last.append(KeyboardButton(text=BTN_USERS))
    rows.append(last)
    return ReplyKeyboardMarkup(
        keyboard=rows,
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="Нажмите кнопку или пришлите файл с домашкой",
    )


def keyboard_for(message: Message, cfg: Config, hub: JournalHub) -> ReplyKeyboardMarkup | None:
    """Клавиатура только в личке: в группе она мешала бы всем участникам."""
    if message.chat.type != ChatType.PRIVATE or not cfg.can_use_journal(message.from_user.id):
        return None
    return main_keyboard(cfg, message.from_user.id, hub.client(message.from_user.id) is not None)


# Эти кнопки срабатывают в любой момент, даже посреди сдачи работы или входа:
# нажатие отменяет начатое и выполняет команду.
class Calculator(StatesGroup):
    target = State()


async def grade_groups(client):
    groups = {}
    for visit in await client.visits():
        name = str(visit.get("spec_name") or "Без предмета")
        day = parse_date(visit.get("date_visit"))
        for _, raw in visit_marks(visit):
            value = grades.goal(raw)
            if value is not None:
                groups.setdefault(name, []).append((day, value))
    return groups


def subject_key(name):
    return hashlib.sha256(name.encode()).hexdigest()[:24]


@router.message(Command("calc"))
@router.message(F.text == BTN_CALC)
async def calculator(message: Message, state: FSMContext, hub: JournalHub):
    if message.chat.type != ChatType.PRIVATE:
        await message.answer("Откройте /calc в личном чате с ботом.")
        return
    await state.clear()
    client = await require_client(message, hub)
    if not client:
        return
    groups = await grade_groups(client)
    if not groups:
        await message.answer("В журнале пока нет оценок от 1 до 5.")
        return
    names = sorted(groups)
    for i in range(0, len(names), 50):
        kb = InlineKeyboardBuilder()
        for name in names[i:i+50]:
            avg = grades.average([v for _, v in groups[name]])
            kb.button(text=f"{name[:50]} · {grades.fmt(avg)}", callback_data="calc:" + subject_key(name))
        kb.adjust(1)
        await message.answer("🧮 Выберите предмет", reply_markup=kb.as_markup())


@router.callback_query(F.data.startswith("calc:"))
async def pick_grade(callback: CallbackQuery, state: FSMContext, hub: JournalHub):
    if not callback.message or callback.message.chat.type != ChatType.PRIVATE:
        await callback.answer("Используйте /calc в личке.")
        return
    await callback.answer()
    client = await require_client(callback, hub)
    if not client:
        return
    groups = await grade_groups(client)
    name = next((n for n in groups if subject_key(n) == callback.data[5:]), None)
    if not name:
        await callback.message.answer("Список изменился. Откройте /calc заново.")
        return
    await state.clear()
    await state.set_state(Calculator.target)
    await state.set_data({"subject": name})
    avg = grades.average([v for _, v in groups[name]])
    await callback.message.answer(f"<b>{html.escape(name[:100])}</b> · сейчас {grades.fmt(avg)}\n"
                                  "Какой средний балл хотите? Напишите число от 1 до 5, например 4,65.\n/cancel — отмена.")


@router.message(Command("widget", "widget_off"))
@router.message(F.text == BTN_WIDGET)
async def widget_link(message: Message, state: FSMContext, hub: JournalHub, cfg: Config):
    if message.chat.type != ChatType.PRIVATE or not widget.URL:
        await message.answer("Виджет доступен в личке после настройки сервера.")
        return
    await state.clear()
    if not await require_client(message, hub):
        return
    uid = message.from_user.id
    if message.text.startswith("/widget_off"):
        with hub.store.conn as db:
            db.execute("DELETE FROM widgets WHERE uid=?", (uid,))
        await message.answer("Доступ виджета отключён.")
        return
    key = widget.issue(hub.store, uid, "link")
    kb = InlineKeyboardBuilder()
    kb.button(text="Установить на iPhone", url=f"{widget.URL}/install#{key}")
    await message.answer("Одноразовая ссылка действует 15 минут. Не пересылайте её. "
                         "Подключение заменит предыдущий виджет. Отключить — /widget_off",
                         reply_markup=kb.as_markup(), protect_content=True)


@router.message(F.text == BTN_HW)
async def kb_hw(message: Message, state: FSMContext, hub: JournalHub) -> None:
    await state.clear()
    if client := await require_client(message, hub):
        await send_list(message, hub, client, HOMEWORK, CURRENT, 1)


@router.message(F.text.in_({BTN_TOMORROW, OLD_TOMORROW}))
async def kb_tomorrow(message: Message, state: FSMContext, cfg: Config, hub: JournalHub) -> None:
    await state.clear()
    if client := await require_client(message, hub):
        text, kb, _ = await build_tomorrow(client, cfg, hub, message.from_user.id)
        await show(message, text, kb)


@router.message(F.text == BTN_SCHEDULE)
async def kb_schedule(message: Message, state: FSMContext, cfg: Config, hub: JournalHub) -> None:
    await state.clear()
    if client := await require_client(message, hub):
        await send_schedule(message, client, cfg, 0)


@router.message(F.text == BTN_MARKS)
async def kb_marks(message: Message, state: FSMContext, hub: JournalHub) -> None:
    await state.clear()
    if client := await require_client(message, hub):
        await send_marks(message, client)


@router.message(F.text == BTN_MENU)
async def kb_menu(message: Message, state: FSMContext, cfg: Config, hub: JournalHub) -> None:
    await state.clear()
    if client := await require_client(message, hub):
        await send_menu(message, client, HOMEWORK, cfg, hub)


@router.message(F.text == BTN_SETTINGS)
async def kb_settings(message: Message, state: FSMContext, cfg: Config, store: Store, hub: JournalHub) -> None:
    await state.clear()
    if await require_client(message, hub):
        await show(message, settings_text(cfg), user_settings_keyboard(store, message.from_user.id))


async def run_check(client: JournalClient, cfg: Config) -> str:
    """Проверяет по шагам, что отвечает журнал. Показывает только «работает / ошибка» и
    названия полей — без оценок, имён и паролей, чтобы скриншот можно было переслать."""
    lines = [
        f"🩺 <b>Проверка связи с журналом</b>\nВерсия бота: {BOT_VERSION}\n"
        f"Часовой пояс: {cfg.timezone}, сейчас {datetime.now(ZoneInfo(cfg.timezone)):%d.%m %H:%M}\n"
    ]

    async def step(title: str, action) -> None:
        started = time.monotonic()
        try:
            detail = await action()
            ms = int((time.monotonic() - started) * 1000)
            lines.append(f"✅ {title} ({ms} мс)" + (f"\n    {detail}" if detail else ""))
        except Exception as e:  # noqa: BLE001 — здесь важно показать любую ошибку
            log.warning("Проверка «%s» не прошла", title, exc_info=e)
            lines.append(f"❌ <b>{title}</b>\n    {type(e).__name__}: {html.escape(str(e)[:250])}")

    async def login():
        await client.login()
        return ""

    async def profile():
        info = await client.user_info(refresh=True)
        group = "группа найдена" if info.get("current_group_id") else "id группы нет"
        return f"{group}; полей: {len(info)}"

    async def counts():
        found = await client.homework_counts(HOMEWORK)
        names = {**STATUS_TITLES, 4: "Всего", 5: "🗑 Удалённые"}
        return ", ".join(f"{names.get(k, k)}: {v}" for k, v in sorted(found.items())) or "пусто"

    def homework_step(status: int, type_: int):
        async def action():
            page = await client.homework(status, type_)
            return f"заданий на 1-й странице: {len(page.items)}"
        return action

    async def schedule():
        day = datetime.now(ZoneInfo(cfg.timezone)).date()
        found, fields = [], []
        for offset in range(7):
            current = day + timedelta(days=offset)
            lessons = await client.schedule(current)
            if lessons:
                found.append(f"{current:%d.%m}: {len(lessons)}")
                fields = fields or sorted(lessons[0])
        if not found:
            return "на 7 дней вперёд уроков нет"
        return "уроков по дням: " + ", ".join(found) + "\n    поля урока: " + ", ".join(fields)

    async def visits():
        found = await client.visits()
        with_marks = sum(1 for v in found if visit_marks(v))
        return f"записей: {len(found)}, с оценками: {with_marks}"

    await step("Вход в журнал", login)
    await step("Профиль", profile)
    await step("Счётчики ДЗ", counts)
    for status in (CURRENT, OVERDUE, ON_REVIEW, CHECKED):
        await step(f"ДЗ — {STATUS_TITLES[status]}", homework_step(status, HOMEWORK))
    await step("Лабораторные — текущие", homework_step(CURRENT, LAB))
    if client.debug_fields:
        lines.append("    поля задания: " + ", ".join(client.debug_fields))
    await step("Расписание (неделя)", schedule)
    await step("Оценки и посещения", visits)
    lines.append("\nЕсли есть ❌ — перешлите это сообщение разработчику.")
    return "\n".join(lines)


@router.message(Command("check"))
@router.message(F.text == BTN_CHECK)
async def kb_check(message: Message, state: FSMContext, cfg: Config, hub: JournalHub) -> None:
    await state.clear()
    if client := await require_client(message, hub):
        wait = await message.answer("🩺 Проверяю журнал, это займёт 10–30 секунд…")
        text = await run_check(client, cfg)
        try:
            await wait.delete()
        except TelegramAPIError:
            pass
        await message.answer(fit(text))


@router.message(Command("submit"))
@router.message(F.text == BTN_SUBMIT)
async def kb_submit(message: Message, state: FSMContext, hub: JournalHub) -> None:
    await state.clear()
    if client := await require_client(message, hub):
        await send_submit_choice(message, hub, client, from_file=False)


@router.message(F.text == BTN_LOGIN)
async def kb_login(message: Message, state: FSMContext) -> None:
    if message.chat.type != ChatType.PRIVATE:
        await message.answer("Входить в журнал можно только в личке с ботом.")
        return
    await login_start(message, state)


# --- Вход и выход --------------------------------------------------------------------------


@router.message(Command("login"), F.chat.type == ChatType.PRIVATE)
async def login_start(message: Message, state: FSMContext) -> None:
    await state.set_state(JournalLogin.username)
    await message.answer(
        "Введите логин от электронного журнала (тот же, что на journal.top-academy.ru).\n\n"
        "🔒 Пароль хранится зашифрованным и никому не показывается. Администратор бота "
        "видит только ваше имя в Telegram, логин, ФИО и группу — не пароль и не оценки.\n"
        "/cancel — отмена."
    )


@router.message(Command("logout"))
async def logout_cmd(message: Message, state: FSMContext, cfg: Config, hub: JournalHub) -> None:
    await state.clear()
    hub.logout(message.from_user.id)
    await message.answer(
        "🚪 Вы вышли из журнала, логин и пароль удалены из бота.",
        reply_markup=keyboard_for(message, cfg, hub),
    )


@router.message(Calculator.target, F.text, ~F.text.startswith("/"))
async def calculate_goal(message: Message, state: FSMContext, hub: JournalHub):
    target = grades.goal(message.text)
    if target is None:
        await message.answer("Введите число от 1 до 5, например 4,5 или 4.75. Отмена — /cancel.")
        return
    client = await require_client(message, hub)
    if not client:
        await state.clear()
        return
    name = (await state.get_data())["subject"]
    values = [v for _, v in (await grade_groups(client)).get(name, [])]
    await state.clear()
    await message.answer(grades.result(name, values, target) if values else "Оценки изменились. Откройте /calc заново.")


@router.message(StateFilter(JournalLogin.username), F.text, ~F.text.startswith("/"))
async def login_username(message: Message, state: FSMContext) -> None:
    await state.update_data(username=message.text.strip())
    await state.set_state(JournalLogin.password)
    await message.answer("Теперь пароль. Сообщение с паролем я сразу удалю из чата.")


@router.message(StateFilter(JournalLogin.password), F.text, ~F.text.startswith("/"))
async def login_password(message: Message, state: FSMContext, cfg: Config, hub: JournalHub) -> None:
    username = (await state.get_data())["username"]
    await state.clear()
    try:
        await message.delete()
    except TelegramAPIError:
        pass
    wait = await message.answer("🔐 Вхожу в журнал…")
    try:
        client = await hub.login(message.from_user.id, username, message.text)
    except AuthError as e:
        await wait.edit_text(f"❌ {html.escape(str(e))}\nПопробуйте ещё раз: /login")
        return
    await wait.delete()
    await message.answer(
        "✅ Готово! Пароль сохранён в зашифрованном виде — бот сам продлевает вход.\n"
        "Уведомления о новых ДЗ и оценках включены, настроить — «⚙️ Уведомления».\n\n"
        "👇 Внизу появились кнопки: домашки, что на завтра, расписание, оценки.",
        reply_markup=keyboard_for(message, cfg, hub),
    )
    await send_menu(message, client, HOMEWORK, cfg, hub)


@router.callback_query(F.data == "j:out")
async def logout_button(callback: CallbackQuery, state: FSMContext, cfg: Config, hub: JournalHub) -> None:
    await state.clear()
    hub.logout(callback.from_user.id)
    await callback.answer()
    await show(callback, "🚪 Вы вышли из журнала, логин и пароль удалены из бота.")
    if isinstance(callback.message, Message) and callback.message.chat.type == ChatType.PRIVATE:
        await callback.message.answer(
            "Войти снова — кнопка «🔐 Войти в журнал».",
            reply_markup=main_keyboard(cfg, callback.from_user.id, False),
        )


# --- Меню и списки ----------------------------------------------------------------------------


async def send_menu(
    target: Message | CallbackQuery, client: JournalClient, type_: int, cfg: Config, hub: JournalHub
) -> None:
    # Меню показываем, даже если журнал не отдал профиль или счётчики.
    try:
        info = await client.user_info()
    except (JournalError, aiohttp.ClientError, asyncio.TimeoutError) as e:
        if isinstance(e, AuthError):
            raise
        log.warning("Профиль не загрузился: %s", e)
        info = {}
    try:
        counts = await client.homework_counts(type_)
    except (JournalError, aiohttp.ClientError, asyncio.TimeoutError) as e:
        if isinstance(e, AuthError):
            raise
        log.warning("Счётчики ДЗ не загрузились: %s", e)
        counts = {}
    hub.store.set_journal_profile(target.from_user.id, info.get("full_name"), info.get("group_name"))
    who = " · ".join(clean(x) for x in (info.get("full_name"), info.get("group_name")) if x)
    text = f"📚 <b>Электронный журнал</b>\n{who}\n\nРаздел: <b>{TYPE_TITLES[type_]}</b>"
    chat = target.message.chat if isinstance(target, CallbackQuery) else target.chat
    await show(target, text, menu_keyboard(type_, counts, cfg, chat.type == ChatType.PRIVATE))


@router.message(Command("journal", "menu"))
async def menu_cmd(message: Message, state: FSMContext, cfg: Config, hub: JournalHub) -> None:
    await state.clear()
    if client := await require_client(message, hub):
        await send_menu(message, client, HOMEWORK, cfg, hub)


@router.message(Command("site"))
async def site_cmd(message: Message, cfg: Config) -> None:
    if not cfg.journal_webapp_url:
        await message.answer("Ссылка на сайт журнала не настроена (JOURNAL_WEBAPP_URL).")
        return
    kb = InlineKeyboardBuilder()
    site_button(kb, cfg, message.chat.type == ChatType.PRIVATE)
    await message.answer(
        "🌐 Сайт журнала откроется прямо в Telegram. Войти там нужно отдельно — "
        "это обычный сайт академии, бот туда ничего не передаёт.",
        reply_markup=kb.as_markup(),
    )


@router.callback_query(F.data.startswith("j:m:"))
async def menu_button(callback: CallbackQuery, cfg: Config, hub: JournalHub) -> None:
    if client := await require_client(callback, hub):
        await callback.answer()
        await send_menu(callback, client, int(callback.data.split(":")[2]), cfg, hub)


async def send_list(
    target: Message | CallbackQuery, hub: JournalHub, client: JournalClient, type_: int, status: int, page: int
) -> None:
    result = await client.homework(status, type_, page)
    hub.remember(target.from_user.id, result.items, (type_, status, page))
    title = f"{STATUS_TITLES[status]} {TYPE_TITLES[type_]}"
    if page > 1:
        title += f", стр. {page}"
    if result.items:
        body = "\n\n".join(item_line((page - 1) * 6 + n, item, status) for n, item in enumerate(result.items, 1))
    else:
        body = "Здесь пусто 🎉"
    text = f"<b>{title}</b>\n\n{body}"

    kb = InlineKeyboardBuilder()
    for n, item in enumerate(result.items, (page - 1) * 6 + 1):
        label = f"{n}. {subject(item)} — {item.get('theme') or ''}"
        kb.button(text=label[:60], callback_data=f"j:h:{item['id']}")
    nav = 0
    if page > 1:
        kb.button(text="◀️ Назад", callback_data=f"j:l:{type_}:{status}:{page - 1}")
        nav += 1
    if result.has_next:
        kb.button(text="Дальше ▶️", callback_data=f"j:l:{type_}:{status}:{page + 1}")
        nav += 1
    kb.button(text="⬅️ Меню", callback_data=f"j:m:{type_}")
    kb.adjust(*([1] * len(result.items)), *([nav] if nav else []), 1)
    await show(target, text, kb.as_markup())


@router.message(Command("hw"))
async def hw_cmd(message: Message, state: FSMContext, hub: JournalHub) -> None:
    await state.clear()
    if client := await require_client(message, hub):
        await send_list(message, hub, client, HOMEWORK, CURRENT, 1)


@router.callback_query(F.data.startswith("j:l:"))
async def list_button(callback: CallbackQuery, hub: JournalHub) -> None:
    if client := await require_client(callback, hub):
        _, _, type_, status, page = callback.data.split(":")
        await callback.answer()
        await send_list(callback, hub, client, int(type_), int(status), int(page))


@router.callback_query(F.data.startswith("j:h:"))
async def card_button(callback: CallbackQuery, cfg: Config, hub: JournalHub) -> None:
    if (found := await cached_item(callback, hub)) is None:
        return
    item, ctx = found
    await callback.answer()
    await show(callback, card_text(item, ctx[1]), card_keyboard(item, ctx, cfg, callback.from_user.id))


# --- Файлы ---------------------------------------------------------------------------------------


@router.callback_query(F.data.startswith("j:dt:") | F.data.startswith("j:ds:"))
async def download_button(callback: CallbackQuery, bot: Bot, hub: JournalHub) -> None:
    if (client := await require_client(callback, hub)) is None:
        return
    if (found := await cached_item(callback, hub)) is None:
        return
    item, _ = found
    source = item if callback.data.startswith("j:dt:") else stud(item)
    path = source.get("file_path")
    if not path:
        await callback.answer("Файла нет.", show_alert=True)
        return
    await callback.answer("Скачиваю…")
    await bot.send_chat_action(callback.message.chat.id, "upload_document")
    caption = f"{clean(subject(item), 100)} — {clean(item.get('theme'), 600)}"
    try:
        file = await client.download(path, source.get("filename"))
    except JournalError as e:
        await callback.message.answer(
            f"⚠️ {html.escape(str(e))}\nПопробуйте открыть файл по ссылке: {html.escape(client.file_url(path))}"
        )
        return
    await callback.message.answer_document(BufferedInputFile(file.data, file.name), caption=caption)


# --- Сдача работы ---------------------------------------------------------------------------------


async def send_submit_choice(
    target: Message | CallbackQuery, hub: JournalHub, client: JournalClient, from_file: bool
) -> None:
    """Список заданий, которые можно сдать (текущие и просроченные, ДЗ и лабораторные)."""
    user_id = target.from_user.id
    choices: list[tuple[dict, int]] = []
    for type_ in (HOMEWORK, LAB):
        for status in (CURRENT, OVERDUE):
            items = await all_homework(client, status, type_, max_pages=3)
            hub.remember(user_id, items, (type_, status, 1))
            choices += [(item, status) for item in items]
    if not choices:
        await show(target, "🎉 Сдавать нечего — текущих и просроченных заданий нет.", back_to_menu())
        return
    choices.sort(key=lambda c: (c[1] != OVERDUE, str(c[0].get("completion_time") or "9999")))
    kb = InlineKeyboardBuilder()
    action = "j:sf" if from_file else "j:sb"
    for item, status in choices[:20]:
        deadline = f" · до {fmt_date(item['completion_time'])[:5]}" if item.get("completion_time") else ""
        kb.button(
            text=f"{'⏰ ' if status == OVERDUE else ''}{subject(item)} — {item.get('theme') or ''}"[:50] + deadline,
            callback_data=f"{action}:{item['id']}",
            style="danger" if status == OVERDUE else None,
        )
    kb.button(text="❌ Отмена", callback_data="j:t:x" if from_file else f"j:m:{HOMEWORK}")
    kb.adjust(1)
    if from_file:
        text = "📎 Файл получил. <b>На какое задание это ответ?</b>"
    else:
        text = (
            "📤 <b>Что сдаём?</b> Выберите задание, потом пришлите файл, фото или текст.\n\n"
            "💡 Можно ещё проще: просто пришлите файл в чат — бот спросит, к какому он заданию."
        )
    if any(status == OVERDUE for _, status in choices):
        text += "\n⏰ — просроченные (красные), их тоже можно сдать."
    await show(target, text, kb.as_markup())


@router.callback_query(F.data == "j:sub")
async def submit_menu_button(callback: CallbackQuery, state: FSMContext, hub: JournalHub) -> None:
    await state.clear()
    if client := await require_client(callback, hub):
        await callback.answer()
        await send_submit_choice(callback, hub, client, from_file=False)


def time_keyboard() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for minutes, label in TIME_CHOICES:
        kb.button(text=label, callback_data=f"j:t:{minutes}", style="primary")
    kb.button(text="❌ Отмена", callback_data="j:t:x", style="danger")
    kb.adjust(3, 3, 1)
    return kb.as_markup()


async def ask_time(target: Message | CallbackQuery, item: dict | None, file_name: str | None, text: str) -> None:
    summary = []
    if item:
        summary.append(f"📌 {clean(subject(item), 80)} — {clean(item.get('theme'), 150)}")
    if file_name:
        summary.append(f"📎 {html.escape(file_name)}")
    if text:
        summary.append(f"✍️ {html.escape(text[:300])}")
    await show(
        target,
        "Отправлю в журнал:\n" + "\n".join(summary) + "\n\n⏱ <b>Сколько времени заняло задание?</b> "
        "Нажмите — и работа уйдёт на проверку.",
        time_keyboard(),
    )


def file_from(message: Message) -> tuple[str | None, str | None, str | None]:
    """(file_id, имя файла, ошибка) из документа или фото."""
    if message.document:
        if (message.document.file_size or 0) > TG_DOWNLOAD_LIMIT:
            return None, None, (
                "Telegram даёт ботам скачивать файлы только до 20 МБ. "
                "Сожмите файл или загрузите его на диск и пришлите ссылку текстом."
            )
        return message.document.file_id, message.document.file_name or "answer", None
    if message.photo:
        return message.photo[-1].file_id, f"photo_{message.message_id}.jpg", None
    return None, None, None


@router.callback_query(F.data.startswith("j:sb:"))
async def submit_start(callback: CallbackQuery, state: FSMContext, hub: JournalHub) -> None:
    if (found := await cached_item(callback, hub)) is None:
        return
    item, _ = found
    await state.set_state(Submitting.answer)
    await state.update_data(hw_id=item["id"])
    await callback.answer()
    await callback.message.answer(
        f"📤 Сдаём «{clean(item.get('theme'), 200)}» ({clean(subject(item), 80)}).\n\n"
        "Пришлите ответ одним сообщением: файл (документ или фото) и/или текст. "
        "Текст можно написать подписью к файлу.\n"
        "Журнал принимает один файл — если их несколько, упакуйте в zip-архив.\n"
        "/cancel — отмена."
    )


@router.message(StateFilter(Submitting.answer), F.document | F.photo | F.text, ~F.text.startswith("/"))
async def submit_answer(message: Message, state: FSMContext, hub: JournalHub) -> None:
    file_id, file_name, error = file_from(message)
    if error:
        await message.answer(error)
        return
    text = (message.text or message.caption or "").strip()
    if not file_id and not text:
        await message.answer("Пришлите файл или текст ответа.")
        return
    await state.update_data(file_id=file_id, file_name=file_name, text=text)
    await state.set_state(Submitting.time)
    found = hub.lookup(message.from_user.id, int((await state.get_data())["hw_id"]))
    await ask_time(message, found[0] if found else None, file_name, text)


@router.message(StateFilter(Submitting.time, Submitting.choose), ~F.text.startswith("/"))
async def submit_waiting_time(message: Message) -> None:
    await message.answer("Выберите вариант кнопкой выше или /cancel для отмены.")


@router.callback_query(StateFilter(Submitting.choose), F.data.startswith("j:sf:"))
async def submit_file_for(callback: CallbackQuery, state: FSMContext, hub: JournalHub) -> None:
    """Файл прислали без выбора задания — теперь задание выбрано."""
    if (found := await cached_item(callback, hub)) is None:
        return
    item, _ = found
    await state.update_data(hw_id=item["id"])
    await state.set_state(Submitting.time)
    data = await state.get_data()
    await callback.answer()
    await ask_time(callback, item, data.get("file_name"), data.get("text") or "")


@router.callback_query(F.data.startswith("j:sf:"))
async def submit_file_stale(callback: CallbackQuery) -> None:
    await callback.answer("Пришлите файл ещё раз.", show_alert=True)


@router.callback_query(F.data == "j:t:x")
async def submit_cancel(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await callback.answer()
    await show(callback, "Отменено.", back_to_menu())


@router.callback_query(StateFilter(Submitting.time), F.data.startswith("j:t:"))
async def submit_send(callback: CallbackQuery, state: FSMContext, bot: Bot, hub: JournalHub) -> None:
    choice = callback.data.split(":")[2]
    if choice == "x":
        await state.clear()
        await show(callback, "Отменено.")
        await callback.answer()
        return
    if (client := await require_client(callback, hub)) is None:
        return
    data = await state.get_data()
    await state.clear()
    await callback.answer("Отправляю…")
    if isinstance(callback.message, Message):
        await callback.message.edit_reply_markup(reply_markup=None)
    file = None
    if data.get("file_id"):
        buffer = await bot.download(data["file_id"])
        file = DownloadedFile(data["file_name"], buffer.read())
    await client.submit(data["hw_id"], data.get("text") or None, file, int(choice))
    kb = InlineKeyboardBuilder()
    kb.button(text="📤 Сдать ещё", callback_data="j:sub", style="success")
    kb.button(text="⬅️ Меню", callback_data=f"j:m:{HOMEWORK}")
    kb.adjust(2)
    await callback.message.answer("✅ Работа отправлена на проверку!", reply_markup=kb.as_markup())


@router.callback_query(F.data.startswith("j:t:"))
async def submit_stale(callback: CallbackQuery) -> None:
    await callback.answer("Эта отправка уже неактуальна.", show_alert=True)


@router.message(StateFilter(None), F.document | F.photo, F.chat.type == ChatType.PRIVATE)
async def submit_loose_file(message: Message, state: FSMContext, hub: JournalHub) -> None:
    """Прислали файл просто так — значит, это сделанная домашка. Спросим, к какому заданию."""
    if (client := await require_client(message, hub)) is None:
        return
    file_id, file_name, error = file_from(message)
    if error:
        await message.answer(error)
        return
    await state.set_state(Submitting.choose)
    await state.update_data(file_id=file_id, file_name=file_name, text=(message.caption or "").strip())
    await send_submit_choice(message, hub, client, from_file=True)


@router.callback_query(F.data.startswith("j:rm:"))
async def delete_ask(callback: CallbackQuery, hub: JournalHub) -> None:
    if (found := await cached_item(callback, hub)) is None:
        return
    item, _ = found
    kb = InlineKeyboardBuilder()
    kb.button(text="🗑 Да, удалить", callback_data=f"j:rmy:{item['id']}", style="danger")
    kb.button(text="Отмена", callback_data=f"j:h:{item['id']}")
    await callback.answer()
    await show(callback, f"Удалить сданную работу по «{clean(item.get('theme'), 200)}»?", kb.as_markup())


@router.callback_query(F.data.startswith("j:rmy:"))
async def delete_confirm(callback: CallbackQuery, hub: JournalHub) -> None:
    if (client := await require_client(callback, hub)) is None:
        return
    if (found := await cached_item(callback, hub)) is None:
        return
    item, ctx = found
    await client.delete_answer(int(stud(item)["id"]))
    await callback.answer("Удалено")
    await send_list(callback, hub, client, ctx[0], ctx[1], 1)


# --- Публикация в канал --------------------------------------------------------------------------


@router.callback_query(F.data.startswith("j:ch:"))
async def channel_ask(callback: CallbackQuery, cfg: Config, hub: JournalHub) -> None:
    if not (cfg.channel_id and cfg.is_admin(callback.from_user.id)):
        await callback.answer("Публикация доступна администратору, если задан CHANNEL_ID.", show_alert=True)
        return
    if (found := await cached_item(callback, hub)) is None:
        return
    item, _ = found
    kb = InlineKeyboardBuilder()
    kb.button(text="📢 Опубликовать", callback_data=f"j:chy:{item['id']}", style="primary")
    kb.button(text="Отмена", callback_data=f"j:h:{item['id']}")
    await callback.answer()
    await show(
        callback,
        f"Так задание уйдёт в {html.escape(cfg.channel_id)}"
        + (" (с файлом)" if item.get("file_path") else "")
        + ":\n\n"
        + channel_text(item),
        kb.as_markup(),
    )


@router.callback_query(F.data.startswith("j:chy:"))
async def channel_publish(callback: CallbackQuery, bot: Bot, cfg: Config, hub: JournalHub) -> None:
    if not (cfg.channel_id and cfg.is_admin(callback.from_user.id)):
        await callback.answer()
        return
    if (client := await require_client(callback, hub)) is None:
        return
    if (found := await cached_item(callback, hub)) is None:
        return
    item, ctx = found
    await callback.answer("Публикую…")
    text = channel_text(item)
    try:
        sent = await bot.send_message(cfg.channel_id, text, link_preview_options=NO_PREVIEW)
        if item.get("file_path"):
            try:
                file = await client.download(item["file_path"], item.get("filename"))
                await bot.send_document(
                    cfg.channel_id, BufferedInputFile(file.data, file.name), reply_to_message_id=sent.message_id
                )
            except JournalError as e:
                await callback.message.answer(f"⚠️ Текст опубликован, а файл нет: {html.escape(str(e))}")
    except TelegramBadRequest as e:
        await callback.message.answer(f"⚠️ Не удалось опубликовать: {html.escape(e.message)}")
        return
    link = f"\nhttps://t.me/{cfg.channel_id[1:]}/{sent.message_id}" if cfg.channel_id.startswith("@") else ""
    kb = InlineKeyboardBuilder()
    kb.button(text="⬅️ К заданию", callback_data=f"j:h:{item['id']}")
    await show(callback, f"✅ Задание опубликовано в канал{link}", kb.as_markup())


# --- Расписание и оценки ------------------------------------------------------------------------


WEEKDAYS = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")


def lesson_subject(lesson: dict) -> str:
    return str(lesson.get("subject_name") or lesson.get("spec_name") or lesson.get("name") or "")


async def send_schedule(target: Message | CallbackQuery, client: JournalClient, cfg: Config, offset: int) -> None:
    day = datetime.now(ZoneInfo(cfg.timezone)).date() + timedelta(days=offset)
    lessons = await client.schedule(day)
    names = {0: "сегодня", 1: "завтра", -1: "вчера"}
    title = f"📅 <b>Расписание на {WEEKDAYS[day.weekday()]}, {day:%d.%m}</b>"
    if offset in names:
        title += f" ({names[offset]})"
    rows = []
    for lesson in lessons:
        start = str(lesson.get("started_at") or "")[:5]
        end = str(lesson.get("finished_at") or "")[:5]
        row = f"<b>{clean(lesson.get('lesson'))}. {start}–{end}</b> {clean(lesson_subject(lesson), 100)}"
        extra = [clean(lesson.get(k), 60) for k in ("teacher_name", "room_name") if lesson.get(k)]
        if extra:
            row += "\n    " + " · ".join(extra)
        rows.append(row)
    text = title + "\n\n" + ("\n".join(rows) if rows else "Уроков нет 🎉")
    kb = InlineKeyboardBuilder()
    kb.button(text="◀️", callback_data=f"j:s:{offset - 1}")
    kb.button(text="Сегодня", callback_data="j:s:0")
    kb.button(text="▶️", callback_data=f"j:s:{offset + 1}")
    kb.button(text="⬅️ Меню", callback_data=f"j:m:{HOMEWORK}")
    kb.adjust(3, 1)
    await show(target, text, kb.as_markup())


@router.message(Command("schedule"))
async def schedule_cmd(message: Message, command: CommandObject, state: FSMContext, cfg: Config, hub: JournalHub) -> None:
    await state.clear()
    if client := await require_client(message, hub):
        offset = 1 if (command.args or "").strip().lower().startswith("завтра") else 0
        await send_schedule(message, client, cfg, offset)


@router.callback_query(F.data.startswith("j:s:"))
async def schedule_button(callback: CallbackQuery, cfg: Config, hub: JournalHub) -> None:
    if client := await require_client(callback, hub):
        await callback.answer()
        await send_schedule(callback, client, cfg, int(callback.data.split(":")[2]))


# --- Что на завтра -----------------------------------------------------------------------------


async def all_homework(client: JournalClient, status: int, type_: int, max_pages: int = 5) -> list[dict]:
    items: list[dict] = []
    for page in range(1, max_pages + 1):
        result = await client.homework(status, type_, page)
        items += result.items
        if not result.has_next or not result.items:
            break
    return items


def same_subject(a: str, b: str) -> bool:
    """Предмет в расписании и в ДЗ иногда пишут по-разному: «Python» и «Основы Python»."""
    a, b = a.casefold().strip(), b.casefold().strip()
    return bool(a and b) and (a == b or a in b or b in a)


async def build_tomorrow(
    client: JournalClient, cfg: Config, hub: JournalHub, user_id: int, offset: int = 1, greeting: bool = False
) -> tuple[str, InlineKeyboardMarkup, bool]:
    """Уроки на день + что сдать к этому дню + ДЗ по предметам этого дня.

    Возвращает текст, кнопки и флаг «есть о чём сообщить» (для вечерней сводки).
    """
    day = datetime.now(ZoneInfo(cfg.timezone)).date() + timedelta(days=offset)
    problems: list[str] = []

    async def safe(what: str, action, default):
        # Одна сломанная часть (например, расписание) не должна ронять всю сводку.
        try:
            return await action
        except AuthError:
            raise
        except (JournalError, aiohttp.ClientError, asyncio.TimeoutError) as e:
            log.warning("Сводка: %s не загрузилось: %s", what, e)
            problems.append(f"⚠️ {what} не загрузилось: {html.escape(str(e)[:150])}")
            return default

    lessons = await safe("Расписание", client.schedule(day), [])
    pending: list[tuple[dict, int]] = []
    overdue = 0
    for type_, name in ((HOMEWORK, "Домашки"), (LAB, "Лабораторные")):
        items = await safe(name, all_homework(client, CURRENT, type_), [])
        hub.remember(user_id, items, (type_, CURRENT, 1))
        pending += [(item, type_) for item in items]
        overdue += len(await safe(f"{name} (просроченные)", all_homework(client, OVERDUE, type_, max_pages=3), []))

    subjects = [lesson_subject(lesson) for lesson in lessons]
    due, for_lessons = [], []
    for item, type_ in pending:
        deadline = parse_date(item.get("completion_time"))
        if deadline is not None and deadline <= day:
            due.append(item)
        elif any(same_subject(subject(item), s) for s in subjects):
            for_lessons.append(item)
    due.sort(key=lambda i: str(i.get("completion_time") or ""))
    for_lessons.sort(key=lambda i: str(i.get("completion_time") or "9999"))

    when = {0: "Сегодня", 1: "Завтра"}.get(offset, "")
    icon = "☀️" if offset == 0 else "🌙"
    lines = [f"{icon} <b>{when}, {WEEKDAYS[day.weekday()]} {day:%d.%m}</b>".replace("<b>, ", "<b>")]
    if greeting:
        lines.insert(0, "Доброе утро! 👋" if offset == 0 else "Добрый вечер! 👋")
    if lessons:
        first = str(lessons[0].get("started_at") or "")[:5]
        lines.append(f"\n📅 <b>Уроки</b> (первый в {first}):" if first else "\n📅 <b>Уроки</b>:")
        for lesson in lessons:
            room = f" · {clean(lesson.get('room_name'), 30)}" if lesson.get("room_name") else ""
            lines.append(
                f"{clean(lesson.get('lesson'))}. {str(lesson.get('started_at') or '')[:5]} "
                f"{clean(lesson_subject(lesson), 80)}{room}"
            )
    else:
        lines.append("\n📅 Уроков нет 🎉")

    def hw_line(item: dict) -> str:
        deadline = f" (до {fmt_date(item['completion_time'])[:5]})" if item.get("completion_time") else ""
        return f"• <b>{clean(subject(item), 60)}</b> — {clean(item.get('theme'), 150)}{deadline}"

    if due:
        lines.append("\n⏰ <b>Сдать сегодня:</b>" if offset == 0 else "\n⏰ <b>Сдать к этому дню:</b>")
        lines += [hw_line(i) for i in due]
    if for_lessons:
        lines.append("\n📚 <b>Задания по урокам этого дня:</b>")
        lines += [hw_line(i) for i in for_lessons]
    if not due and not for_lessons:
        lines.append("\n✅ Срочных домашек нет")
    other = len(pending) - len(due) - len(for_lessons)
    if other > 0:
        lines.append(f"\nЕщё текущих заданий: {other} — /hw")
    if overdue:
        lines.append(f"⚠️ Просрочено: {overdue}")
    if problems:
        lines.append("")
        lines += problems
    text = "\n".join(lines)

    kb = InlineKeyboardBuilder()
    shown = (due + for_lessons)[:8]
    for item in shown:
        kb.button(
            text=f"📌 {subject(item)} — {item.get('theme') or ''}"[:60],
            callback_data=f"j:h:{item['id']}",
            style="danger" if item in due else "primary",
        )
    kb.button(text="📅 Расписание", callback_data=f"j:s:{offset}")
    kb.button(text="⬅️ Меню", callback_data=f"j:m:{HOMEWORK}")
    kb.adjust(*([1] * len(shown)), 2)
    return text, kb.as_markup(), bool(lessons or due or for_lessons)


@router.message(Command("tomorrow", "zavtra"))
async def tomorrow_cmd(message: Message, state: FSMContext, cfg: Config, hub: JournalHub) -> None:
    await state.clear()
    if client := await require_client(message, hub):
        text, kb, _ = await build_tomorrow(client, cfg, hub, message.from_user.id)
        await show(message, text, kb)


@router.callback_query(F.data == "j:tm")
async def tomorrow_button(callback: CallbackQuery, cfg: Config, hub: JournalHub) -> None:
    if client := await require_client(callback, hub):
        await callback.answer()
        text, kb, _ = await build_tomorrow(client, cfg, hub, callback.from_user.id)
        await show(callback, text, kb)


def visit_marks(visit: dict) -> list[tuple[str, str]]:
    return [(label, str(visit[field])) for field, label in MARK_FIELDS if visit.get(field) not in (None, "", 0)]


async def send_marks(target: Message | CallbackQuery, client: JournalClient) -> None:
    visits = await client.visits()
    visits.sort(key=lambda v: (str(v.get("date_visit") or ""), v.get("lesson_number") or 0), reverse=True)
    rows = []
    per_subject: dict[str, list[float]] = {}
    for visit in visits:
        marks = visit_marks(visit)
        for _, value in marks:
            try:
                per_subject.setdefault(visit.get("spec_name") or "—", []).append(float(value))
            except ValueError:
                pass
        if marks and len(rows) < 20:
            joined = ", ".join(f"{label} <b>{clean(value)}</b>" for label, value in marks)
            rows.append(f"{fmt_date(visit.get('date_visit'))[:5]} · {clean(visit.get('spec_name'), 60)}: {joined}")
    text = "⭐ <b>Последние оценки</b>\n\n" + ("\n".join(rows) if rows else "Оценок пока нет.")
    if per_subject:
        averages = sorted(per_subject.items(), key=lambda kv: kv[0])
        text += "\n\n📊 <b>Средний балл</b>\n" + "\n".join(
            f"{clean(name, 60)}: <b>{sum(v) / len(v):.2f}</b>" for name, v in averages
        )
    await show(target, text, back_to_menu())


@router.message(Command("marks"))
async def marks_cmd(message: Message, state: FSMContext, hub: JournalHub) -> None:
    await state.clear()
    if client := await require_client(message, hub):
        await send_marks(message, client)


@router.callback_query(F.data == "j:mk")
async def marks_button(callback: CallbackQuery, hub: JournalHub) -> None:
    if client := await require_client(callback, hub):
        await callback.answer()
        await send_marks(callback, client)


# --- Настройки уведомлений ---------------------------------------------------------------------


def settings_text(cfg: Config) -> str:
    return (
        "⚙️ <b>Уведомления</b>\n\n"
        f"Бот проверяет журнал раз в {cfg.journal_check_minutes} мин и пишет вам, когда что-то "
        "появилось. Нажмите на пункт, чтобы включить 🔔 или выключить 🔕 его."
    )


def user_settings_keyboard(store: Store, user_id: int) -> InlineKeyboardMarkup:
    return settings_keyboard(
        store.journal_settings(user_id, NOTIFY_DEFAULTS),
        {name: summary.hour(store, user_id) for name, summary in SUMMARIES.items()},
    )


@router.message(Command("settings"))
async def settings_cmd(message: Message, state: FSMContext, cfg: Config, store: Store, hub: JournalHub) -> None:
    await state.clear()
    if await require_client(message, hub):
        await show(message, settings_text(cfg), user_settings_keyboard(store, message.from_user.id))


@router.callback_query(F.data == "j:set")
async def settings_button(callback: CallbackQuery, cfg: Config, store: Store) -> None:
    await callback.answer()
    await show(callback, settings_text(cfg), user_settings_keyboard(store, callback.from_user.id))


@router.callback_query(F.data.startswith("j:dh:"))
async def summary_hour_button(callback: CallbackQuery, cfg: Config, store: Store) -> None:
    summary = SUMMARIES.get(callback.data.split(":")[2])
    if summary is None:
        await callback.answer()
        return
    user_id = callback.from_user.id
    current = summary.hour(store, user_id)
    hours = list(summary.hours)
    new = hours[(hours.index(current) + 1) % len(hours)] if current in hours else summary.default_hour
    store.set_journal_value(user_id, summary.hour_key, new)
    await callback.answer(f"Время {summary.label}: {new}:00")
    await show(callback, settings_text(cfg), user_settings_keyboard(store, user_id))


@router.callback_query(F.data.startswith("j:tg:"))
async def settings_toggle(callback: CallbackQuery, cfg: Config, store: Store) -> None:
    name = callback.data.split(":")[2]
    if name not in NOTIFY_OPTIONS:
        await callback.answer()
        return
    user_id = callback.from_user.id
    enabled = not store.journal_settings(user_id, NOTIFY_DEFAULTS)[name]
    store.set_journal_setting(user_id, name, enabled)
    if enabled:
        for kind in NOTIFY_KINDS[name]:
            store.clear_journal_seen(user_id, kind)
    await callback.answer(("🔔 Включено: " if enabled else "🔕 Выключено: ") + NOTIFY_OPTIONS[name])
    await show(callback, settings_text(cfg), user_settings_keyboard(store, user_id))


# --- Фоновые уведомления ----------------------------------------------------------------------


def _fresh(store: Store, user_id: int, kind: str, ids: list[int]) -> list[int]:
    """Возвращает id, которых пользователь ещё не видел, и запоминает их.

    При первой проверке всё текущее запоминается молча, чтобы не прислать сразу
    десятки уведомлений о старых заданиях.
    """
    seen = store.journal_seen(user_id, kind)
    if not seen:
        store.add_journal_seen(user_id, kind, ids + [0])
        return []
    fresh = [i for i in ids if i not in seen]
    store.add_journal_seen(user_id, kind, fresh)
    return fresh


def _open_button(hw_id: int) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="Открыть", callback_data=f"j:h:{hw_id}")
    return kb.as_markup()


async def _notify(bot: Bot, user_id: int, text: str, kb: InlineKeyboardMarkup | None = None) -> None:
    try:
        await bot.send_message(user_id, fit(text), reply_markup=kb, link_preview_options=NO_PREVIEW)
    except TelegramAPIError as e:
        log.warning("Не удалось отправить уведомление %s: %s", user_id, e)


async def check_user(bot: Bot, cfg: Config, store: Store, hub: JournalHub, user_id: int) -> None:
    client = hub.client(user_id)
    if client is None:
        return
    settings = store.journal_settings(user_id, NOTIFY_DEFAULTS)

    for type_, option in ((HOMEWORK, "homework"), (LAB, "labs")):
        if not settings[option]:
            continue
        page = await client.homework(CURRENT, type_)
        hub.remember(user_id, page.items, (type_, CURRENT, 1))
        by_id = {int(i["id"]): i for i in page.items}
        for hw_id in _fresh(store, user_id, f"new{type_}", list(by_id)):
            item = by_id[hw_id]
            head = "🆕 <b>Новое домашнее задание</b>" if type_ == HOMEWORK else "🧪 <b>Новая лабораторная</b>"
            deadline = f"\n🗓 Сдать до {fmt_date(item['completion_time'])}" if item.get("completion_time") else ""
            await _notify(
                bot,
                user_id,
                f"{head}\n<b>{clean(subject(item), 100)}</b>\n📌 {clean(item.get('theme'), 400)}{deadline}",
                _open_button(hw_id),
            )

    if settings["checked"]:
        for type_ in (HOMEWORK, LAB):
            page = await client.homework(CHECKED, type_)
            hub.remember(user_id, page.items, (type_, CHECKED, 1))
            by_id = {int(i["id"]): i for i in page.items}
            for hw_id in _fresh(store, user_id, f"checked{type_}", list(by_id)):
                item = by_id[hw_id]
                mark = stud(item).get("mark")
                comment = (item.get("homework_comment") or {}).get("text_comment")
                text = f"✅ <b>Работа проверена</b>\n<b>{clean(subject(item), 100)}</b>\n📌 {clean(item.get('theme'), 300)}"
                if mark is not None:
                    text += f"\n⭐ Оценка: <b>{clean(mark)}</b>"
                if comment:
                    text += f"\n🗨 {clean(comment, 800)}"
                await _notify(bot, user_id, text, _open_button(hw_id))

    if settings["marks"]:
        visits = await client.visits()
        found: dict[int, str] = {}
        for visit in visits:
            for label, value in visit_marks(visit):
                key = "|".join(
                    str(visit.get(k)) for k in ("date_visit", "lesson_number", "spec_id", "spec_name")
                ) + f"|{label}|{value}"
                found[zlib.crc32(key.encode())] = (
                    f"• {fmt_date(visit.get('date_visit'))[:5]} {clean(visit.get('spec_name'), 60)}: "
                    f"{label} <b>{clean(value)}</b>"
                )
        fresh = _fresh(store, user_id, "marks", list(found))
        if fresh:
            await _notify(bot, user_id, "⭐ <b>Новые оценки</b>\n" + "\n".join(found[k] for k in fresh[:30]))

    if settings["deadlines"]:
        tomorrow = datetime.now(ZoneInfo(cfg.timezone)).date() + timedelta(days=1)
        seen = store.journal_seen(user_id, "deadline")
        for type_ in (HOMEWORK, LAB):
            page = await client.homework(CURRENT, type_)
            for item in page.items:
                hw_id = int(item["id"])
                if parse_date(item.get("completion_time")) == tomorrow and hw_id not in seen:
                    store.add_journal_seen(user_id, "deadline", [hw_id])
                    hub.remember(user_id, [item], (type_, CURRENT, 1))
                    await _notify(
                        bot,
                        user_id,
                        f"⏰ <b>Завтра дедлайн</b>\n<b>{clean(subject(item), 100)}</b>\n"
                        f"📌 {clean(item.get('theme'), 300)}\nРабота ещё не сдана.",
                        _open_button(hw_id),
                    )


async def watcher(bot: Bot, cfg: Config, store: Store, hub: JournalHub) -> None:
    interval = max(cfg.journal_check_minutes, 5) * 60
    await asyncio.sleep(20)
    while True:
        for user_id in store.journal_user_ids():
            if not cfg.can_use_journal(user_id) or (store.is_blocked(user_id) and not cfg.is_admin(user_id)):
                continue
            try:
                await check_user(bot, cfg, store, hub, user_id)
            except AuthError:
                if user_id not in hub.auth_warned:
                    hub.auth_warned.add(user_id)
                    await _notify(
                        bot,
                        user_id,
                        "🔐 Не получается войти в журнал — возможно, сменился пароль. "
                        "Уведомления на паузе, войдите заново: /login",
                    )
            except Exception:
                log.exception("Не удалось проверить журнал пользователя %s", user_id)
            await asyncio.sleep(1)
        await asyncio.sleep(interval)


async def digest_loop(bot: Bot, cfg: Config, store: Store, hub: JournalHub) -> None:
    """Раз в минуту смотрит, кому пора прислать вечернюю сводку на завтра."""
    tz = ZoneInfo(cfg.timezone)
    while True:
        await asyncio.sleep(60)
        try:
            await send_digests(bot, cfg, store, hub, datetime.now(tz))
        except Exception:
            log.exception("Сбой утренней/вечерней сводки")


async def send_digests(bot: Bot, cfg: Config, store: Store, hub: JournalHub, now: datetime) -> None:
    """Утренняя (уроки на сегодня) и вечерняя (на завтра) сводки — в выбранный час, раз в день."""
    today = int(now.strftime("%Y%m%d"))
    for user_id in store.journal_user_ids():
        if not cfg.can_use_journal(user_id) or (store.is_blocked(user_id) and not cfg.is_admin(user_id)):
            continue
        settings = store.journal_settings(user_id, NOTIFY_DEFAULTS)
        if (settings["weekly"] and now.weekday() == 6 and now.hour >= 20
                and today not in store.journal_seen(user_id, "weekly")
                and store.journal_value(user_id, "weekly_retry", 0) <= int(now.timestamp())):
            store.set_journal_value(user_id, "weekly_retry", int(now.timestamp()) + 900)
            try:
                client = hub.client(user_id)
                if client:
                    text = grades.report(await grade_groups(client), now.date())
                    if client is not hub.client(user_id):
                        continue
                    if text:
                        await bot.send_message(user_id, fit(text))
                    store.add_journal_seen(user_id, "weekly", [today])
            except Exception:
                log.exception("Ошибка итогов недели для %s", user_id)
        for summary in SUMMARIES.values():
            if not settings[summary.name] or now.hour != summary.hour(store, user_id):
                continue
            if today in store.journal_seen(user_id, summary.name):
                continue
            # Отмечаем заранее: если журнал лежит, не будем долбить его каждую минуту.
            store.add_journal_seen(user_id, summary.name, [today])
            client = hub.client(user_id)
            if client is None:
                continue
            try:
                text, kb, worth = await build_tomorrow(
                    client, cfg, hub, user_id, offset=summary.offset, greeting=True
                )
            except Exception:
                log.exception("Не удалось собрать сводку для %s", user_id)
                continue
            # Нет ни уроков, ни срочных домашек (выходной) — не беспокоим.
            if worth:
                await _notify(bot, user_id, text, kb)


UPDATE_TEXT = (
    "🆕 <b>Что нового в Jornal</b>\n\n"
    "🧮 <b>Калькулятор оценок</b> — нажмите /calc, выберите предмет и напишите цель, например 4,6. "
    "Бот посчитает два варианта — сколько понадобится пятёрок или четвёрок.\n\n"
    "📊 <b>Итоги недели</b> — по воскресеньям в 20:00 показываем оценки за неделю "
    "и изменение среднего балла по предметам, где были оценки. Отключить можно в /settings.\n\n"
    "Для работы с оценками нужен вход в журнал через /login."
)


async def announce_update(bot: Bot, cfg: Config, store: Store, hub: JournalHub) -> None:
    """После обновления один раз присылаем каждому новую клавиатуру и что изменилось."""
    marker = zlib.crc32(UPDATE_TEXT.encode())
    await asyncio.sleep(5)
    linked = set(store.journal_user_ids())
    for user_id in sorted(linked | store.known_users()):
        if not cfg.can_use_journal(user_id) or store.is_blocked(user_id):
            continue
        if marker in store.journal_seen(user_id, "version"):
            continue
        try:
            await bot.send_message(user_id, UPDATE_TEXT, reply_markup=main_keyboard(cfg, user_id, user_id in linked))
            store.add_journal_seen(user_id, "version", [marker])
        except TelegramAPIError as e:
            log.info("Не удалось сообщить %s об обновлении: %s", user_id, e)
        await asyncio.sleep(0.1)


async def set_commands(bot: Bot, cfg: Config) -> None:
    from aiogram.types import BotCommand, BotCommandScopeChat, MenuButtonCommands

    commands = [
        BotCommand(command="journal", description="Электронный журнал"),
        BotCommand(command="hw", description="Текущие домашние задания"),
        BotCommand(command="tomorrow", description="Что на завтра: уроки и домашки"),
        BotCommand(command="schedule", description="Расписание (можно «/schedule завтра»)"),
        BotCommand(command="calc", description="Калькулятор оценок"),
        BotCommand(command="marks", description="Оценки"),
        BotCommand(command="settings", description="Настройки уведомлений"),
        BotCommand(command="submit", description="Сдать домашку"),
        BotCommand(command="check", description="Проверить связь с журналом"),
        BotCommand(command="login", description="Войти в журнал"),
        BotCommand(command="logout", description="Выйти из журнала"),
    ]
    if cfg.anthropic_api_key:
        commands.append(BotCommand(command="new", description="Черновик поста для канала"))
    commands.append(BotCommand(command="cancel", description="Отмена"))
    await bot.set_my_commands(commands)
    admin_commands = commands + [
        BotCommand(command="users", description="👑 Пользователи бота"),
        BotCommand(command="find", description="👑 Найти пользователя"),
    ]
    for admin_id in cfg.admin_ids:
        try:
            await bot.set_my_commands(admin_commands, scope=BotCommandScopeChat(chat_id=admin_id))
        except TelegramAPIError as e:
            # Админ ещё не писал боту — Telegram не знает этот чат.
            log.info("Не удалось задать команды админа %s: %s", admin_id, e)
    # Кнопка слева от поля ввода — обычное меню со списком команд.
    # Сайт журнала открывается кнопкой «🌐 Сайт журнала» на клавиатуре.
    await bot.set_chat_menu_button(menu_button=MenuButtonCommands())
