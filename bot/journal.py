"""Клиент электронного журнала Top Academy (journal.top-academy.ru).

Официального API у журнала нет: сайт ходит в msapi.top-academy.ru/api/v2, и этот
модуль повторяет его запросы. Если академия что-то поменяет на своей стороне,
править нужно здесь.
"""

import asyncio
import logging
import mimetypes
import os
from dataclasses import dataclass
from datetime import date
from typing import Any, Callable
from urllib.parse import unquote, urlsplit

import aiohttp

log = logging.getLogger(__name__)

API_URL = "https://msapi.top-academy.ru/api/v2"
JOURNAL_URL = "https://journal.top-academy.ru"
# Публичный ключ веб-приложения журнала, он одинаковый у всех студентов.
DEFAULT_APP_KEY = "6a56a5df2667e65aab73ce76d1dd737f7d1faef9c52e8b8c55ac75f565d8e8a6"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)
# Больше бот всё равно не сможет отправить в Telegram.
MAX_DOWNLOAD = 50 * 1024 * 1024

# Параметр status в списке ДЗ
OVERDUE, CHECKED, ON_REVIEW, CURRENT, DELETED = 0, 1, 2, 3, 5
# Параметр type: домашние задания или лабораторные
HOMEWORK, LAB = 0, 1


# Паузы перед повторами, если сервер журнала ответил 5xx.
SERVER_RETRY_DELAYS = (1.5, 4.0)


class JournalError(Exception):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class AuthError(JournalError):
    pass


@dataclass
class HomeworkPage:
    items: list[dict]
    page: int
    total_pages: int | None

    @property
    def has_next(self) -> bool:
        if self.total_pages is not None:
            return self.page < self.total_pages
        # Без метаданных журнал отдаёт по 6 заданий; полная страница — возможно, есть ещё.
        return len(self.items) >= 6


@dataclass
class DownloadedFile:
    name: str
    data: bytes


def _error_message(status: int, body: Any) -> str:
    """Достаёт текст ошибки из ответа журнала (Yii отдаёт [{field, message}] или {message})."""
    messages: list[str] = []
    if isinstance(body, dict) and body.get("message"):
        messages.append(str(body["message"]))
    elif isinstance(body, list):
        messages += [str(e["message"]) for e in body if isinstance(e, dict) and e.get("message")]
    text = "; ".join(messages)
    return f"Журнал ответил ошибкой {status}" + (f": {text}" if text else "")


def _as_list(body: Any) -> list:
    """Журнал отдаёт списки по-разному: [..], {"data": [..]} или {"0": {..}, "1": {..}}."""
    if isinstance(body, list):
        return body
    if isinstance(body, dict):
        if isinstance(body.get("data"), list):
            return body["data"]
        items: list = []
        for value in body.values():
            if isinstance(value, dict):
                items.append(value)
            elif isinstance(value, list):
                items += value
        return items
    return []


async def _read_json(resp: aiohttp.ClientResponse) -> Any:
    try:
        return await resp.json(content_type=None)
    except ValueError:
        return None


class JournalClient:
    """Сессия одного студента. Токен живёт недолго, поэтому при 401 клиент сам входит заново."""

    def __init__(
        self,
        http: aiohttp.ClientSession,
        username: str,
        password: str,
        *,
        api_url: str = API_URL,
        app_key: str = DEFAULT_APP_KEY,
    ):
        self.http = http
        self.username = username.strip()
        self.password = password
        self.api_url = api_url.rstrip("/")
        self.app_key = app_key
        self._token: str | None = None
        self._login_lock = asyncio.Lock()
        self._user_info: dict | None = None
        # Принимает ли журнал group_id в списках ДЗ (выясняется на первом запросе).
        self._use_group = True
        # Какие поля журнал отдаёт в задании — для /check и логов.
        self.debug_fields: list[str] | None = None

    def _headers(self, auth: bool = True) -> dict[str, str]:
        headers = {
            "Accept": "application/json, text/plain, */*",
            "Origin": JOURNAL_URL,
            "Referer": JOURNAL_URL + "/",
            "User-Agent": USER_AGENT,
        }
        if auth and self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    async def login(self) -> None:
        payload = {
            "application_key": self.app_key,
            "id_city": None,
            "username": self.username,
            "password": self.password,
        }
        async with self.http.post(
            f"{self.api_url}/auth/login", json=payload, headers=self._headers(auth=False)
        ) as resp:
            body = await _read_json(resp)
            if resp.status in (400, 401, 403, 422):
                raise AuthError("Неверный логин или пароль от журнала.")
            if resp.status >= 400:
                raise JournalError(_error_message(resp.status, body))
        token = body.get("access_token") if isinstance(body, dict) else None
        if not token:
            raise AuthError("Журнал не выдал токен — проверьте логин и пароль.")
        self._token = token

    async def _relogin(self, stale_token: str | None) -> None:
        async with self._login_lock:
            # Пока ждали замок, токен мог обновить параллельный запрос.
            if self._token is None or self._token == stale_token:
                await self.login()

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        json: Any = None,
        form: Callable[[], aiohttp.FormData] | None = None,
    ) -> Any:
        if self._token is None:
            await self._relogin(None)
        if params:
            params = {k: v for k, v in params.items() if v is not None}
        relogged = False
        # Сбои сервера журнала (5xx) обычно разовые — чтение повторяем с паузой.
        # Отправку (POST) не повторяем: работа могла уже сохраниться.
        retry_delays = list(SERVER_RETRY_DELAYS) if method == "GET" else []
        while True:
            token = self._token
            async with self.http.request(
                method,
                f"{self.api_url}/{path}",
                params=params,
                json=json,
                # FormData нельзя отправить дважды, поэтому на повтор собираем заново.
                data=form() if form else None,
                headers=self._headers(),
            ) as resp:
                if resp.status in (401, 403):
                    if relogged:
                        raise AuthError("Журнал не принимает вход — попробуйте /login заново.")
                    relogged = True
                    await self._relogin(token)
                    continue
                body = await _read_json(resp)
                if resp.status >= 500 and retry_delays:
                    log.warning("%s %s: журнал ответил %s, повторяю", method, path, resp.status)
                    await asyncio.sleep(retry_delays.pop(0))
                    continue
                if resp.status >= 400:
                    log.warning("%s %s: журнал ответил %s: %s", method, path, resp.status, body)
                    raise JournalError(_error_message(resp.status, body), resp.status)
                return body

    # --- Профиль ---------------------------------------------------------------

    async def user_info(self, refresh: bool = False) -> dict:
        if self._user_info is None or refresh:
            body = await self._request("GET", "settings/user-info")
            self._user_info = body if isinstance(body, dict) else {}
        return self._user_info

    async def group_id(self) -> int | None:
        try:
            return (await self.user_info()).get("current_group_id")
        except JournalError:
            return None

    # --- Домашние задания --------------------------------------------------------

    async def _with_group(self, path: str, params: dict) -> Any:
        """Запрос со списком группы; если журнал его не принимает — повтор без group_id."""
        group = await self.group_id() if self._use_group else None
        if group is None:
            return await self._request("GET", path, params=params)
        try:
            return await self._request("GET", path, params={**params, "group_id": group})
        except AuthError:
            raise
        except JournalError as e:
            log.warning("%s с group_id не сработал (%s), пробую без него", path, e)
            body = await self._request("GET", path, params=params)
            self._use_group = False
            return body

    async def homework_counts(self, type_: int = HOMEWORK) -> dict[int, int]:
        """Счётчики по статусам: {CURRENT: 3, OVERDUE: 1, ...}."""
        body = await self._with_group("count/homework", {"type": type_})
        counts: dict[int, int] = {}
        for row in _as_list(body):
            if isinstance(row, dict) and row.get("counter_type") is not None:
                try:
                    counts[int(row["counter_type"])] = int(row.get("counter") or 0)
                except (TypeError, ValueError):
                    pass
        return counts

    async def homework(self, status: int, type_: int = HOMEWORK, page: int = 1) -> HomeworkPage:
        body = await self._with_group(
            "homework/operations/list", {"page": page, "status": status, "type": type_}
        )
        total = None
        if isinstance(body, dict):
            meta = body.get("_meta") or {}
            total = meta.get("totalPages") or meta.get("pageCount")
        items = [i for i in _as_list(body) if isinstance(i, dict) and i.get("id") is not None]
        if self.debug_fields is None and items:
            self.debug_fields = sorted(items[0])
            log.info("Домашка: поля задания: %s", self.debug_fields)
        return HomeworkPage(items, page, int(total) if str(total or "").isdigit() else None)

    async def submit(
        self,
        homework_id: int,
        answer_text: str | None,
        file: DownloadedFile | None,
        spent_minutes: int,
    ) -> Any:
        """Сдаёт ДЗ: текст ответа и/или один файл, как кнопка «Загрузить» на сайте."""
        hours, minutes = divmod(max(spent_minutes, 0), 60)

        def form() -> aiohttp.FormData:
            data = aiohttp.FormData()
            data.add_field("id", str(homework_id))
            data.add_field("spentTimeHour", f"{min(hours, 99):02d}")
            data.add_field("spentTimeMin", f"{minutes:02d}")
            if answer_text:
                data.add_field("answerText", answer_text)
            if file:
                data.add_field(
                    "file",
                    file.data,
                    filename=file.name,
                    content_type=mimetypes.guess_type(file.name)[0] or "application/octet-stream",
                )
            return data

        return await self._request("POST", "homework/operations/create", form=form)

    async def delete_answer(self, answer_id: int) -> Any:
        """Удаляет свою сданную работу (id из homework_stud), пока её не проверили."""
        return await self._request("POST", "homework/operations/delete", json={"id": answer_id})

    # --- Расписание и оценки -------------------------------------------------------

    async def schedule(self, day: date) -> list[dict]:
        iso = day.isoformat()
        try:
            body = await self._request(
                "GET", "schedule/operations/get-by-date", params={"date_filter": iso}
            )
        except AuthError:
            raise
        except JournalError as e:
            # Запасной адрес: тот же журнал отдаёт расписание и за диапазон дат.
            log.warning("schedule/get-by-date не сработал (%s), пробую get-by-date-range", e)
            body = await self._request(
                "GET",
                "schedule/operations/get-by-date-range",
                params={"date_start": iso, "date_end": iso},
            )
        lessons = [
            x
            for x in _as_list(body)
            if isinstance(x, dict) and (not x.get("date") or str(x["date"])[:10] == iso)
        ]
        log.info(
            "Расписание на %s: %d уроков, поля: %s",
            iso,
            len(lessons),
            sorted(lessons[0]) if lessons else type(body).__name__,
        )
        return sorted(
            lessons,
            # Номер урока бывает и числом, и строкой — сортируем как текст с ведущими нулями.
            key=lambda x: (str(x.get("lesson") or "").zfill(3), str(x.get("started_at") or "")),
        )

    async def visits(self) -> list[dict]:
        """Посещения и оценки по урокам."""
        body = await self._request("GET", "progress/operations/student-visits")
        if isinstance(body, dict):
            body = list(body.values())
        return [x for x in body or [] if isinstance(x, dict)]

    # --- Файлы ------------------------------------------------------------------------

    def _file_urls(self, path: str) -> list[str]:
        if path.startswith(("http://", "https://")):
            return [path]
        api = urlsplit(self.api_url)
        rel = path.lstrip("/")
        return [f"{api.scheme}://{api.netloc}/{rel}", f"{JOURNAL_URL}/{rel}"]

    async def download(self, path: str, name: str | None = None) -> DownloadedFile:
        last_error = "файл не найден"
        for url in self._file_urls(path):
            # Файлы обычно лежат на fs.top-academy.ru и открываются без токена,
            # но на всякий случай сначала пробуем с ним.
            for auth in (True, False):
                try:
                    async with self.http.get(url, headers=self._headers(auth=auth)) as resp:
                        ctype = resp.headers.get("Content-Type", "")
                        if resp.status != 200 or ctype.startswith("text/html"):
                            last_error = f"ответ {resp.status}"
                            continue
                        if (resp.content_length or 0) > MAX_DOWNLOAD:
                            raise JournalError("Файл больше 50 МБ — Telegram не даст его отправить.")
                        data = bytearray()
                        async for chunk in resp.content.iter_chunked(64 * 1024):
                            data += chunk
                            if len(data) > MAX_DOWNLOAD:
                                raise JournalError("Файл больше 50 МБ — Telegram не даст его отправить.")
                        filename = (
                            name
                            or (resp.content_disposition and resp.content_disposition.filename)
                            or unquote(os.path.basename(urlsplit(url).path))
                            or "file"
                        )
                        if not os.path.splitext(filename)[1]:
                            ext = mimetypes.guess_extension(ctype.split(";")[0].strip())
                            filename += ext or ""
                        return DownloadedFile(filename, bytes(data))
                except aiohttp.ClientError as e:
                    last_error = str(e)
        raise JournalError(f"Не удалось скачать файл ({last_error}).")

    def file_url(self, path: str) -> str:
        return self._file_urls(path)[0]
