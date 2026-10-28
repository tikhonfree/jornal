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
from aiogram.types import CallbackQuery, LinkPreviewOptions, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from .config import Config
from .db import Post, Store
from .writer import Draft, Writer, WriterError

log = logging.getLogger(__name__)

HELP = (
    "Я пишу посты для канала и присылаю их вам на модерацию.\n\n"
    "/new — найти новость и написать пост прямо сейчас\n"
    "/new <тема> — пост на заданную тему\n"
    "/cancel — отменить ввод правок\n\n"
    "Посты по расписанию приходят в: {times} ({tz})."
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


async def generate(bot: Bot, cfg: Config, store: Store, writer: Writer, topic: str | None = None) -> None:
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


router = Router()


@router.message(CommandStart())
async def start(message: Message, cfg: Config) -> None:
    await message.answer(
        HELP.format(times=", ".join(cfg.post_times), tz=cfg.timezone), parse_mode=None
    )


@router.message(Command("new"))
async def new_post(
    message: Message, command: CommandObject, bot: Bot, cfg: Config, store: Store, writer: Writer
) -> None:
    if generation_lock.locked():
        await message.answer("⏳ Уже пишу пост, подождите немного.")
        return
    await message.answer("🔎 Ищу новости и пишу пост, это займёт 1–3 минуты…")
    await generate(bot, cfg, store, writer, command.args)


@router.message(Command("cancel"))
async def cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Отменено.")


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
async def another(callback: CallbackQuery, bot: Bot, cfg: Config, store: Store, writer: Writer) -> None:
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
    message: Message, state: FSMContext, bot: Bot, cfg: Config, store: Store, writer: Writer
) -> None:
    post = store.get((await state.get_data())["post_id"])
    await state.clear()
    if post is None or post.status != "draft":
        await message.answer("Этот черновик уже обработан.")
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


@router.message()
async def fallback(message: Message) -> None:
    await message.answer("Используйте /new или /new <тема>. Справка — /start.")


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = Config.from_env()
    store = Store(cfg.db_path)
    writer = Writer(cfg.anthropic_api_key, cfg.model, cfg.effort, cfg.style_path)
    bot = Bot(cfg.telegram_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))

    # Бот слушается только администраторов, остальных молча игнорирует.
    router.message.filter(F.from_user.id.in_(cfg.admin_ids))
    router.callback_query.filter(F.from_user.id.in_(cfg.admin_ids))

    dp = Dispatcher(cfg=cfg, store=store, writer=writer)
    dp.include_router(router)

    scheduler_task = asyncio.create_task(scheduler(bot, cfg, store, writer))
    try:
        await dp.start_polling(bot)
    finally:
        scheduler_task.cancel()
