import io
import json
import os
import tempfile
import sys
import unittest
from contextlib import redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "bot"))

import coupang_bot  # noqa: E402

ITEM = {"title": "x", "url": "https://c.com/1", "price": 1000, "imageUrl": "https://img/1.jpg"}
ENV = {"APIFY_TOKEN": "a", "TELEGRAM_BOT_TOKEN": "b", "TELEGRAM_CHAT_ID": "-100"}


class SendItemTests(unittest.TestCase):
    def test_photo_failure_falls_back_to_message(self):
        calls = []

        def fake(token, method, payload):
            calls.append(method)
            if method == "sendPhoto":
                raise RuntimeError("bad image")
            return {"ok": True}

        with mock.patch.object(coupang_bot, "tg_call", side_effect=fake):
            self.assertTrue(coupang_bot.send_item("b", "-100", ITEM))
        self.assertEqual(calls, ["sendPhoto", "sendMessage"])

    def test_no_image_uses_message(self):
        item = {k: v for k, v in ITEM.items() if k != "imageUrl"}
        with mock.patch.object(coupang_bot, "tg_call", return_value={"ok": True}) as m:
            coupang_bot.send_item("b", "-100", item)
        self.assertEqual(m.call_args[0][1], "sendMessage")

    def test_total_failure_returns_false(self):
        with mock.patch.object(coupang_bot, "tg_call", side_effect=RuntimeError("x")):
            self.assertFalse(coupang_bot.send_item("b", "-100", ITEM))


def kst(h, m=0, day=14):
    return coupang_bot.datetime.datetime(2026, 12, day, h, m, tzinfo=coupang_bot.KST)


def items(n, start=0):
    return [dict(ITEM, productId=str(i), discountPercentage=50) for i in range(start, start + n)]


class DueSlotTests(unittest.TestCase):
    def test_windows(self):
        cases = {(7, 59): None, (8, 0): "morning", (10, 59): "morning", (11, 0): None,
                 (12, 7): "noon", (14, 59): "noon", (15, 30): None, (18, 37): "evening",
                 (20, 59): "evening", (21, 0): None, (1, 42): None, (9, 9): "morning"}
        for (h, m), want in cases.items():
            self.assertEqual(coupang_bot.due_slot(kst(h, m)), want, f"{h}:{m}")


class MainTests(unittest.TestCase):
    def setUp(self):
        p = mock.patch.dict(os.environ, ENV)
        p.start()
        self.addCleanup(p.stop)
        s = mock.patch.object(coupang_bot.time, "sleep")
        s.start()
        self.addCleanup(s.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.pool = os.path.join(self.tmp.name, "pool.json")
        self.hist = os.path.join(self.tmp.name, "posted.json")

    def run_at(self, when, fetched=None, send=True, argv=()):
        by_cat = {"A": fetched} if isinstance(fetched, list) else None
        collect = mock.patch.object(
            coupang_bot, "collect",
            side_effect=fetched if isinstance(fetched, Exception) else None,
            return_value=by_cat)
        with mock.patch.object(coupang_bot, "now_kst", return_value=when), collect as c, \
             mock.patch.object(coupang_bot, "send_item", return_value=send) as si, \
             redirect_stdout(io.StringIO()):
            rc = coupang_bot.main(["--pool", self.pool, "--history", self.hist, *argv])
        return rc, c.call_count, si.call_count

    def read_pool(self):
        with open(self.pool, encoding="utf-8") as f:
            return json.load(f)

    def test_night_run_does_nothing(self):
        # 15 soat kechikkan ishga tushish (01:42) — hech narsa qilmaydi
        self.assertEqual(self.run_at(kst(1, 42), items(20)), (0, 0, 0))
        self.assertFalse(os.path.exists(self.pool))

    def test_full_day(self):
        self.assertEqual(self.run_at(kst(8, 7), items(30)), (0, 1, 5))
        self.assertEqual(self.run_at(kst(8, 37), items(30)), (0, 0, 0))   # takror emas
        self.assertEqual(self.run_at(kst(12, 37), items(30)), (0, 0, 10))  # qayta qidirmaydi
        self.assertEqual(self.run_at(kst(18, 7), items(30)), (0, 0, 5))
        pool = self.read_pool()
        self.assertEqual(pool["done"], ["morning", "noon", "evening"])
        self.assertEqual(pool["queue"], [])
        # ertasi kuni — yangi qidiruv, kechagilar takrorlanmaydi
        rc, fetches, sent = self.run_at(kst(8, 7, day=15), items(25))
        self.assertEqual((rc, fetches, sent), (0, 1, 5))
        with open(self.hist, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["24"], "2026-12-15")   # faqat yangi 20–24 yuborildi

    def test_missed_morning_noon_still_posts(self):
        self.assertEqual(self.run_at(kst(12, 37), items(30)), (0, 1, 10))
        self.assertEqual(self.read_pool()["done"], ["noon"])

    def test_old_format_pool_is_refetched(self):
        with open(self.pool, "w", encoding="utf-8") as f:
            json.dump({"date": "2026-12-14", "queue": []}, f)
        self.assertEqual(self.run_at(kst(18, 7), items(10)), (0, 1, 5))

    def test_fetch_error_retried_then_gives_up_quietly(self):
        err = RuntimeError("HTTP 402")
        for _ in range(coupang_bot.MAX_FETCH_ATTEMPTS):
            self.assertEqual(self.run_at(kst(8, 7), err), (1, 1, 0))
        self.assertEqual(self.run_at(kst(8, 37), err), (0, 0, 0))

    def test_empty_fetch_returns_1_and_not_refetched(self):
        self.assertEqual(self.run_at(kst(8, 7), []), (1, 1, 0))
        self.assertEqual(self.run_at(kst(12, 7), []), (0, 0, 0))

    def test_all_failures_returns_1(self):
        self.assertEqual(self.run_at(kst(8, 7), items(5), send=False), (1, 1, 5))

    def test_manual_slot_runs_outside_window(self):
        self.assertEqual(self.run_at(kst(22, 0), items(10), argv=["--slot", "evening"]), (0, 1, 5))

    def test_scheduled_run_ignores_old_slot_argument(self):
        with mock.patch.dict(os.environ, {"GITHUB_EVENT_NAME": "schedule"}):
            self.assertEqual(self.run_at(kst(1, 42), items(10), argv=["--slot", "evening"]), (0, 0, 0))

    def test_dry_run_sends_nothing_and_saves_nothing(self):
        out = io.StringIO()
        with mock.patch.object(coupang_bot, "now_kst", return_value=kst(8, 7)), \
             mock.patch.object(coupang_bot, "collect", return_value={"A": [dict(ITEM, discountPercentage=10)]}), \
             mock.patch.object(coupang_bot, "tg_call") as tg, redirect_stdout(out):
            self.assertEqual(coupang_bot.main(["--dry-run", "--pool", self.pool, "--history", self.hist]), 0)
        tg.assert_not_called()
        self.assertIn("Coupang'da ko'rish", out.getvalue())
        self.assertFalse(os.path.exists(self.pool))

    def test_missing_env_returns_1(self):
        with mock.patch.dict(os.environ, {"APIFY_TOKEN": ""}), \
             mock.patch.object(coupang_bot, "now_kst", return_value=kst(8, 7)), \
             redirect_stdout(io.StringIO()), mock.patch.object(coupang_bot, "collect") as f:
            self.assertEqual(coupang_bot.main(["--pool", self.pool, "--history", self.hist]), 1)
        f.assert_not_called()


if __name__ == "__main__":
    unittest.main()
