"""Private menu navigation through aiogram, with only Telegram transport mocked."""
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.methods import EditMessageText, SendRichMessage
from aiogram.types import Update

from test_growth import Growth as _Base, m

setup = _Base.setUp
del _Base


def actions(body):
    return [b.get("callback_data") for row in body["blocks"] if row["type"] == "buttons"
            for b in row["buttons"]]


class Navigation(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        setup(self)
        self.enterContext(patch.object(m, "WEBAPP_URL", "https://example.org"))
        self.enterContext(patch.object(m, "WELCOME_VIDEO_URL", ""))
        self.enterContext(patch.object(m.vpn, "ENABLED", True))
        self.bot = m.Bot("123456:test")
        self.addAsyncCleanup(self.bot.session.close)
        self.enterContext(patch.object(self.bot, "me", AsyncMock(
            return_value=SimpleNamespace(username="Ultra_Modex_bot"))))
        self.transport = self.enterContext(patch.object(m.Bot, "__call__", AsyncMock(return_value=True)))
        self.user = {"id": 810, "first_name": "Test", "is_bot": False}

    async def dispatch(self, command, *, previous=None, legacy=False):
        msg = dict(message_id=55, date=1800000000, chat=dict(id=810, type="private"),
                   from_user=self.user)
        if previous or legacy:
            if previous:
                msg["rich_message"] = previous
            else:
                msg["text"] = "Меню"
                msg["reply_markup"] = dict(inline_keyboard=[[dict(text="Меню", callback_data="home")]])
            update = dict(callback_query=dict(id="id", data=command, from_user=self.user,
                                              chat_instance="local", message=msg))
        else:
            update = dict(message=dict(msg, text=command))
        self.transport.reset_mock()
        await m.dp.feed_update(self.bot, Update(update_id=1, **update))
        requests = [c.args[0] for c in self.transport.await_args_list
                    if c.args[0].__api_method__ != "answerCallbackQuery"]
        self.assertEqual(len(requests), 1)
        return requests[0]

    def body(self, method, editing=False):
        self.assertIsInstance(method, EditMessageText if editing else SendRichMessage)
        self.assertIsNone(method.reply_markup)
        self.assertIsNotNone(method.rich_message)
        if editing:
            self.assertEqual(method.message_id, 55)
        data = json.loads(self.bot.session.prepare_value(method.rich_message, bot=self.bot, files={}))
        self.assertTrue(actions(data))
        first = data["blocks"][0]
        self.assertEqual(first["type"], "animation")
        first["animation"] = dict(file_id="intro", file_unique_id="u", width=640, height=360, duration=7)
        return data

    async def test_menu_and_button_match_start_without_retracking(self):
        command = self.body(await self.dispatch("/menu"))
        self.assertFalse(m.db.execute("SELECT 1 FROM acquisition WHERE owner_id=810").fetchone())
        start = self.body(await self.dispatch("/start ig"))
        self.assertEqual(command, start)
        self.assertEqual(self.body(await self.dispatch("Меню")), start)
        self.assertEqual(m.db.execute("SELECT source FROM acquisition WHERE owner_id=810").fetchone()[0], "ig")

    async def test_commands_use_embedded_navigation(self):
        for command, action in [("/plans", "newplan:fun"), ("/privacy", "retain:30"),
                                ("/invite", "home"), ("/subscribe", "buy_month"),
                                ("/vpn", "vpn_free"), ("/help", "demo"),
                                ("/paysupport", "home"), ("/start site_demo", "demo_edit"),
                                ("/start site_plans", "newplan:fun"), ("/start plan_invalid", "plans")]:
            with self.subTest(command=command):
                buttons = actions(self.body(await self.dispatch(command)))
                self.assertIn(action, buttons)
                self.assertIn("home", buttons)

    async def test_rich_round_trip_no_extra_messages(self):
        initial = self.body(await self.dispatch("/start"))
        current = initial
        for key in ("plans", "home", "demo", "demo_edit", "home", "journal", "menu_status",
                    "journal", "home", "privacy", "retain:7", "privacy", "home", "full_help",
                    "home", "invite", "home", "sub_menu", "promo_help", "sub_menu", "vpn_menu", "home"):
            with self.subTest(key=key):
                self.assertIn(key, actions(current))
                edit = await self.dispatch(key, previous=current)
                self.assertEqual(edit.rich_message.blocks[0].animation.media, "intro")
                current = self.body(edit, editing=True)
                if key == "home":
                    self.assertEqual(initial, current)
        self.assertEqual(m.preferences(810)["keep_days"], 0)

    async def test_old_text_menu_upgrades_in_place(self):
        for key in ("home", "plans", "journal"):
            with self.subTest(key=key):
                self.body(await self.dispatch(key, legacy=True), editing=True)

    async def test_connected_menu_and_settings(self):
        conn = SimpleNamespace(id="new", user=SimpleNamespace(id=810), is_enabled=True)
        await m.on_connection(conn, self.bot)
        notice = self.body(self.transport.await_args.args[0])
        self.assertIn("home", actions(notice))
        menu = self.body(await self.dispatch("home", previous=notice), editing=True)
        self.assertEqual(menu, self.body(await self.dispatch("/menu")))
        self.assertIn("menu_last", actions(menu))
        self.assertNotIn("setup", actions(menu))
        current = menu
        for key in ("journal", "toggle_log_own", "reminders", "journal", "menu_clear", "journal",
                    "menu_last", "home"):
            self.assertIn(key, actions(current))
            current = self.body(await self.dispatch(key, previous=current), editing=True)
            self.assertLessEqual(actions(current).count("home"), 1)
        self.assertEqual(menu, current)

    async def test_welcome_cache_recovers_from_expired_id(self):
        with patch.object(m, "_welcome_video_ids", {}):
            intro = self.body(await self.dispatch("/start"))
            self.transport.return_value = m.Message.model_validate(dict(
                message_id=57, chat=dict(id=810, type="private"), date=1800000000, rich_message=intro))
            await self.dispatch("/menu")
            cached = await self.dispatch("/plans")
            self.assertEqual(cached.rich_message.blocks[0].animation.media, "intro")
            self.transport.reset_mock()
            self.transport.side_effect = [
                m.TelegramBadRequest(method=None, message="wrong file identifier"), True]
            await m.send_welcome(self.bot, 810, "Ultra_Modex_bot")
            self.assertEqual(self.transport.await_count, 2)
            fresh = self.transport.await_args.args[0].rich_message.blocks[0]
            self.assertIsInstance(fresh.animation.media, m.FSInputFile)
            self.assertNotIn(self.bot.id, m._welcome_video_ids)

    async def test_repeat_and_uneditable(self):
        msg = m.Message.model_validate(dict(message_id=55, date=1800000000, text="Меню",
                                             chat=dict(id=810, type="private"))).as_(self.bot)
        cb = SimpleNamespace(message=msg)
        self.transport.side_effect = m.TelegramBadRequest(method=None, message="message is not modified")
        await m.panel(cb, "Тест")
        self.assertEqual(self.transport.await_count, 1)
        self.transport.reset_mock()
        self.transport.side_effect = [
            m.TelegramBadRequest(method=None, message="message can't be edited"), True]
        await m.panel(cb, "Тест")
        self.assertEqual(self.transport.await_count, 2)
        self.assertEqual(actions(self.body(self.transport.await_args.args[0])), ["home"])

    async def test_banner_failure_keeps_buttons(self):
        self.transport.side_effect = [
            m.TelegramBadRequest(method=None, message="can't parse media"), True]
        with patch.object(m, "ensure_card", return_value=None):
            await m.send_welcome(self.bot, 810, "Ultra_Modex_bot")
        sent = self.transport.await_args.args[0]
        self.assertIsInstance(sent, SendRichMessage)
        self.assertIsNone(sent.reply_markup)
        self.assertEqual(sent.rich_message, m.rich_home(810))

    async def test_home_when_vpn_off(self):
        with patch.object(m.vpn, "ENABLED", False):
            self.assertEqual(actions(self.body(await self.dispatch("/vpn"))), ["home"])
            self.assertNotIn("vpn_menu", actions(self.body(await self.dispatch("/menu"))))
