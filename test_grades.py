import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from bot import grades, journal_bot as j
from bot.db import Store


class Tests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = Store(Path(":memory:"))
        self.addCleanup(self.db.conn.close)
        self.db.save_journal_account(1, "x", "y")
        self.cfg = SimpleNamespace(can_use_journal=lambda uid: True, is_admin=lambda uid: False,
                                   journal_webapp_url=None)
        self.bot = AsyncMock()
        self.client = AsyncMock()
        self.client.visits.return_value = [
            dict(date_visit="2026-12-20", spec_name="Химия", home_work_mark=3),
            dict(date_visit="2026-12-21", spec_name="Химия", home_work_mark="5", lab_work_mark=4),
            dict(date_visit="2026-12-20", spec_name="Физика", class_work_mark=5),
            dict(date_visit="2026-12-27", spec_name="Алгебра", home_work_mark=4),
            dict(date_visit="2026-12-28", spec_name="Музыка", home_work_mark=5)]
        self.hub = SimpleNamespace(client=lambda uid: self.client)

    def test_math(self):
        for raw in ("0", "5.1", "nan", "-1", "4,2,1"):
            self.assertIsNone(grades.goal(raw))
        self.assertEqual(grades.goal("4,50"), grades.goal("4.5"))
        self.assertEqual(grades.needed([3,4], grades.goal("4.5"), 5), 4)
        self.assertEqual(grades.needed([3], grades.goal("3.7"), 4), 3)
        self.assertIsNone(grades.needed([3], grades.goal("4"), 4))
        self.assertIsNone(grades.needed([4], grades.goal("5"), 5))
        self.assertEqual(grades.needed([5], grades.goal("5"), 5), 0)

    def test_trend(self):
        old = datetime(2026, 12, 20).date()
        day = datetime(2026, 12, 27).date()
        self.assertEqual(grades.report({"А": [(old, 4)]}, day), "")
        body = grades.report({"А": [(old, 5), (day, 3)], "Б": [(old, 4), (day, 4)]}, day)
        self.assertIn("📉 5,00 → 4,00", body)
        self.assertIn("➖ 4,00 → 4,00", body)

    async def test_calculator(self):
        msg = SimpleNamespace(chat=SimpleNamespace(type="private"), from_user=SimpleNamespace(id=1),
                              answer=AsyncMock(), text="4,5")
        state = AsyncMock()
        await j.calculator(msg, state, self.hub)
        keys = msg.answer.call_args.kwargs["reply_markup"].inline_keyboard
        key = next(row[0] for row in keys if "Химия" in row[0].text)
        cb = SimpleNamespace(message=msg, from_user=msg.from_user, data=key.callback_data, answer=AsyncMock())
        await j.pick_grade(cb, state, self.hub)
        state.get_data.return_value = state.set_data.call_args.args[0]
        await j.calculate_goal(msg, state, self.hub)
        self.assertIn("Пятёрок нужно <b>3</b>", msg.answer.call_args.args[0])

    async def test_sunday(self):
        for k in ("digest", "morning"):
            self.db.set_journal_setting(1, k, False)
        for day,hour in [(26,20),(27,19),(27,20),(27,21)]:
            await j.send_digests(self.bot,self.cfg,self.db,self.hub,datetime(2026,12,day,hour))
        self.bot.send_message.assert_awaited_once()
        body = self.bot.send_message.call_args.args[1]
        self.assertIn("3,00 → 4,00", body)
        self.assertIn("Алгебра", body)
        self.assertNotIn("Физика", body)
        self.assertNotIn("Музыка", body)

    async def test_news(self):
        for uid in (1,2,3):
            self.db.touch_user(uid, None, "test")
        self.db.set_blocked(3, True)
        with patch.object(j.asyncio, "sleep", new=AsyncMock()):
            for _ in range(2):
                await j.announce_update(self.bot,self.cfg,self.db,self.hub)
            self.assertEqual([x.args[0] for x in self.bot.send_message.await_args_list],[1,2])
            with patch.object(j,"UPDATE_TEXT","new"):
                await j.announce_update(self.bot,self.cfg,self.db,self.hub)
            self.assertEqual(self.bot.send_message.await_count,4)
