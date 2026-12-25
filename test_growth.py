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
