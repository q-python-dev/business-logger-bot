import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

from aiogram.types import Update
from aiohttp.test_utils import TestClient, TestServer

import friends
import pulse
import server
from test_growth import Growth as _Base, m

setup = _Base.setUp
del _Base
BOT = "Ultra_Modex_bot"


class Friends(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        setup(self)
        self.now = int(m.time.time())

    def test_vote_privacy_and_close(self):
        code = friends.create(m.db, 801, "fun", self.now)

        def act(user, action, option=None):
            return friends.view(m.db, user, code, self.now, BOT, action, option)

        a = act(801, "vote", 2)
        self.assertEqual(parse_qs(urlsplit(a["share"]).query)["url"], [a["link"]])
        self.assertEqual(a["link"], "https://t.me/Ultra_Modex_bot?start=plan_" + code)
        self.assertTrue(a["owner"])
        b = act(802, "show")
        self.assertIsNone(b["mine"])
        self.assertFalse(b["owner"])
        self.assertEqual(set(b), {"code", "question", "answers", "counts", "mine", "owner",
                                 "closed", "expires", "link", "share", "result"})
        for choice in (2, 2, 1):
            b = act(802, "vote", choice)
        self.assertEqual(b["counts"], [0, 1, 1, 0])
        self.assertEqual(b["result"], "Пока поровну")
        self.assertEqual(b["mine"], 1)
        self.assertEqual(act(801, "show")["mine"], 2)
        self.assertEqual(act(802, "undo")["counts"], [0, 0, 1, 0])
        with self.assertRaises(ValueError):
            act(802, "close")
        self.assertTrue(act(801, "close")["closed"])
        for action in ("vote", "undo"):
            with self.assertRaises(ValueError):
                act(802, action, 1)
        text, keys = m.poll_view(act(802, "show"))
        self.assertIn("завершено", text)
        self.assertNotIn("vote:", str(keys))

    def test_limits_and_cleanup(self):
        with self.assertRaises(ValueError):
            friends.create(m.db, 801, "arbitrary", self.now)
        code = friends.create(m.db, 801, "when", self.now)
        for choice in (-1, 3, 5, True, None, "0"):
            with self.assertRaises(ValueError):
                friends.view(m.db, 802, code, self.now, BOT, "vote", choice)
        friends.view(m.db, 802, code, self.now, BOT, "vote", 1)
        friends.view(m.db, 801, code, self.now, BOT, "close")
        for topic in ("movie", "power"):
            friends.create(m.db, 801, topic, self.now + 1)
        end = self.now + friends.DAY
        with self.assertRaises(ValueError):
            friends.create(m.db, 801, "fun", end - 1)
        self.assertIsNotNone(friends.available(m.db, code, end - 1))
        self.assertIsNone(friends.available(m.db, code, end))
        with self.assertRaises(ValueError):
            friends.view(m.db, 801, code, end, BOT)
        friends.create(m.db, 801, "fun", end)
        friends.clean(m.db, end)
        self.assertEqual(len(friends.owned(m.db, 801, end)), 3)
        self.assertEqual(m.db.execute("SELECT count(*) FROM friend_votes").fetchone()[0], 0)
        self.assertEqual(m.db.execute("SELECT count(*) FROM friend_plans").fetchone()[0], 3)

    def test_sources(self):
        code = friends.create(m.db, 801, "power", self.now)
        for uid, payload in enumerate(("plan_" + code, "plan_" + code, "plan_" + "Z"*22,
                                       "plans", "clip01", "site_demo", "site_plans"), 801):
            m.track_first_start(uid, "/start " + payload)
            m.track_first_start(uid, "/start yt")
        sources = m.db.execute("SELECT source FROM acquisition ORDER BY owner_id")
        self.assertEqual([r[0] for r in sources],
                         ["direct", "plans", "direct", "direct", "clip01", "site_demo", "site_plans"])
        self.assertEqual(m.db.execute("SELECT count(*) FROM referrals").fetchone()[0], 0)

    async def test_dispatcher_two_users(self):
        async with m.Bot("123456:test") as bot:
            with patch.object(m.Bot, "__call__", AsyncMock(return_value=True)) as send, \
                 patch.object(bot, "me", AsyncMock(return_value=SimpleNamespace(username=BOT))):
                async def run(uid, text):
                    user = dict(id=uid, first_name="Private", is_bot=False)
                    message = dict(message_id=1, date=self.now, chat=dict(id=uid, type="private"),
                                   from_user=user, text=text)
                    if text.startswith("/"):
                        update = dict(message=message)
                    else:
                        update = dict(callback_query=dict(id="test", from_user=user, data=text,
                                                           chat_instance="local", message=message))
                    send.reset_mock()
                    await m.dp.feed_update(bot, Update(update_id=1, **update))
                    method = send.await_args.args[0]
                    self.assertIsNone(method.reply_markup)
                    blocks = method.rich_message.blocks
                    return SimpleNamespace(
                        text="\n".join(str(b.text) for b in blocks if b.type == "paragraph"),
                        rows=[b.buttons for b in blocks if b.type == "buttons"],
                    )

                menu = await run(801, "/menu")
                self.assertEqual(menu.rows[0][0].callback_data, "plans")
                self.assertIn("newplan:fun", str((await run(801, "/plans")).rows))
                new = await run(801, "newplan:fun")
                code = friends.owned(m.db, 801, self.now)[0]["code"]
                self.assertIn("finish:" + code, str(new.rows))
                guest = await run(802, "/start plan_" + code)
                self.assertNotIn("finish:", str(guest.rows))
                self.assertIn("vote:" + code, str(guest.rows))
                await run(802, "vote:" + code + ":0")
                result = await run(801, "plan:" + code)
                self.assertIn("Голосов — 1", result.text)
                self.assertNotIn("Private", result.text)
                self.assertNotIn("Убрать мой голос", str(result.rows))
                self.assertIn("Да, завершить", str((await run(801, "finish:" + code)).rows))
                self.assertFalse(friends.available(m.db, code, self.now)["closed"])
                await run(801, "close:" + code)
                self.assertTrue(friends.available(m.db, code, self.now)["closed"])
                self.assertIn("newplan:", str((await run(803, "/start site_plans")).rows))
                self.assertIn("newplan:", str((await run(805, "/start clip01")).rows))
                self.assertIn("вымышленный", (await run(804, "/start site_demo")).text)
                self.assertIn("19:00", (await run(804, "demo_edit")).text)
                events = m.db.execute("SELECT event FROM product_days WHERE uid=802")
                self.assertEqual({r[0] for r in events}, {"visit", "joined", "voted"})

    async def test_app_access(self):
        bot = AsyncMock()
        bot.me.return_value = SimpleNamespace(username=BOT)
        async with TestClient(TestServer(server.create_app(bot, m))) as client:
            url = "/api/plans"
            self.assertEqual((await client.get(url)).status, 401)
            self.assertEqual((await client.post("/api/demo", json={"edited": True})).status, 401)
            with patch.object(server, "verify", return_value=801) as user:
                async def post(action):
                    return await client.post(url, json={"action": action})

                self.assertEqual((await client.get("/api/me")).status, 403)
                self.assertEqual((await client.get("/api/insights")).status, 403)
                self.assertEqual((await client.post("/api/demo", json={"edited": True})).status, 200)
                code = (await (await post("new:power")).json())["code"]
                self.assertEqual((await (await client.get(url)).json())["polls"][0]["code"], code)
                user.return_value = 802
                self.assertFalse((await (await client.get(url)).json())["polls"])
                self.assertEqual((await post("close:" + code)).status, 400)
                self.assertEqual((await post("vote:" + code + ":-1")).status, 400)
                self.assertEqual((await post("show:missing")).status, 409)
                self.assertEqual((await (await post("vote:" + code + ":1")).json())["mine"], 1)
                user.return_value = 801
                result = await (await post("show:" + code)).json()
                self.assertIsNone(result["mine"])
                self.assertEqual(result["counts"], [0, 1, 0, 0])
                user.return_value = 802
                self.assertIsNone((await (await post("undo:" + code)).json())["mine"])
                bot.send_message.assert_not_awaited()

    async def test_retention_confirmation(self):
        m.set_reminders(801, True)
        cb = SimpleNamespace(from_user=SimpleNamespace(id=801), data="retain:7", answer=AsyncMock())
        with patch.object(m, "panel", AsyncMock()) as panel:
            await m.change_retention(cb)
            self.assertIn("keep:7", str(panel.await_args))
            self.assertEqual(m.preferences(801)["keep_days"], 0)
            cb.data = "keep:7"
            await m.change_retention(cb)
        self.assertEqual(m.preferences(801), {"keep_days": 7, "reminders": True})
        self.assertEqual(m.preferences(802)["keep_days"], 0)
        with self.assertRaises(ValueError):
            m.set_retention(801, 1)

    async def test_daily(self):
        today = pulse.midnight(self.now)
        tomorrow = today + pulse.DAY
        self.assertEqual(today % pulse.DAY, 21 * 3600)
        for uid in (801, 802):
            m.track_first_start(uid, "/start clip01")
        for uid in (801, 801, 77):
            pulse.mark(m.db, 77, uid, "demo", self.now)
        pulse.mark(m.db, 77, 801, "visit", tomorrow)
        pulse.mark(m.db, 77, 801, "created", self.now)
        pulse.mark(m.db, 77, 802, "voted", self.now)
        pulse.mark(m.db, 77, 803, "voted", self.now)
        self.assertIn("Ролик 01 — 2 / 1 / 1", m.daily_text(today))
        self.assertIn("Попробовали демо — 1", m.daily_text(today))
        self.assertIn("Через 1 дн. — 1 из 2", m.daily_text(tomorrow))
        bot = AsyncMock()
        msg = SimpleNamespace(chat=SimpleNamespace(type="private"), from_user=SimpleNamespace(id=801),
                              text="/daily on", answer=AsyncMock())
        await m.cmd_daily(msg)
        msg.answer.assert_not_awaited()
        await m.daily_delivery(bot, tomorrow + 36000)
        bot.send_message.assert_not_awaited()
        msg.from_user.id = 77
        await m.cmd_daily(msg)
        await m.daily_delivery(bot, tomorrow + 35999)
        bot.send_message.assert_not_awaited()
        for _ in range(2):
            await m.daily_delivery(bot, tomorrow + 36000)
        bot.send_message.assert_awaited_once_with(77, m.daily_text(today))
        msg.text = "/daily off"
        await m.cmd_daily(msg)
        await m.daily_delivery(bot, tomorrow + pulse.DAY + 36000)
        bot.send_message.assert_awaited_once()

    def test_metrics_leave_pending_changes_alone(self):
        m.db.execute("INSERT INTO subscriptions(owner_id) VALUES(801)")
        pulse.mark(m.db, 77, 801, "demo", self.now)
        self.assertTrue(m.db.in_transaction)
        m.db.rollback()
        self.assertIsNone(m.get_sub(801))
