import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from aiohttp.test_utils import TestClient, TestServer
from bot import widget, journal_bot
from bot.db import Store


class TestWidget(unittest.IsolatedAsyncioTestCase):
    async def test_access(self):
        store = Store(Path(":memory:"))
        store.save_journal_account(42, "a", "b")
        client = SimpleNamespace(schedule=AsyncMock(return_value=[
            dict(subject_name="Химия", started_at="09:00", finished_at="10:00", secret="test")]))
        client.homework = AsyncMock(return_value=SimpleNamespace(has_next=False, items=[
            dict(name_spec="Алгебра", creation_time="2026-01-01"),
            dict(name_spec="Химия", creation_time="2026-01-02"),
            dict(name_spec="Химия", creation_time="2026-01-03")]))
        hub = SimpleNamespace(store=store, client=lambda uid: client if uid == 42 else None)
        cfg = SimpleNamespace(can_use_journal=lambda uid: True, timezone="UTC")
        async with TestClient(TestServer(widget.application(hub, cfg))) as api:
            page = await (await api.get("/install")).text()
            self.assertIn("new ListWidget()", page)
            async def pair():
                key = widget.issue(store, 42, "link")
                headers = {"Authorization": "Bearer " + key}
                result = await (await api.post("/connect", headers=headers)).json()
                self.assertEqual((await api.post("/connect", headers=headers)).status, 401)
                return {"Authorization": "Bearer " + result["token"]}
            auth = await pair()
            data = await (await api.get("/schedule", headers=auth)).json()
            self.assertEqual(data["lessons"][0]["name"], "Химия")
            self.assertNotIn("secret", data["lessons"][0])
            self.assertEqual(data["homework"], ["Химия", "Алгебра"])
            self.assertEqual(set(data["lessons"][0]), {"start", "name"})
            client.homework.return_value.items = []
            self.assertEqual((await (await api.get("/schedule", headers=auth)).json())["homework"], [])
            client.homework.side_effect = TimeoutError()
            self.assertIsNone((await (await api.get("/schedule", headers=auth)).json())["homework"])
            widget.URL = "https://example.org"
            message = SimpleNamespace(chat=SimpleNamespace(type="private"), from_user=SimpleNamespace(id=42),
                                      text="/widget_off", answer=AsyncMock())
            await journal_bot.widget_link(message, AsyncMock(), hub, cfg)
            self.assertEqual((await api.get("/schedule", headers=auth)).status, 401)
            auth = await pair()
            store.delete_journal_account(42)
            self.assertEqual((await api.get("/schedule", headers=auth)).status, 401)
        store.conn.close()
