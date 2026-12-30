import unittest
from types import SimpleNamespace
from unittest.mock import patch, AsyncMock

from test_growth import Growth as _Base, m
import vpn

setup = _Base.setUp
del _Base


def pay(plan="vpn_month", price=99, charge="p"):
    return SimpleNamespace(invoice_payload=plan+":21", total_amount=price, currency="XTR",
                           telegram_payment_charge_id=charge, id=charge)


class VPN(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        setup(self)
        self.enterContext(patch.object(vpn, "ENABLED", True))
        m.track_first_start(21, "/start")

    def test_home_vpn_trial(self):
        with patch.object(m, "WEBAPP_URL", "https://example.org"):
            home = m.rich_home(21)
            rows = [r.buttons for r in home.blocks if r.type == "buttons"]
            self.assertEqual([len(r) for r in rows], [1, 2, 1, 2, 2, 2])
            self.assertIn("3 дня бесплатно", rows[3][0].text)
            self.assertEqual(rows[0][0].style, "success")
            self.assertEqual(rows[2][0].web_app.url, "https://example.org/app")
            self.assertEqual([b.callback_data for r in rows for b in r],
                             ["plans", "demo", "setup", None, "vpn_menu", "sub_menu",
                              "invite", "privacy", "journal", "full_help"])
            inline = m.start_inline("Ultra_Modex_bot", 21).inline_keyboard
            self.assertEqual([[b.text for b in r] for r in rows],
                             [[b.text for b in r] for r in inline])
            self.assertIsNone(vpn.access(m, 21))
            self.assertIn("vpn_free", str(m.vpn_menu(21)))
            self.assertTrue(vpn.claim_free(m, 21))
            self.assertNotIn("3 дня бесплатно", str(m.rich_home(21)))
            self.assertIn("Мой VPN", str(m.rich_home(21)))
            self.assertEqual(m.vpn_menu(21)[1].inline_keyboard[-1][1].callback_data, "home")

    def test_home_vpn_without_app(self):
        with patch.object(m, "WEBAPP_URL", ""):
            m.upsert_conn("new21", 21, 21, True)
            self.assertEqual(m.home_rows(21)[1][1].callback_data, "menu_last")
            self.assertNotIn("3 дня бесплатно", str(m.rich_home(m.ADMIN_ID)))
            self.assertNotIn("vpn_menu", str(m.rich_home(-100)))
            pay_user = 22
            m.db.execute("INSERT INTO charges VALUES(?, ?, 'vpn_month', 99, ?)",
                         ("vpn-paid", pay_user, int(m.time.time())))
            self.assertNotIn("3 дня бесплатно", str(m.rich_home(pay_user)))

    @patch("vpn.time.time", return_value=1800000000)
    def test_referral_days(self, clock):
        for uid in (22, 23):
            m.track_first_start(uid, "/start " + m.invite_payload(21))
            m.upsert_conn(str(uid), uid, uid, True)
            m.upsert_conn(str(uid), uid, uid, True)
            self.assertEqual(vpn.access(m, 21)["expires"], clock() + (2 if uid == 22 else 7)*86400)
            self.assertEqual(vpn.status(m, 21)["free_available"], uid == 22)
            self.assertEqual(vpn.claim_free(m, 21), uid == 22)

    def test_prices(self):
        for kind, prices in vpn.PRICES.items():
            for term, price in prices.items():
                plan = kind+"_"+term
                self.assertEqual(vpn.invoice(m, 21, plan)["prices"][0].amount, price)
                self.assertEqual(vpn.verify(pay(plan, price), 21), plan)
                self.assertIsNone(vpn.verify(pay(plan, price), 22))
                self.assertIsNone(vpn.verify(pay(plan, price+1), 21))
        self.assertFalse(vpn.available(m, 77, "vpn_month"))
        self.assertEqual(len(m.vpn_menu(21)[1].inline_keyboard), 10)

    def test_terms(self):
        self.assertEqual(vpn.record(m, 21, pay()), "paid")
        first = vpn.access(m, 21)["expires"]
        self.assertFalse(m.has_active_sub(21))
        self.assertEqual(vpn.record(m, 21, pay()), "duplicate")
        self.assertEqual(vpn.record(m, 21, pay("premium_month", 139, "b")), "paid")
        self.assertTrue(m.has_active_sub(21))
        self.assertEqual(vpn.access(m, 21)["expires"], first+30*86400)

    def test_trial(self):
        self.assertTrue(vpn.checkout(m, 21, pay("vpn_trial", 19)))
        self.assertFalse(vpn.checkout(m, 21, pay("premium_trial", 25, "b")))
        vpn.record(m, 21, pay("vpn_trial", 19))
        self.assertEqual(vpn.record(m, 21, pay("premium_trial", 25, "b")), "refund")
        self.assertTrue(m.is_trial_available(21))
        self.assertFalse(vpn.available(m, 21, "premium_trial"))

    async def test_timeout_retry(self):
        vpn.record(m, 21, pay())
        end = vpn.access(m, 21)["expires"]
        data = dict(subscription_url="https://example.org/a", expires_at=end, device_limit=3)
        with patch.object(vpn, "request", AsyncMock(side_effect=[None, TimeoutError(), data, {}, data])) as req:
            self.assertFalse(await vpn.sync(m, 21))
            self.assertTrue(vpn.status(m, 21)["pending"])
            with m.db:
                m.db.execute("UPDATE vpn_access SET retry=0")
            self.assertTrue(await vpn.sync(m, 21))
            self.assertEqual(req.await_args_list[3].args[-1], dict(expires_at=end, device_limit=3))
            self.assertFalse(vpn.status(m, 21)["pending"])
            self.assertFalse(await vpn.sync(m, 21))

    async def test_private_api(self):
        import server
        from aiohttp.test_utils import TestClient, TestServer
        bot = AsyncMock()
        bot.create_invoice_link.return_value = "https://t.me/test"
        with patch.object(server, "verify", return_value=21) as verify:
            async with TestClient(TestServer(server.create_app(bot, m))) as http:
                self.assertEqual((await http.get("/api/vpn")).status, 200)
                self.assertEqual((await http.get("/api/me")).status, 403)
                res = await http.post("/api/vpn_invoice", json={"plan":"vpn_month"})
                self.assertEqual(res.status, 200)
                self.assertEqual(bot.create_invoice_link.await_args.kwargs["payload"], "vpn_month:21")
                for expected in [True, False]:
                    res = await http.post("/api/vpn_free", json={"activate": True})
                    self.assertEqual(await res.json(), {"granted": expected})
                verify.return_value = 22
                res = await http.post("/api/vpn_free", json={"activate": True})
                self.assertEqual(res.status, 403)
                self.assertEqual((await http.post("/api/vpn_link", json={})).status, 403)

    def test_free_once(self):
        with patch.object(vpn.time, "time", return_value=2000000000):
            self.assertTrue(vpn.status(m, 21)["free_available"])
            self.assertTrue(vpn.claim_free(m, 21))
            self.assertFalse(vpn.claim_free(m, 21))
            self.assertEqual(vpn.access(m, 21)["expires"], 2000000000+259200)
            self.assertTrue(vpn.status(m, 21)["pending"])
            self.assertFalse(m.has_active_sub(21))
            self.assertTrue(m.is_trial_available(21))
            self.assertFalse(vpn.claim_free(m, 77))
            self.assertEqual(m.db.execute("SELECT count(*) FROM charges").fetchone()[0], 0)
        with patch.object(vpn.time, "time", return_value=2000300000):
            m.migrate_db()
            self.assertFalse(vpn.status(m, 21)["active"])
            self.assertFalse(vpn.claim_free(m, 21))

    def test_free_then_paid(self):
        self.assertTrue(vpn.claim_free(m, 21))
        end = vpn.access(m, 21)["expires"]
        self.assertTrue(vpn.checkout(m, 21, pay("vpn_trial", 19)))
        self.assertEqual(vpn.record(m, 21, pay("vpn_trial", 19)), "paid")
        self.assertEqual(vpn.access(m, 21)["expires"], end+7*86400)
        self.assertFalse(vpn.available(m, 21, "premium_trial"))
        self.assertFalse(vpn.claim_free(m, 21))

    def test_paid_first(self):
        vpn.record(m, 21, pay())
        self.assertFalse(vpn.claim_free(m, 21))
        self.assertFalse(vpn.status(m, 21)["free_available"])

    def test_metrics_and_conversion(self):
        vpn.claim_free(m, 21)
        vpn.record(m, 21, pay())
        vpn.record(m, 21, pay("premium_month", 139, "second"))
        m.track_first_start(22, "/start " + m.invite_payload(21))
        m.upsert_conn("new", 22, 22, True)
        m.upsert_conn("new", 22, 22, True)
        m.migrate_db()
        m.vpn_menu(21)
        vpn.track_open(m, 21)
        vpn.track_open(m, 22)
        vpn.track_open(m, m.ADMIN_ID)
        report = vpn.statistics(m)
        self.assertIn("с обновления — 2 (по приглашению — 1)", report)
        self.assertIn("в бот по приглашению — 1", report)
        self.assertIn("за всё время — 1", report)
        for part in ("72 часа — 1", "1 (100.0%)", "друзей — 2", "238 ⭐"):
            self.assertIn(part, report)

    async def test_admin_only(self):
        msg = SimpleNamespace(chat=SimpleNamespace(type="private"),
                              from_user=SimpleNamespace(id=21), answer=AsyncMock())
        await m.cmd_vpnstats(msg)
        msg.from_user.id = 77
        msg.chat.type = "group"
        await m.cmd_vpnstats(msg)
        msg.answer.assert_not_awaited()
        msg.chat.type = "private"
        await m.cmd_vpnstats(msg)
        msg.answer.assert_awaited_once()

    async def test_notice_stages(self):
        bot = SimpleNamespace(send_message=AsyncMock())
        vpn.claim_free(m, 21)
        end = vpn.access(m, 21)["expires"]
        for left, count in [(86401,0),(86400,1),(10800,2),(0,3)]:
            with patch.object(vpn.time, "time", return_value=end-left):
                await vpn.send_notices(m, bot)
                m.migrate_db()
                await vpn.send_notices(m, bot)
                self.assertEqual(bot.send_message.await_count, count)
        keys = bot.send_message.call_args.kwargs["reply_markup"].inline_keyboard
        self.assertEqual([row[0].callback_data for row in keys], ["vpn_menu","invite"])

    async def test_notice_retry_and_renew(self):
        bot = SimpleNamespace(send_message=AsyncMock(side_effect=[TimeoutError(),None,None]))
        vpn.claim_free(m, 21)
        end = vpn.access(m, 21)["expires"]
        for left in [9000,8999,8400]:
            with patch.object(vpn.time, "time", return_value=end-left):
                await vpn.send_notices(m, bot)
        self.assertEqual(bot.send_message.await_count, 2)
        with patch.object(vpn.time, "time", return_value=end-100):
            vpn.record(m, 21, pay())
        with patch.object(vpn.time, "time", return_value=end):
            await vpn.send_notices(m, bot)
            self.assertEqual(bot.send_message.await_count, 2)
        with patch.object(vpn.time, "time", return_value=vpn.access(m,21)["expires"]-900):
            await vpn.send_notices(m, bot)
            self.assertEqual(bot.send_message.await_count, 3)

    async def test_expired_notice_buttons(self):
        bot = AsyncMock()
        bot.me.return_value = SimpleNamespace(username="Ultra_Modex_bot")
        msg = SimpleNamespace(bot=bot, chat=SimpleNamespace(type="private", id=21), rich_message=None,
                              animation=None, photo=None, video=None, document=None,
                              reply_markup=None, edit_text=AsyncMock())
        cb = SimpleNamespace(message=msg, from_user=SimpleNamespace(id=21), data="invite",
                             answer=AsyncMock(side_effect=m.TelegramBadRequest(
                                 method=None, message="Bad Request: query is too old and response timeout expired or query ID is invalid")))
        await m.cb_invite(cb, bot)
        self.assertIn("Пригласить друзей", str(msg.edit_text.await_args.kwargs["rich_message"]))
        cb.data = "vpn_menu"
        await m.vpn_callback(cb, bot)
        self.assertIn("Ultra Modex VPN", str(msg.edit_text.await_args.kwargs["rich_message"]))
        cb.answer.side_effect = m.TelegramBadRequest(method=None, message="other bad request")
        with self.assertRaises(m.TelegramBadRequest):
            await m.cb_invite(cb, bot)

    async def test_admin_command_list(self):
        bot = AsyncMock()
        await m.set_commands(bot)
        scopes = [([cmd.command for cmd in call.args[0]], call.kwargs["scope"])
                  for call in bot.set_my_commands.await_args_list]
        self.assertEqual([scope.chat_id for cmds, scope in scopes if "vpnstats" in cmds], [77])

    async def test_vpnstats_dispatch(self):
        from aiogram.types import Message
        from aiogram import Bot
        bot = Bot("123456:fake")
        msg = Message.model_validate(dict(message_id=1, date=1800000000, chat=dict(id=77,type="private"),
            from_user=dict(id=77,is_bot=False,first_name="test"), text="/vpnstats"))
        with patch.object(Message, "answer", new_callable=AsyncMock) as answer:
            await m.dp.message.trigger(msg, bot=bot)
            answer.assert_awaited_once()
            self.assertIn("VPN", answer.call_args.args[0])
