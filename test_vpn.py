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
