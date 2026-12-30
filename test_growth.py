import unittest
from unittest.mock import AsyncMock
from types import SimpleNamespace
import os
import tempfile
from unittest.mock import patch

sandbox = tempfile.TemporaryDirectory()
with patch.dict(os.environ, {"DATA_DIR": sandbox.name, "ADMIN_ID": "77", "BOT_TOKEN": ""}):
    import main as m



class Growth(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # Never clear a database when this module is loaded by another suite.
        conn = m.sqlite3.connect(":memory:")
        conn.row_factory = m.sqlite3.Row
        self.addCleanup(conn.close)
        for table in ("connections", "subscriptions"):
            sql = m.db.execute("SELECT sql FROM sqlite_master WHERE name=?", (table,)).fetchone()[0]
            conn.execute(sql)
        db_patch = patch.object(m, "db", conn)
        db_patch.start()
        self.addCleanup(db_patch.stop)
        admin_patch = patch.object(m, "ADMIN_ID", 77)
        admin_patch.start()
        self.addCleanup(admin_patch.stop)
        m.migrate_db()
        m.migrate_db()

    def test_attribution(self):
        m.track_first_start(801, "/start ig")
        m.track_first_start(801, "/start yt")
        m.upsert_conn("new801",801,801,False)
        self.assertEqual(m.acquisition_report()[0]["connected"],0)
        m.upsert_conn("new801",801,801,True)
        m.upsert_conn("new801",801,801,False)
        with m.db:
            for j in range(2):
                m.db.execute("INSERT INTO charges VALUES(?,801,'month',75,?)",
                             (f"growth{j}", int(m.time.time())))
        self.assertEqual(tuple(m.acquisition_report()[0]),("ig",1,1,1,150))

    def test_exclusions(self):
        m.upsert_conn("old802",802,802,True)
        for uid in (802,77):
            m.track_first_start(uid,"/start yt")
        self.assertEqual(m.acquisition_report(),[])
        m.track_first_start(803,"/start unknown")
        self.assertEqual(m.acquisition_report()[0]["source"],"direct")

    async def test_access(self):
        msg=SimpleNamespace(from_user=SimpleNamespace(id=804),answer=AsyncMock())
        bot=AsyncMock()
        bot.me.return_value=SimpleNamespace(username="Ultra_Modex_bot")
        await m.cmd_traffic(msg,bot)
        msg.answer.assert_not_awaited()
        msg.from_user.id=77
        await m.cmd_traffic(msg,bot)
        self.assertIn("Ultra_Modex_bot?start=share",msg.answer.call_args.args[0])
        self.assertIn("start%3Dshare",str(m.start_inline("Ultra_Modex_bot")))

    async def pay(self, uid, plan, charge):
        payment = SimpleNamespace(
            invoice_payload=f"{plan}:{uid}", currency="XTR",
            total_amount=m.PLANS[plan][2], telegram_payment_charge_id=charge,
        )
        msg = SimpleNamespace(from_user=SimpleNamespace(id=uid),
                              successful_payment=payment, answer=AsyncMock())
        await m.on_payment(msg, AsyncMock())

    def test_only_first_start(self):
        token = m.invite_payload(901)
        self.assertEqual(token, m.invite_payload(901))
        self.assertIn("invite", str(m.start_inline("Ultra_Modex_bot", 901)))
        self.assertIn(token, m.share_button("Ultra_Modex_bot", m.invite_payload(901)).url)
        self.assertEqual(m.invite_payload(77), "share")
        m.track_first_start(902, "/start yt")
        m.upsert_conn("existing", 903, 903, True)
        for uid in (901, 902, 903, 77):
            m.track_first_start(uid, "/start " + token)
        m.track_first_start(904, "/start ref_invalid")
        m.track_first_start(905, "/start " + token)
        m.track_first_start(905, "/start " + m.invite_payload(906))
        rows = m.db.execute("SELECT invitee, inviter FROM referrals")
        self.assertEqual(list(map(tuple, rows)), [(905, 901)])

    async def test_trial_then_payment(self):
        m.track_first_start(902, "/start " + m.invite_payload(901))
        await self.pay(902, "trial", "trial1")
        self.assertIsNone(m.get_sub(901))
        await self.pay(902, "month", "paid1")
        bonus = m.get_sub(901)
        self.assertEqual((bonus["plan"], bonus["trial_used"]), ("bonus", 0))
        self.assertTrue(m.has_active_sub(901))
        await self.pay(902, "month", "paid1")
        await self.pay(902, "year", "paid2")
        self.assertEqual(m.get_sub(901)["expires_at"], bonus["expires_at"])
        self.assertEqual(m.db.execute("SELECT days FROM referrals").fetchone()[0], 7)
        self.assertEqual(m.acquisition_report()[0]["source"], "share")

    async def test_add_to_active_plan(self):
        expiry = m.activate_sub(901, "month", 30)
        for uid, plan in [(902, "half"), (903, "year")]:
            m.track_first_start(uid, "/start " + m.invite_payload(901))
            await self.pay(uid, plan, str(uid))
        sub = m.get_sub(901)
        self.assertEqual(sub["plan"], "month")
        self.assertAlmostEqual((m.datetime.fromisoformat(sub["expires_at"]) - expiry).total_seconds(),
                               44 * 86400, delta=1)
        bot = AsyncMock()
        bot.me.return_value = SimpleNamespace(username="Ultra_Modex_bot")
        await m.show_invites(bot, 901)
        self.assertIn("Начислено дней — 44", str(bot.send_rich_message.await_args.kwargs["rich_message"]))

    async def test_payment_rollback(self):
        m.track_first_start(902, "/start " + m.invite_payload(901))
        with patch.object(m, "reward_inviter", side_effect=m.sqlite3.Error):
            with self.assertRaises(m.sqlite3.Error):
                await self.pay(902, "month", "retry")
        self.assertIsNone(m.get_sub(902))
        await self.pay(902, "month", "retry")
        self.assertTrue(m.has_active_sub(901))

    async def test_first_enabled_connection_and_purchase(self):
        m.track_first_start(902, "/start " + m.invite_payload(901))
        m.upsert_conn("one", 902, 902, False)
        self.assertIsNone(m.get_sub(901))
        before = m.datetime.now()
        m.upsert_conn("one", 902, 902, True)
        bonus = m.get_sub(901)
        expiry = m.datetime.fromisoformat(bonus["expires_at"])
        self.assertAlmostEqual((expiry - before).total_seconds(), 3 * 86400, delta=1)
        self.assertEqual(bonus["trial_used"], 0)
        m.migrate_db()
        for key, enabled in [("one", True), ("one", False), ("two", True)]:
            m.upsert_conn(key, 902, 902, enabled)
        self.assertEqual(m.get_sub(901)["expires_at"], bonus["expires_at"])
        await self.pay(902, "trial", "trial")
        await self.pay(902, "month", "paid")
        await self.pay(902, "year", "renewal")
        self.assertEqual(m.datetime.fromisoformat(m.get_sub(901)["expires_at"]),
                         expiry + m.timedelta(days=7))
        bot = AsyncMock()
        bot.me.return_value = SimpleNamespace(username="Ultra_Modex_bot")
        await m.show_invites(bot, 901)
        self.assertIn("Начислено дней — 10", str(bot.send_rich_message.await_args.kwargs["rich_message"]))
        self.assertIn("Бонусов за подключение — 1", str(bot.send_rich_message.await_args.kwargs["rich_message"]))

    async def test_payment_before_connection_and_two_friends(self):
        expiry = m.activate_sub(901, "month", 30)
        for uid in (902, 903):
            m.track_first_start(uid, "/start " + m.invite_payload(901))
        await self.pay(902, "half", "first")
        for uid in (902, 903):
            await m.on_connection(SimpleNamespace(id=str(uid), user=SimpleNamespace(id=uid),
                                                  is_enabled=True), AsyncMock())
        sub = m.get_sub(901)
        self.assertEqual(sub["plan"], "month")
        self.assertAlmostEqual((m.datetime.fromisoformat(sub["expires_at"]) - expiry).total_seconds(),
                               20 * 86400, delta=1)

    def test_connection_rollback(self):
        m.track_first_start(902, "/start " + m.invite_payload(901))
        with patch.object(m, "activate_sub", side_effect=m.sqlite3.Error):
            with self.assertRaises(m.sqlite3.Error):
                m.upsert_conn("one", 902, 902, True)
        self.assertIsNone(m.get_conn("one"))
        m.upsert_conn("one", 902, 902, True)
        self.assertTrue(m.has_active_sub(901))

    def test_no_retroactive_bonus(self):
        m.track_first_start(902, "/start " + m.invite_payload(901))
        with m.db:
            m.db.execute("DROP TABLE referral_connections")
            m.db.execute("UPDATE acquisition SET connected=1 WHERE owner_id=902")
        m.migrate_db()
        m.migrate_db()
        m.upsert_conn("again", 902, 902, True)
        self.assertIsNone(m.get_sub(901))

    async def test_mini_app_growth(self):
        import hashlib
        import hmac
        import json
        from urllib.parse import urlencode

        from aiohttp.test_utils import TestClient, TestServer
        import server

        token = "12345:test"
        def headers(uid):
            fields = {"user": json.dumps({"id": uid}), "auth_date": str(int(m.time.time()))}
            key = hmac.digest(b"WebAppData", token.encode(), hashlib.sha256)
            check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
            fields["hash"] = hmac.digest(key, check.encode(), hashlib.sha256).hex()
            return {"X-Telegram-Init-Data": urlencode(fields)}

        bot = AsyncMock()
        bot.me.return_value = SimpleNamespace(username="Ultra_Modex_bot")
        with patch.object(m, "BOT_TOKEN", token):
            app = server.create_app(bot, m)
        async with TestClient(TestServer(app)) as client:
            url = "/api/growth"
            self.assertEqual((await client.get(url)).status, 401)
            self.assertEqual((await client.get(url, headers=headers(801))).status, 403)
            m.upsert_conn("owner", 801, 801, True)
            m.track_first_start(802, "/start " + m.invite_payload(801))
            m.upsert_conn("friend", 802, 802, True)
            self.assertEqual((await client.post("/api/offers_seen")).status, 401)
            self.assertEqual((await client.post("/api/offers_seen", headers=headers(802))).status, 200)
            bot.create_invoice_link.return_value = "https://t.me/$test"
            async def post_extra(path, data):
                return await client.post("/api/"+path, headers=headers(801), json=data)
            self.assertEqual((await post_extra("theme", {"theme":"sakura"})).status,409)
            self.assertEqual((await post_extra("theme", {"theme":"ice"})).status,200)
            self.assertEqual(m.extras(801)["theme"],"ice")
            self.assertEqual(m.extras(802)["theme"],"cosmic")
            self.assertEqual((await post_extra("feedback", {"text":"My idea"})).status,200)
            self.assertEqual(bot.send_message.call_args.args,(77,"💌 Анонимный отзыв\n\nMy idea"))
            self.assertEqual((await post_extra("feedback", {"text":"Repeat"})).status,409)
            self.assertEqual((await post_extra("gift", {"plan":"trial"})).status,400)
            self.assertEqual((await post_extra("gift", {"plan":"year"})).status,200)
            self.assertEqual(bot.create_invoice_link.call_args.kwargs["payload"],"gift:801:year")
            bot.create_invoice_link.reset_mock()
            response = await client.post("/api/invoice", headers=headers(802), json={"plan":"month"})
            self.assertEqual(response.status, 200)
            self.assertEqual(m.funnel_counts()["offers"], 1)
            self.assertEqual(m.funnel_counts()["invoice"], 1)
            await self.pay(802, "month", "paid")
            owner = await (await client.get(url + "?uid=77", headers=headers(801))).json()
            self.assertEqual((owner["invited"], owner["connected"], owner["days"]), (1, 1, 10))
            self.assertEqual(owner["url"], "https://t.me/Ultra_Modex_bot?start=" + m.invite_payload(801))
            self.assertNotIn("report", owner)
            friend = await (await client.get(url, headers=headers(802))).json()
            self.assertNotEqual(owner["url"], friend["url"])
            self.assertEqual(friend["days"], 0)
            admin = await (await client.get(url, headers=headers(77))).json()
            self.assertNotIn("url", admin)
            self.assertEqual(admin["report"], [dict(label=m.SOURCES["share"], starts=1,
                                                     connected=1, buyers=1, stars=75, commission=None)])
            self.assertIn("https://t.me/Ultra_Modex_bot?start=ig", [o["url"] for o in admin["sources"]])
            page = await client.get("/")
            self.assertEqual(page.status, 200)
            body = await page.text()
            self.assertIn("start=site", body)
            self.assertNotIn(token, body)
            self.assertEqual((await client.get("/api/me")).status, 401)

            for endpoint, body in (("keep", {"days": True}), ("reminders", {"value": 1}),
                                   ("promo", {"code": 123})):
                response = await client.post("/api/"+endpoint, headers=headers(801), json=body)
                self.assertEqual(response.status, 400)
            self.assertEqual((await client.get("/api/insights")).status, 401)
            self.assertEqual((await client.post("/api/promo", headers=headers(77), json={"code":"ABC"})).status,400)
            await client.post("/api/keep", headers=headers(801), json={"days":30})
            await client.post("/api/reminders", headers=headers(801), json={"value":True})
            self.assertEqual(m.preferences(801), dict(keep_days=30, reminders=True))
            self.assertEqual(m.preferences(802), dict(keep_days=0, reminders=False))
            m.promo_action(77, ["ABC","2","4"])
            for expected in ("+2","уже"):
                result = await client.post("/api/promo", headers=headers(801), json={"code":"abc"})
                self.assertIn(expected, (await result.json())["message"])
            for uid in (801,802):
                m.save_msg(uid, 1, 1, uid, None, m.datetime.utcnow().isoformat(), "test", None, None)
            with tempfile.TemporaryDirectory() as folder, patch.object(m,"DB_PATH",folder+"/test.db"):
                conn = m.sqlite3.connect(m.DB_PATH)
                m.db.backup(conn)
                conn.close()
                data = await (await client.get("/api/insights", headers=headers(801))).json()
                self.assertEqual(len(data["series"]),30)
                self.assertEqual(sum(row["count"] for row in data["series"]),1)
                self.assertEqual([x["days"] for x in data["history"] if x["reason"]=="Промокод"],[2])

    async def test_partner(self):
        admin = SimpleNamespace(from_user=SimpleNamespace(id=77), chat=SimpleNamespace(type="private"),
                                text="/partner add 901", answer=AsyncMock())
        bot = AsyncMock()
        bot.me.return_value = SimpleNamespace(username="Ultra_Modex_bot")
        await m.cmd_partner(admin, bot)
        source = m.partner_stats(901)["source"]
        await m.cmd_partner(admin, bot)
        self.assertEqual(m.partner_stats(901)["source"], source)
        m.track_first_start(901, "/start " + source)
        m.track_first_start(902, "/start " + source)
        m.track_first_start(903, "/start site")
        m.track_first_start(903, "/start " + source)
        await self.pay(902, "trial", "a")
        await self.pay(902, "month", "b")
        await self.pay(902, "month", "b")
        await self.pay(903, "month", "c")
        row = m.partner_stats(901)
        self.assertEqual((row["starts"],row["buyers"],row["stars"],row["hundredths"]), (1,1,88,1760))
        admin.text="/partner off 901"
        await m.cmd_partner(admin, bot)
        self.assertIsNone(m.partner_stats(901))

    async def test_video_delivery(self):
        from aiohttp.test_utils import TestClient, TestServer
        import server

        async with TestClient(TestServer(server.create_app(AsyncMock(), m))) as client:
            page = await client.get("/")
            policy = page.headers["Content-Security-Policy"].split("; ")
            self.assertIn("media-src 'self'", policy)
            self.assertIn("default-src 'none'", policy)
            self.assertIn('src="/welcome.mp4"', await page.text())
            video = await client.get("/welcome.mp4", headers={"Range": "bytes=0-31"})
            self.assertEqual(video.status, 206)
            self.assertEqual(video.content_type, "video/mp4")
            self.assertEqual((await video.read())[4:8], b"ftyp")
            app = await client.get("/app")
            self.assertIn("connect-src 'self'", app.headers["Content-Security-Policy"])
            self.assertNotIn("media-src", app.headers["Content-Security-Policy"])

    async def test_setup_notifications(self):
        uid = 865
        bot = AsyncMock()
        now = int(m.time.time())
        m.track_first_start(uid, "/start")
        self.assertIn("Журнал отключён", m.welcome_caption(uid))
        await m.notify_owner(bot, uid, now+87000)
        bot.send_message.assert_not_awaited()
        m.set_reminders(uid, True)
        for _ in range(2):
            await m.notify_owner(bot, uid, now+87000)
        bot.send_message.assert_awaited_once()
        m.upsert_conn("demo", uid, uid, True)
        self.assertIn("Подключено", m.welcome_caption(uid))
        with m.db:
            m.db.execute("INSERT INTO subscriptions(owner_id,expires_at) VALUES (?,?)",
                         (uid, m.datetime.fromtimestamp(now+610000).isoformat()))
        for _ in range(2):
            await m.notify_owner(bot, uid, now+605000)
        self.assertEqual(bot.send_message.await_count, 2)
        text = bot.send_message.await_args.args[1]
        self.assertIn("За 7 дней", text)
        self.assertIn("Подписка", text)
        m.set_reminders(uid, False)
        await m.notify_owner(bot, uid, now+1300000)
        self.assertEqual(bot.send_message.await_count, 2)

    def test_retention(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(m, "MEDIA_DIR", folder):
            for uid in (801,802):
                file = m.Path(folder) / f"{uid}_12_1_photo.jpg"
                file.touch()
                m.save_msg(uid,12,1,1,None,"2020-01-01",None,"photo",str(file))
            m.save_msg(801,12,2,1,None,m.datetime.now().isoformat(),"new",None,None)
            self.assertEqual(m.purge_batch(801,7), 0)
            with m.db:
                m.db.execute("INSERT INTO journal_preferences(owner_id,keep_days) VALUES(801,7)")
            self.assertEqual(m.purge_batch(801,7), 1)
            self.assertFalse((m.Path(folder)/"801_12_1_photo.jpg").exists())
            self.assertTrue(file.exists())
            self.assertIsNotNone(m.get_msg(802,12,1))
            self.assertIsNotNone(m.get_msg(801,12,2))

    async def test_funnel(self):
        for uid in (77, 800, 801, 801):
            m.track_first_start(uid, "/start")
        m.upsert_conn("new", 801, 801, True)
        bot = AsyncMock()
        await m.show_sub_menu(bot, 801, 801)
        for _ in range(2):
            m.mark_funnel(801, "guide")
            await m.send_invoice_for(bot, 801, 801, "month")
        bot.send_invoice.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            await m.send_invoice_for(bot, 800, 800, "month")
        await self.pay(801, "month", "paid")
        await self.pay(801, "month", "renew")
        self.assertEqual(m.funnel_counts(), dict(starts=2, guide=1, connected=1, offers=1,
                                                invoice=1, buyers=1, paid_invoice=1))
        with m.db:
            m.db.execute("UPDATE acquisition SET started=started-864000 WHERE owner_id=800")
        msg = SimpleNamespace(text="/funnel 7", chat=SimpleNamespace(type="private"),
                              from_user=SimpleNamespace(id=801), answer=AsyncMock())
        await m.cmd_funnel(msg)
        msg.answer.assert_not_awaited()
        msg.from_user.id = 77
        await m.cmd_funnel(msg)
        self.assertIn("Первый запуск — 1", msg.answer.await_args.args[0])
        self.assertIn("Оплатили — 1 (100.0%)", msg.answer.await_args.args[0])

    async def test_rich_start(self):
        import json
        from aiogram.methods import SendRichMessage
        from aiogram.types import RichMessage

        bot = AsyncMock()
        bot.me.return_value = SimpleNamespace(username="Ultra_Modex_bot")
        with patch.object(m, "WEBAPP_URL", "https://example.org"), patch.object(m, "WELCOME_VIDEO_URL", ""):
            await m.send_welcome(bot, 802, "Ultra_Modex_bot")
            method = SendRichMessage(**bot.send_rich_message.await_args.kwargs)
            self.assertIsNone(method.reply_markup)
            files = {}
            async with m.Bot("123456:test") as client:
                body = json.loads(client.session.prepare_value(method.rich_message, bot=client, files=files))
            blocks = body["blocks"]
            self.assertEqual(blocks[0]["type"], "animation")
            self.assertIn(blocks[0]["animation"]["media"].removeprefix("attach://"), files)
            rows = [b["buttons"] for b in blocks if b["type"] == "buttons"]
            self.assertEqual([len(row) for row in rows], [1, 2, 1, 1, 2, 2])
            self.assertEqual(rows[0][0]["style"], "success")
            self.assertEqual(rows[2][0]["web_app"]["url"], "https://example.org/app")
            self.assertEqual([b.get("callback_data") for row in rows for b in row],
                             ["plans", "demo", "setup", None, "sub_menu",
                              "invite", "privacy", "journal", "full_help"])
            blocks[0]["animation"] = dict(file_id="abc", file_unique_id="xyz",
                                          width=1920, height=1080, duration=7)
            msg = SimpleNamespace(rich_message=RichMessage.model_validate(body),
                                  edit_text=AsyncMock(), bot=bot, chat=SimpleNamespace(type="private", id=802))
            cb = SimpleNamespace(from_user=SimpleNamespace(id=802), message=msg,
                                 answer=AsyncMock(), data="setup")
            await m.setup_panel(cb, bot)
            setup = msg.edit_text.await_args.kwargs["rich_message"]
            self.assertEqual(setup.blocks[0].animation.media, "abc")
            self.assertTrue(any(b.copy_text for r in setup.blocks if r.type == "buttons" for b in r.buttons))
            await m.cb_invite(cb, bot)
            self.assertIn(m.invite_payload(802), str(msg.edit_text.await_args))
            await m.home(cb, bot)
            self.assertEqual(msg.edit_text.await_args.kwargs["rich_message"].blocks[-1].buttons[0].callback_data,
                             "journal")
            bot.send_animation.assert_not_awaited()

    async def test_rich_start_fallbacks(self):
        bot = AsyncMock()
        with patch.object(m, "WEBAPP_URL", ""), patch.object(m, "WELCOME_VIDEO_URL", ""), \
             patch.object(m, "WELCOME_VIDEO_PATH", "missing"), patch.object(m, "ensure_card", return_value="card.png"):
            await m.send_welcome(bot, 803, "Ultra_Modex_bot")
            content = bot.send_rich_message.await_args.kwargs["rich_message"]
            self.assertEqual(content.blocks[0].type, "photo")
            self.assertEqual([b.buttons[0].callback_data for b in content.blocks if b.type == "buttons"],
                             ["plans", "demo", "sub_menu", "invite", "journal"])
            bot.send_rich_message.side_effect = m.TelegramNotFound(method=None, message="unknown method")
            await m.send_welcome(bot, 803, "Ultra_Modex_bot")
            bot.send_photo.assert_awaited_once()

    async def test_game_checkout(self):
        uid = 903
        bot = AsyncMock()
        m.track_first_start(uid, "/start ig")
        m.game_start(uid)
        self.assertEqual(m.game_finish(uid, 19)["reward"], "available")
        m.game_start(uid)
        self.assertEqual(m.game_finish(uid, 20)["reward"], "ready")
        self.assertEqual([m.invoice_args(uid, k)["prices"][0].amount for k in m.PLANS],
                         [13, 60, 280, 496])
        await self.pay(uid, "trial", "trial")
        self.assertEqual(m.game_status(uid)["reward"], "ready")
        q = SimpleNamespace(id="A", from_user=SimpleNamespace(id=uid),
                            currency="XTR", telegram_payment_charge_id="game")
        for payload, amount, ok in [("month:903",75,False), ("month:902:game20",60,False),
                                    ("trial:903:game20",13,False), ("month:903:game20",1,False),
                                    ("month:903:game20",60,True)]:
            q.invoice_payload, q.total_amount = payload, amount
            await m.pre_checkout(q, bot)
            self.assertEqual(bot.answer_pre_checkout_query.await_args.kwargs["ok"], ok)
        q.id = "B"
        await m.pre_checkout(q, bot)
        self.assertFalse(bot.answer_pre_checkout_query.await_args.kwargs["ok"])
        msg = SimpleNamespace(from_user=q.from_user, successful_payment=q, answer=AsyncMock())
        await m.on_payment(msg, bot)
        expiry = m.get_sub(uid)["expires_at"]
        await m.on_payment(msg, bot)
        bot.refund_star_payment.assert_not_awaited()
        self.assertEqual(m.get_sub(uid)["expires_at"], expiry)
        self.assertEqual(tuple(m.game_funnel(0)), (1,1,1))
        self.assertEqual(m.acquisition_report()[0]["stars"], 73)
        m.game_start(uid)
        self.assertEqual(m.game_finish(uid, 25)["reward"], "used")
        self.assertEqual(m.invoice_args(uid, "year")["prices"][0].amount, 620)
        await m.pre_checkout(q, bot)
        self.assertFalse(bot.answer_pre_checkout_query.await_args.kwargs["ok"])
        q.telegram_payment_charge_id = "late"
        await m.on_payment(msg, bot)
        bot.refund_star_payment.assert_awaited_once()
        self.assertEqual(m.get_sub(uid)["expires_at"], expiry)

    async def test_game_existing_customer(self):
        await self.pay(806, "month", "earlier")
        for uid, expected in ((806, "ineligible"), (77, "admin")):
            m.game_start(uid)
            self.assertEqual(m.game_finish(uid, 24)["reward"], expected)
            self.assertEqual(m.invoice_args(uid, "month")["prices"][0].amount, 75)
            m.game_start(uid)
            self.assertEqual(m.game_finish(uid, 11)["best"], 24)

    async def test_board(self):
        import server
        from aiohttp.test_utils import TestClient, TestServer

        m.upsert_conn("A", 801, 801, True)
        m.upsert_conn("B", 802, 802, True)
        path = "/api/game/action"
        with patch.object(server, "verify", return_value=801) as user, \
                patch.object(server.CatchRound, "elapsed", return_value=-2000) as elapsed:
            async with TestClient(TestServer(server.create_app(AsyncMock(), m))) as client:
                self.assertEqual((await client.post("/api/game/start", json={"level":"fake"})).status,400)
                game = await (await client.post("/api/game/start", json={})).json()
                token = game["token"]

                async def post(**fields):
                    return await client.post(path, json={"event": dict(token=token, **fields)})

                self.assertEqual((await post(score=100)).status,400)
                self.assertEqual((await post(finish=True)).status,409)
                self.assertFalse((await (await post(hit=0)).json())["accepted"])
                user.return_value = 802
                self.assertEqual((await post(hit=0)).status,409)
                user.return_value = 801
                score = 0
                for i, item in enumerate(game["targets"]):
                    if item["value"] < 0 and i > 2:
                        continue
                    elapsed.return_value = item["at"] + 200
                    score += item["value"]
                    for _ in range(2):
                        self.assertEqual((await (await post(hit=i)).json())["score"],score)
                elapsed.return_value = 20100
                for _ in range(2):
                    result = await (await post(finish=True)).json()
                    self.assertEqual((result["score"], result["reward"]), (25, "ready"))
                self.assertEqual(m.db.execute("SELECT wins FROM game_stats WHERE owner_id=801").fetchone()[0],1)
                self.assertEqual(m.game_status(802)["reward"], "available")

    async def test_level_up(self):
        uid = 812
        bot = AsyncMock()
        m.game_start(uid)
        self.assertFalse(m.game_finish(uid, 23, "hard")["won"])
        self.assertEqual(m.game_finish(uid, 20)["discount"], 20)
        self.assertEqual(m.game_finish(uid, 22, "medium")["discount"], 25)
        old = m.invoice_args(uid, "month")
        self.assertEqual(old["prices"][0].amount, 56)
        self.assertEqual(m.game_finish(uid, 24, "hard")["discount"], 30)
        self.assertEqual(m.game_finish(uid, 26)["discount"], 30)
        self.assertEqual(m.game_finish(uid, 0, "hard")["discount"], 30)
        self.assertEqual([m.invoice_args(uid, k)["prices"][0].amount for k in m.PLANS],
                         [13,52,245,434])
        q = SimpleNamespace(id="C", from_user=SimpleNamespace(id=uid), currency="XTR",
                            telegram_payment_charge_id="higher")
        for payload, amount, ok in [(old["payload"],56,False),("month:812:game35",48,False),
                                    ("month:812:game30",52,True)]:
            q.invoice_payload, q.total_amount = payload, amount
            await m.pre_checkout(q, bot)
            self.assertEqual(bot.answer_pre_checkout_query.await_args.kwargs["ok"], ok)
        await m.on_payment(SimpleNamespace(from_user=q.from_user,successful_payment=q,answer=AsyncMock()),bot)
        self.assertEqual(m.game_status(uid)["reward"], "used")
        self.assertEqual(m.invoice_args(uid, "month")["prices"][0].amount,75)

    def test_existing_game_wins(self):
        m.db.execute("ALTER TABLE game_stats DROP COLUMN discount")
        m.db.execute("INSERT INTO game_stats(owner_id, wins) VALUES(801,1)")
        m.db.commit()
        m.migrate_db()
        m.migrate_db()
        self.assertEqual(m.game_status(801)["discount"],20)

    def voice_reply(self, **fields):
        m.upsert_conn("A", 801, 801, True)
        base = dict(chat=dict(id=90, type="private"), date=int(m.time.time()))
        def sender(uid):
            return dict(id=uid, first_name="Test", is_bot=False)
        original = dict(base, message_id=1, **{"from": sender(2)}, **fields)
        return m.Message.model_validate(dict(
            base, message_id=2, business_connection_id="A", text="ok",
            reply_to_message=original, **{"from": sender(801)}
        ))

    async def test_reply_missing_voice_without_subscription(self):
        bot = AsyncMock()
        msg = self.voice_reply()
        m.save_msg(801, 90, 1, 2, "Bob", "", "", "voice", None)
        await m.on_business_message(msg, bot)
        bot.send_message.assert_awaited_once()
        self.assertIn("Подписка", bot.send_message.call_args.args[1])
        self.assertTrue(bot.send_message.call_args.kwargs["reply_markup"])
        bot.download.assert_not_awaited()

    async def test_voice_retry_and_diagnostics(self):
        bot = AsyncMock()
        msg = self.voice_reply(voice=dict(file_id="v", file_unique_id="u", duration=3))
        await m.on_business_message(msg, bot)
        bot.download.assert_not_awaited()
        self.assertIn("подписка", bot.send_message.call_args.args[1])
        m.activate_sub(801, "manual", 1)
        async def download(file_id, destination):
            m.Path(destination).write_bytes(b"test")
        bot.download.side_effect = download
        bot.send_voice.side_effect = [TimeoutError(), None]
        command = SimpleNamespace(from_user=msg.from_user, answer=AsyncMock())
        with tempfile.TemporaryDirectory() as folder, patch.object(m, "MEDIA_DIR", folder), patch.object(m, "_reply_checks", {}):
            await m.replycheck(command)
            await m.on_business_message(msg, bot)
            self.assertIsNone(m.get_msg(801, 90, 1))
            self.assertFalse(os.listdir(folder))
            await m.replycheck(command)
            self.assertIn("TimeoutError", command.answer.call_args.args[0])
            await m.on_business_message(msg, bot)
            self.assertTrue(os.path.isfile(m.get_msg(801, 90, 1)["file_path"]))
            await m.on_business_message(msg, bot)
            self.assertEqual(bot.send_voice.await_count, 2)
            self.assertFalse(m.PROCESSING_VIEW)

    async def test_empty_reply_and_regular_text(self):
        bot = AsyncMock()
        await m.on_business_message(self.voice_reply(text="test"), bot)
        bot.send_message.assert_not_awaited()
        await m.on_business_message(self.voice_reply(), bot)
        bot.send_message.assert_awaited_once()
        self.assertIn("Подписка не активна", bot.send_message.call_args.args[1])
        bot.download.assert_not_awaited()

    async def test_protected_reply_sources(self):
        for flag, stored, source in (
            (True, False, "Telegram"),
            (False, True, "только база"),
            (True, True, "Telegram и база"),
        ):
            with self.subTest(source=source):
                bot = AsyncMock()
                msg = self.voice_reply(
                    voice=dict(file_id="v", file_unique_id="u", duration=3),
                    has_protected_content=flag,
                )
                if stored:
                    m.save_msg(801, 90, 1, 2, "Bob", "", "", "voice", m.PROTECTED_SENTINEL)
                with patch.object(m, "_reply_checks", {801: ""}):
                    await m.on_business_message(msg, bot)
                    self.assertIn(f"({source})", m._reply_checks[801])
                    self.assertIn("голосовое", m._reply_checks[801])
                bot.send_message.assert_awaited_once()
                self.assertEqual(bot.send_message.call_args.args[0], 801)
                self.assertIn("Покупка не снимет защиту", bot.send_message.call_args.args[1])
                bot.download.assert_not_awaited()

    async def test_protected_photo_subscriber_and_text(self):
        bot = AsyncMock()
        m.activate_sub(801, "manual", 1)
        await m.on_business_message(self.voice_reply(has_protected_content=True, text="ok"), bot)
        bot.send_message.assert_not_awaited()
        msg = self.voice_reply(
            has_protected_content=True,
            photo=[dict(file_id="p", file_unique_id="u", width=5, height=5)],
        )
        await m.on_business_message(msg, bot)
        bot.send_message.assert_awaited_once()
        self.assertNotIn("Подписка", bot.send_message.call_args.args[1])
        bot.download.assert_not_awaited()

    def test_friend_thresholds(self):
        token = m.invite_payload(900)
        for friend in range(1, 26):
            uid = 900 + friend
            m.track_first_start(uid, "/start " + token)
            m.upsert_conn(str(uid), uid, uid, True)
            m.upsert_conn(str(uid), uid, uid, True)
            self.assertEqual(m.theme_allowed(900, "sakura", m.extras(900)["friends"]), friend >= 3)
        expiry = m.get_sub(900)["expires_at"]
        m.backfill_milestones()
        m.backfill_milestones()
        self.assertEqual(m.get_sub(900)["expires_at"], expiry)
        self.assertEqual(tuple(m.invite_stats(900)), (25,25,124))

    async def test_gift(self):
        bot = AsyncMock()
        bot.me.return_value = SimpleNamespace(username="Ultra_Modex_bot")
        payment = SimpleNamespace(invoice_payload="gift:801:month", currency="XTR",
                                  total_amount=75, telegram_payment_charge_id="purchase1")
        msg = SimpleNamespace(from_user=SimpleNamespace(id=801), successful_payment=payment, answer=AsyncMock())
        self.assertIsNone(m.gift_plan(payment, 802))
        payment.total_amount = 1
        self.assertIsNone(m.gift_plan(payment, 801))
        payment.total_amount = 75
        await m.on_payment(msg, bot)
        await m.on_payment(msg, bot)
        self.assertIsNone(m.get_sub(801))
        rows = m.db.execute("SELECT code FROM gifts").fetchall()
        self.assertEqual(len(rows), 1)
        code = rows[0][0]
        self.assertIn(code, msg.answer.call_args.args[0])
        self.assertIsNone(m.redeem_gift(801, code))
        old = m.activate_sub(802, "month", 30)
        exp = m.redeem_gift(802, code)
        self.assertEqual(exp, old.replace(microsecond=0) + m.timedelta(days=30))
        self.assertIsNone(m.redeem_gift(803, code))
        self.assertIsNone(m.redeem_gift(802, code))

    async def test_gift_checkout_link_and_confirmation(self):
        bot = AsyncMock()
        bot.me.return_value = SimpleNamespace(username="Ultra_Modex_bot")
        buyer = SimpleNamespace(id=801)
        q = SimpleNamespace(id="checkout", from_user=buyer, invoice_payload="gift:801:half",
                            currency="XTR", total_amount=m.PLANS["half"][2],
                            telegram_payment_charge_id="charge2")
        await m.pre_checkout(q, bot)
        self.assertTrue(bot.answer_pre_checkout_query.call_args.kwargs["ok"])
        msg = SimpleNamespace(from_user=buyer, successful_payment=q, answer=AsyncMock())
        await m.on_payment(msg, bot)
        await m.list_gifts(msg, bot)
        payload = msg.answer.call_args.args[0].split("?start=")[1]
        friend = SimpleNamespace(id=803)
        received = SimpleNamespace(chat=SimpleNamespace(type="private", id=803), from_user=friend,
                                  bot=bot, rich_message=None, reply_markup=None, text="/start " + payload,
                                  animation=None, photo=None, video=None, document=None,
                                  answer=AsyncMock(), edit_text=AsyncMock())
        await m.cmd_start(received, bot)
        self.assertIsNone(m.get_sub(803))
        content = bot.send_rich_message.await_args.kwargs["rich_message"]
        button = next(b.buttons[0] for b in content.blocks if b.type == "buttons")
        cb = SimpleNamespace(from_user=friend, data=button.callback_data, message=received, answer=AsyncMock())
        await m.claim_gift(cb)
        self.assertTrue(m.has_active_sub(803))
        await m.list_gifts(msg, bot)
        self.assertNotIn(payload, msg.answer.call_args.args[0])
