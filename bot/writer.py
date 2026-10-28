"""Claude ищет новости и пишет посты."""

import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import anthropic

from .db import Post

SYSTEM_PROMPT = """\
Ты — автор и редактор Telegram-канала. Описание канала, его темы и стиль — ниже, \
в разделе «Описание канала». Каждый пост перед публикацией читает живой редактор.

Правила:
- Пиши только о реальных событиях, которые нашёл через веб-поиск. Не выдумывай факты, \
цифры, цитаты и даты: если чего-то нет в источниках, не пиши этого.
- Выбирай свежие новости (за последние 1–3 дня). Опирайся на первоисточники и \
авторитетные издания, а не на перепечатки.
- Форматирование — только HTML-теги Telegram: <b>, <i>, <u>, <s>, <a href="...">, \
<code>, <blockquote>. Markdown не используй. Символы <, > и & в обычном тексте \
заменяй на &lt; &gt; &amp;.
- Длина поста — не больше 3500 символов.

Отвечай строго в таком формате, без текста вне тегов:
<post>текст поста</post>
<topic>о чём пост — одна короткая строка</topic>
<sources>
по одной ссылке на источник в строке
</sources>

Если подходящих новостей нет, ответь только <none>причина</none>.

# Описание канала

"""

MAX_CONTINUATIONS = 6


class WriterError(Exception):
    pass


@dataclass
class Draft:
    text: str
    topic: str
    sources: list[str]


def _tag(text: str, name: str) -> str | None:
    match = re.search(rf"<{name}>(.*?)</{name}>", text, re.DOTALL)
    return match.group(1).strip() if match else None


def _parse(text: str) -> Draft:
    if (reason := _tag(text, "none")) is not None:
        raise WriterError(f"Подходящих новостей не нашлось: {reason}")
    post = _tag(text, "post")
    if not post:
        raise WriterError("Модель ответила не в том формате:\n" + text[:1000])
    sources = re.findall(r"https?://\S+", _tag(text, "sources") or "")
    return Draft(text=post, topic=_tag(text, "topic") or "", sources=sources)


class Writer:
    def __init__(self, api_key: str, model: str, effort: str, style_path: Path):
        self.client = anthropic.AsyncAnthropic(api_key=api_key)
        self.model = model
        self.effort = effort
        self.style_path = style_path

    async def _run(self, prompt: str, search_uses: int) -> Draft:
        # Описание канала читаем на каждый запрос — его можно править без перезапуска бота.
        system = SYSTEM_PROMPT + self.style_path.read_text(encoding="utf-8")
        tools = [{"type": "web_search_20260209", "name": "web_search", "max_uses": search_uses}]
        messages = [{"role": "user", "content": prompt}]

        for _ in range(MAX_CONTINUATIONS):
            response = await self.client.beta.messages.create(
                model=self.model,
                max_tokens=16000,
                system=system,
                messages=messages,
                tools=tools,
                output_config={"effort": self.effort},
                # Если основная модель откажется отвечать, запрос автоматически
                # повторит рекомендованная Anthropic запасная модель.
                betas=["server-side-fallback-2026-07-01"],
                extra_body={"fallbacks": "default"},
            )
            if response.stop_reason == "pause_turn":
                # Долгий поиск: сервер просит продолжить тот же ход.
                messages.append({"role": "assistant", "content": response.content})
                continue
            if response.stop_reason == "refusal":
                raise WriterError("Модель отказалась писать этот пост.")
            text = "".join(b.text for b in response.content if b.type == "text")
            return _parse(text)

        raise WriterError("Поиск занял слишком много шагов, попробуйте ещё раз.")

    async def write_news_post(self, recent: list[Post], topic_hint: str | None = None) -> Draft:
        lines = [f"Сегодня {datetime.now():%d.%m.%Y}."]
        if topic_hint:
            lines.append(f"Редактор просит пост на тему: {topic_hint}. Найди свежие новости по ней.")
        else:
            lines.append(
                "Найди самую интересную свежую новость по темам канала и напиши о ней пост."
            )
        if recent:
            lines.append("\nОб этом уже писали или редактор отклонил — не повторяйся:")
            for p in recent:
                src = f" ({p.sources[0]})" if p.sources else ""
                lines.append(f"- {p.topic}{src}")
        return await self._run("\n".join(lines), search_uses=8)

    async def rewrite(self, post: Post, feedback: str) -> Draft:
        prompt = (
            f"Черновик поста:\n<post>{post.text}</post>\n\n"
            f"Источники: {' '.join(post.sources) or 'нет'}\n\n"
            f"Комментарий редактора: {feedback}\n\n"
            "Перепиши пост с учётом комментария. Если нужны новые факты — найди их поиском. "
            "Ответь в том же формате."
        )
        draft = await self._run(prompt, search_uses=3)
        if not draft.sources:
            draft.sources = post.sources
        if not draft.topic:
            draft.topic = post.topic
        return draft
