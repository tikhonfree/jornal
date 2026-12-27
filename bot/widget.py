import os
import secrets
import hashlib
import time
import re
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
from aiohttp import web

URL = os.getenv("WIDGET_URL", "").rstrip("/")
if URL and not re.fullmatch(r"https://[a-zA-Z0-9.-]+", URL):
    raise ValueError("WIDGET_URL должен иметь вид https://widget.example.org")


port = int(os.getenv("WIDGET_HTTPS_PORT", "443"))
if not 1 <= port <= 65535:
    raise ValueError("Invalid WIDGET_HTTPS_PORT")
if URL and port != 443:
    URL += f":{port}"

def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def issue(store, uid, kind):
    token = secrets.token_urlsafe(32)
    lifetime = 900 if kind == "link" else 365 * 86400
    with store.conn as db:
        db.execute("INSERT OR REPLACE INTO widgets VALUES (?,?,?,?)",
                   (uid, kind, digest(token), time.time() + lifetime))
    return token


def application(hub, cfg):
    from .journal_bot import lesson_subject, all_homework, CURRENT, HOMEWORK, subject
    db = hub.store.conn
    db.execute("""CREATE TABLE IF NOT EXISTS widgets (
        uid INTEGER, kind TEXT, hash TEXT UNIQUE, expiry REAL, PRIMARY KEY(uid,kind))""")
    for action in ("DELETE", "UPDATE OF username,password_enc", "INSERT"):
        db.execute(f"""CREATE TRIGGER IF NOT EXISTS revoke_widget_{action.split()[0]}
            AFTER {action} ON journal_accounts BEGIN
            DELETE FROM widgets WHERE uid={"NEW" if action == "INSERT" else "OLD"}.tg_user_id; END""")
    app = web.Application()
    headers = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}

    async def install(request):
        page = Path(__file__).with_name("install.html").read_text()
        script = Path(__file__).with_name("Jornal.js").read_text().replace("BASE_URL", URL)
        return web.Response(text=page.replace("SCRIPT_SOURCE", script), content_type="text/html", headers=headers)

    def authorized(request, kind):
        auth = request.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            raise web.HTTPUnauthorized()
        row = db.execute("SELECT uid FROM widgets WHERE kind=? AND hash=? AND expiry>?",
                         (kind, digest(auth[7:]), time.time())).fetchone()
        if not row or not cfg.can_use_journal(row[0]) or hub.store.is_blocked(row[0]):
            raise web.HTTPUnauthorized()
        return row[0]

    async def connect(request):
        uid = authorized(request, "link")
        with db:
            db.execute("DELETE FROM widgets WHERE uid=? AND kind='link'", (uid,))
            token = issue(hub.store, uid, "device")
        return web.json_response({"token": token}, headers=headers)

    async def schedule(request):
        uid = authorized(request, "device")
        client = hub.client(uid)
        if not client:
            raise web.HTTPUnauthorized()
        now = datetime.now(ZoneInfo(cfg.timezone))
        day = now.date()
        try:
            rows = await client.schedule(day)
            if not rows or all(x.get("finished_at") and str(x["finished_at"])[:5] <= now.strftime("%H:%M") for x in rows):
                day += timedelta(days=1)
                rows = await client.schedule(day)
        except Exception:
            raise web.HTTPServiceUnavailable()
        try:
            items = await all_homework(client, CURRENT, HOMEWORK)
            items.sort(key=lambda i: str(i.get("creation_time") or ""), reverse=True)
            homework = list(dict.fromkeys(subject(i).strip() for i in items))
        except Exception:
            homework = None  # Не скрываем расписание при сбое загрузки ДЗ.
        authorized(request, "device")
        return web.json_response(dict(day=day.isoformat(), today=now.date().isoformat(),
            homework=homework, lessons=[dict(start=str(x.get("started_at") or "")[:5],
                name=lesson_subject(x)) for x in rows]), headers=headers)

    app.router.add_get("/install", install)
    app.router.add_post("/connect", connect)
    app.router.add_get("/schedule", schedule)
    return app


async def start(hub, cfg):
    runner = web.AppRunner(application(hub, cfg), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", 8787).start()
    return runner
