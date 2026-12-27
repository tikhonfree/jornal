import asyncio
import html
import logging
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import anthropic
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.exceptions import TelegramAPIError
from aiogram.types import CallbackQuery, ErrorEvent, LinkPreviewOptions, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from . import admin as admin_panel, journal_bot
from .config import Config
from .db import Post, Store
from .journal_bot import JournalHub
from .writer import Draft, Writer, WriterError

log = logging.getLogger(__name__)

JOURNAL_HELP = (
    "📚 <b>Электронный журнал Top Academy</b>\n"
    "/login — войти (логин и пароль от journal.top-academy.ru)\n"
    "/journal — меню: домашки, лабораторные, расписание, оценки\n"
    "/hw — текущие домашние задания\n"
    "/submit — сдать домашку (или просто пришлите файл в чат)\n"
    "/tomorrow — что на завтра: уроки и какие домашки сделать\n"
    "/schedule — расписание на сегодня, /schedule завтра — на завтра\n"
    "/marks — последние оценки и средний балл\n"
    "/calc — калькулятор оценок\n"
    "/settings — какие уведомления присылать\n"
    "/check — проверить связь с журналом (если что-то не работает)\n"
    "/logout — выйти и удалить пароль из бота\n\n"
    "В карточке задания можно скачать файл, сдать работу (файл, фото или текст) "
    "и удалить ответ, пока его не проверили."
)

ADMIN_HELP = (
    "👑 <b>Администратор</b>\n"
    "/users — все пользователи бота: карточка, блокировка, отвязка журнала\n"
    "/find &lt;имя, @username, ID, группа&gt; — найти пользователя\n"
    "/id — ваш Telegram ID и права"
)

NEWS_HELP = (
    "📰 <b>Посты для канала</b>\n"
    "/new — найти новость и написать пост прямо сейчас\n"
    "/new &lt;тема&gt; — пост на заданную тему\n"
    "Черновики по расписанию приходят в: {times} ({tz})."
)

# Одна генерация за раз, чтобы расписание и /new не тратили токены параллельно.
generation_lock = asyncio.Lock()


class Editing(StatesGroup):
    feedback = State()
    own_text = State()


def draft_keyboard(post_id: int):
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Опубликовать", callback_data=f"pub:{post_id}")
    kb.button(text="✏️ Доработать", callback_data=f"edit:{post_id}")
    kb.button(text="📝 Свой текст", callback_data=f"own:{post_id}")
    kb.button(text="🔁 Другая новость", callback_data=f"next:{post_id}")
    kb.button(text="❌ Отклонить", callback_data=f"rej:{post_id}")
    kb.adjust(1, 2, 2)
    return kb.as_markup()


def strip_html(text: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", text))


async def send_post(bot: Bot, chat_id: int | str, text: str, **kwargs) -> Message:
    """Отправляет пост в HTML; если модель ошиблась в разметке — отправляет без неё."""
    try:
        return await bot.send_message(chat_id, text, parse_mode=ParseMode.HTML, **kwargs)
    except TelegramBadRequest as e:
        if "parse" not in str(e).lower():
            raise
        log.warning("Битая HTML-разметка, отправляю без форматирования: %s", e)
        return await bot.send_message(chat_id, strip_html(text), parse_mode=None, **kwargs)


async def send_draft(bot: Bot, cfg: Config, post: Post) -> None:
    sources = "\n".join(html.escape(s) for s in post.sources) or "—"
    for admin in cfg.admin_ids:
        await bot.send_message(
            admin,
            f"📝 <b>Черновик #{post.id}</b>: {html.escape(post.topic)}\n"
            f"Источники:\n{sources}",
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
        await send_post(bot, admin, post.text, reply_markup=draft_keyboard(post.id))


async def notify_admins(bot: Bot, cfg: Config, text: str) -> None:
    for admin in cfg.admin_ids:
        await bot.send_message(admin, text, parse_mode=None)


async def generate(bot: Bot, cfg: Config, store: Store, writer: Writer | None, topic: str | None = None) -> None:
    if writer is None:
        await notify_admins(bot, cfg, "⚠️ Не задан ANTHROPIC_API_KEY — писать посты нечем.")
        return
    async with generation_lock:
        try:
            draft: Draft = await writer.write_news_post(store.recent(), topic)
        except WriterError as e:
            await notify_admins(bot, cfg, f"⚠️ {e}")
            return
        except anthropic.APIError as e:
            log.exception("Ошибка Claude API")
            await notify_admins(bot, cfg, f"⚠️ Ошибка Claude API: {e}")
            return
        post_id = store.add(draft.text, draft.topic, draft.sources)
        await send_draft(bot, cfg, store.get(post_id))


def next_run(now: datetime, times: tuple[str, ...]) -> datetime:
    candidates = []
    for t in times:
        hour, minute = map(int, t.split(":"))
        run = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if run <= now:
            run += timedelta(days=1)
        candidates.append(run)
    return min(candidates)


async def scheduler(bot: Bot, cfg: Config, store: Store, writer: Writer) -> None:
    tz = ZoneInfo(cfg.timezone)
    while True:
        now = datetime.now(tz)
        run_at = next_run(now, cfg.post_times)
        log.info("Следующий черновик по расписанию: %s", run_at)
        await asyncio.sleep((run_at - now).total_seconds())
        try:
            await generate(bot, cfg, store, writer)
        except Exception:
            log.exception("Не удалось подготовить пост по расписанию")


# base — команды для всех, кому открыт бот; router — посты для канала (только админы);
# journal_bot.router — электронный журнал; fallback — всё, что не подошло.
base = Router(name="base")
router = Router(name="news")
fallback_router = Router(name="fallback")


def help_text(cfg: Config, user_id: int) -> str:
    parts = []
    if cfg.can_use_journal(user_id):
        parts.append(JOURNAL_HELP)
    if cfg.is_admin(user_id):
        parts.append(ADMIN_HELP)
    if cfg.is_admin(user_id) and cfg.anthropic_api_key:
        parts.append(NEWS_HELP.format(times=", ".join(cfg.post_times), tz=cfg.timezone))
    parts.append(f"/cancel — отменить текущее действие\n\nВерсия бота: {journal_bot.BOT_VERSION}")
    return "\n\n".join(parts)


@base.message(CommandStart())
@base.message(Command("help"))
@base.message(F.text == journal_bot.BTN_HELP)
async def start(message: Message, cfg: Config, hub: JournalHub) -> None:
    await message.answer(
        help_text(cfg, message.from_user.id),
        reply_markup=journal_bot.keyboard_for(message, cfg, hub),
    )


@base.message(Command("id"))
async def my_id(message: Message, cfg: Config) -> None:
    """Подсказка, если не видно админ-панели: совпадает ли ID с ADMIN_IDS в .env."""
    user_id = message.from_user.id
    if cfg.is_admin(user_id):
        status = "👑 Вы администратор: вам доступны /users и кнопка «👥 Пользователи»."
    else:
        status = (
            "Вы не администратор. Чтобы стать им, впишите этот ID в ADMIN_IDS в файле .env "
            "на сервере и перезапустите бота: cd ~/jornal && sudo docker compose up -d"
        )
    await message.answer(f"Ваш Telegram ID: <code>{user_id}</code>\n{status}")


@base.message(Command("cancel"))
async def cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Отменено.")


@router.message(Command("new"))
async def new_post(
    message: Message, command: CommandObject, bot: Bot, cfg: Config, store: Store, writer: Writer | None
) -> None:
    if writer is None:
        await message.answer("Посты для канала выключены: не задан ANTHROPIC_API_KEY в .env.")
        return
    if generation_lock.locked():
        await message.answer("⏳ Уже пишу пост, подождите немного.")
        return
    await message.answer("🔎 Ищу новости и пишу пост, это займёт 1–3 минуты…")
    await generate(bot, cfg, store, writer, command.args)


async def _draft_from_callback(callback: CallbackQuery, store: Store) -> Post | None:
    post = store.get(int(callback.data.split(":", 1)[1]))
    if post is None or post.status != "draft":
        await callback.answer("Этот черновик уже обработан.", show_alert=True)
        return None
    return post


@router.callback_query(F.data.startswith("pub:"))
async def publish(callback: CallbackQuery, bot: Bot, cfg: Config, store: Store) -> None:
    post = await _draft_from_callback(callback, store)
    if post is None:
        return
    if not cfg.channel_id:
        await callback.answer("Не задан CHANNEL_ID в .env — публиковать некуда.", show_alert=True)
        return
    try:
        sent = await send_post(bot, cfg.channel_id, post.text)
    except TelegramBadRequest as e:
        await callback.answer(f"Не удалось опубликовать: {e.message}", show_alert=True)
        return
    store.set_status(post.id, "published", sent.message_id)
    await callback.message.edit_reply_markup(reply_markup=None)
    link = ""
    if cfg.channel_id.startswith("@"):
        link = f"\nhttps://t.me/{cfg.channel_id[1:]}/{sent.message_id}"
    await callback.message.reply(f"✅ Опубликовано{link}", parse_mode=None)
    await callback.answer()


@router.callback_query(F.data.startswith("rej:"))
async def reject(callback: CallbackQuery, store: Store) -> None:
    post = await _draft_from_callback(callback, store)
    if post is None:
        return
    store.set_status(post.id, "rejected")
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.message.reply("❌ Отклонено. Эту тему больше предлагать не буду.")
    await callback.answer()


@router.callback_query(F.data.startswith("next:"))
async def another(callback: CallbackQuery, bot: Bot, cfg: Config, store: Store, writer: Writer | None) -> None:
    post = await _draft_from_callback(callback, store)
    if post is None:
        return
    if generation_lock.locked():
        await callback.answer("Уже пишу пост, подождите немного.", show_alert=True)
        return
    store.set_status(post.id, "rejected")
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.answer("Ищу другую новость…")
    await generate(bot, cfg, store, writer)


@router.callback_query(F.data.startswith("edit:"))
async def ask_feedback(callback: CallbackQuery, state: FSMContext, store: Store) -> None:
    post = await _draft_from_callback(callback, store)
    if post is None:
        return
    await state.set_state(Editing.feedback)
    await state.update_data(post_id=post.id)
    await callback.message.reply(
        "Напишите, что исправить (например: «короче», «добавь цифры», «другой заголовок»). "
        "/cancel — отмена."
    )
    await callback.answer()


@router.callback_query(F.data.startswith("own:"))
async def ask_own_text(callback: CallbackQuery, state: FSMContext, store: Store) -> None:
    post = await _draft_from_callback(callback, store)
    if post is None:
        return
    await state.set_state(Editing.own_text)
    await state.update_data(post_id=post.id)
    await callback.message.reply(
        "Пришлите готовый текст поста — форматирование (жирный, ссылки) сохранится. "
        "/cancel — отмена."
    )
    await callback.answer()


@router.message(StateFilter(Editing.feedback), F.text)
async def apply_feedback(
    message: Message, state: FSMContext, bot: Bot, cfg: Config, store: Store, writer: Writer | None
) -> None:
    post = store.get((await state.get_data())["post_id"])
    await state.clear()
    if post is None or post.status != "draft":
        await message.answer("Этот черновик уже обработан.")
        return
    if writer is None:
        await message.answer("Не задан ANTHROPIC_API_KEY — переписать пост нечем.")
        return
    await message.answer("✏️ Переписываю…")
    async with generation_lock:
        try:
            draft = await writer.rewrite(post, message.text)
        except (WriterError, anthropic.APIError) as e:
            await message.answer(f"⚠️ {e}", parse_mode=None)
            return
    store.set_text(post.id, draft.text)
    await send_draft(bot, cfg, store.get(post.id))


@router.message(StateFilter(Editing.own_text), F.text)
async def apply_own_text(message: Message, state: FSMContext, bot: Bot, cfg: Config, store: Store) -> None:
    post = store.get((await state.get_data())["post_id"])
    await state.clear()
    if post is None or post.status != "draft":
        await message.answer("Этот черновик уже обработан.")
        return
    store.set_text(post.id, message.html_text)
    await send_draft(bot, cfg, store.get(post.id))


@fallback_router.message()
async def fallback(message: Message, cfg: Config, hub: JournalHub) -> None:
    await message.answer(
        "Не понял. Нажмите кнопку внизу 👇 или /help.",
        reply_markup=journal_bot.keyboard_for(message, cfg, hub),
    )


@fallback_router.errors()
async def unexpected_error(event: ErrorEvent) -> None:
    """Любая неожиданная ошибка: пишем в лог и честно говорим пользователю, а не молчим."""
    exc = event.exception
    log.error("Ошибка при обработке update %s", event.update.update_id, exc_info=exc)
    text = (
        "⚠️ Что-то пошло не так, это ошибка бота.\n"
        f"{type(exc).__name__}: {str(exc)[:300]}\n\n"
        "Если повторяется — перешлите это сообщение разработчику."
    )
    update = event.update
    if update.callback_query:
        try:
            await update.callback_query.answer("⚠️ Ошибка, подробности в чате")
        except TelegramAPIError:
            pass
    message = update.message or (update.callback_query and update.callback_query.message)
    if message:
        try:
            await message.answer(text, parse_mode=None)
        except TelegramAPIError:
            pass


def build_dispatcher(cfg: Config, store: Store, writer: Writer | None, hub: JournalHub) -> Dispatcher:
    def allowed(event) -> bool:
        user = event.from_user
        return user is not None and (cfg.is_admin(user.id) or cfg.can_use_journal(user.id))

    def is_admin(event) -> bool:
        return event.from_user is not None and cfg.is_admin(event.from_user.id)

    def journal_user(event) -> bool:
        return event.from_user is not None and cfg.can_use_journal(event.from_user.id)

    # Чужих пользователей бот молча игнорирует.
    for r, check in (
        (base, allowed),
        (admin_panel.router, is_admin),
        (router, is_admin),
        (journal_bot.router, journal_user),
        (fallback_router, allowed),
    ):
        r.message.filter(check)
        r.callback_query.filter(check)

    dp = Dispatcher(cfg=cfg, store=store, writer=writer, hub=hub)
    users = admin_panel.UsersMiddleware(cfg, store)
    dp.message.outer_middleware(users)
    dp.callback_query.outer_middleware(users)
    dp.include_router(base)
    dp.include_router(admin_panel.router)
    if cfg.journal_enabled:
        dp.include_router(journal_bot.router)
    dp.include_router(router)
    dp.include_router(fallback_router)
    return dp


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = Config.from_env()
    store = Store(cfg.db_path)
    writer = (
        Writer(cfg.anthropic_api_key, cfg.model, cfg.effort, cfg.style_path)
        if cfg.anthropic_api_key
        else None
    )
    hub = JournalHub(cfg, store)
    bot = Bot(cfg.telegram_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = build_dispatcher(cfg, store, writer, hub)

    from . import widget
    await hub.start()
    server = await widget.start(hub, cfg) if cfg.journal_enabled and widget.URL else None
    tasks = []
    if writer is not None:
        tasks.append(asyncio.create_task(scheduler(bot, cfg, store, writer)))
    else:
        log.info("ANTHROPIC_API_KEY не задан — посты для канала выключены")
    if cfg.journal_enabled:
        tasks.append(asyncio.create_task(journal_bot.watcher(bot, cfg, store, hub)))
        tasks.append(asyncio.create_task(journal_bot.digest_loop(bot, cfg, store, hub)))
        tasks.append(asyncio.create_task(journal_bot.announce_update(bot, cfg, store, hub)))
        await journal_bot.set_commands(bot, cfg)
    try:
        await dp.start_polling(bot)
    finally:
        for task in tasks:
            task.cancel()
        if server:
            await server.cleanup()
        await hub.close()
