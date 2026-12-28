"""H1 panel integration. The SQLite entitlement survives restarts and API outages."""
import asyncio
from datetime import datetime, timedelta, timezone
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
import logging
import os
import time
import uuid
from urllib.parse import urlsplit

import aiohttp
from aiogram.types import LabeledPrice

URL = os.getenv("VPN_API_URL", "").strip().rstrip("/")
TOKEN = os.getenv("VPN_API_TOKEN", "").strip()
ENABLED = bool(URL.startswith("https://") and TOKEN)
PRODUCTS = {"vpn": "VPN", "premium": "Premium"}
PRICES = {
    "vpn": {"trial": 19, "month": 99, "half": 449, "year": 799},
    "premium": {"trial": 25, "month": 139, "half": 649, "year": 1149},
}
log = logging.getLogger(__name__)


def migrate(db):
    db.execute("""CREATE TABLE IF NOT EXISTS vpn_metrics(
        id INTEGER PRIMARY KEY CHECK(id=1), since INTEGER NOT NULL,
        referral_days INTEGER NOT NULL DEFAULT 0)""")
    db.execute("INSERT OR IGNORE INTO vpn_metrics(id,since) VALUES(1,?)", (int(time.time()),))
    db.execute("CREATE TABLE IF NOT EXISTS vpn_opens(uid INTEGER PRIMARY KEY)")
    db.execute("CREATE TABLE IF NOT EXISTS vpn_trials(uid INTEGER PRIMARY KEY, started INTEGER NOT NULL)")
    db.execute("""CREATE TABLE IF NOT EXISTS vpn_notices(
        uid INTEGER PRIMARY KEY, expires INTEGER NOT NULL, stage INTEGER NOT NULL,
        retry INTEGER NOT NULL)""")
    db.execute("CREATE TABLE IF NOT EXISTS vpn_unused_trial(uid INTEGER PRIMARY KEY)")
    db.execute("""CREATE TABLE IF NOT EXISTS vpn_access(
        uid INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, expires INTEGER NOT NULL,
        synced INTEGER DEFAULT 0, retry INTEGER DEFAULT 0)""")
    db.execute("""CREATE TABLE IF NOT EXISTS vpn_reservations(
        uid INTEGER PRIMARY KEY, qid TEXT NOT NULL, until_ts INTEGER NOT NULL)""")


def access(core, uid):
    return core.db.execute("SELECT * FROM vpn_access WHERE uid=?", (uid,)).fetchone()


def enabled_for(core, uid):
    return ENABLED and (access(core, uid) is not None or core.db.execute(
        "SELECT 1 FROM acquisition WHERE owner_id=?", (uid,)).fetchone() is not None)


def referral_bonus(core, uid):
    # Existing access records already consumed their trial or came from a purchase.
    if access(core, uid) is None and not paid_before(core, uid):
        core.db.execute("INSERT OR IGNORE INTO vpn_unused_trial VALUES(?)", (uid,))
    extend(core, uid, 2)
    core.db.execute("UPDATE vpn_metrics SET referral_days=referral_days+2 WHERE id=1")


def claim_free(core, uid):
    if not ENABLED or uid == core.ADMIN_ID or paid_before(core, uid):
        return False
    with core.db:
        if core.db.execute("DELETE FROM vpn_unused_trial WHERE uid=?", (uid,)).rowcount:
            extend(core, uid, 3)
        elif not core.db.execute("""
            INSERT INTO vpn_access(uid,name,expires) VALUES(?,?,?)
            ON CONFLICT(uid) DO NOTHING""",
            (uid, "um"+uuid.uuid4().hex[:16], int(time.time())+72*3600)).rowcount:
            return False
        core.db.execute("INSERT INTO vpn_trials VALUES(?,?)", (uid, int(time.time())))
        return True


def paid_before(core, uid):
    # A free activation must not consume the existing paid 7-day offer.
    return core.db.execute("""
        SELECT 1 FROM charges WHERE owner_id=?
        AND (plan GLOB 'vpn_*' OR plan GLOB 'premium_*') LIMIT 1""",
        (uid,)).fetchone() is not None


def status(core, uid):
    if not ENABLED:
        return None
    row = access(core, uid)
    end = row["expires"] if row else 0
    active = end > time.time()
    paid = paid_before(core, uid)
    offers = []
    if uid != core.ADMIN_ID:
        for product, prices in PRICES.items():
            for term, price in prices.items():
                if term == "trial" and paid:
                    continue
                offers.append(dict(id=product+"_"+term, product=product,
                                   days=core.PLANS[term][1], price=price))
    return dict(active=active, expires=end, pending=active and row["synced"] != end,
                free_available=not paid and uid != core.ADMIN_ID and (
                    row is None or core.db.execute(
                        "SELECT 1 FROM vpn_unused_trial WHERE uid=?", (uid,)).fetchone() is not None),
                offers=offers, admin=uid == core.ADMIN_ID)


def parse(plan):
    product, _, term = plan.partition("_")
    return (product, term) if term in PRICES.get(product, {}) else None


def available(core, uid, plan):
    pair = parse(plan)
    return bool(ENABLED and pair and uid != core.ADMIN_ID and
                (pair[1] != "trial" or not paid_before(core, uid)))


def invoice(core, uid, plan):
    product, term = parse(plan)
    title = PRODUCTS[product]
    desc = "VPN + Standard" if product == "premium" else "Только VPN"
    return dict(title="Ultra Modex · "+title,
                description=f"{desc} · {core.PLANS[term][1]} дн. · до 3 устройств VPN. Без автопродления.",
                currency="XTR", provider_token="", payload=f"{plan}:{uid}",
                prices=[LabeledPrice(label=title, amount=PRICES[product][term])])


def verify(payment, uid):
    plan = payment.invoice_payload.partition(":")[0]
    pair = parse(plan)
    if (pair and payment.invoice_payload == f"{plan}:{uid}" and payment.currency == "XTR"
            and payment.total_amount == PRICES[pair[0]][pair[1]]):
        return plan


def checkout(core, uid, q):
    plan = verify(q, uid)
    if not plan or not available(core, uid, plan):
        return False
    if not plan.endswith("_trial"):
        return True
    now = int(time.time())
    with core.db:
        return bool(core.db.execute("""INSERT INTO vpn_reservations VALUES(?,?,?)
            ON CONFLICT(uid) DO UPDATE SET qid=excluded.qid,until_ts=excluded.until_ts
            WHERE until_ts<=? OR qid=excluded.qid""", (uid, q.id, now+300, now)).rowcount)


def extend(core, uid, days):
    row = access(core, uid)
    end = max(int(time.time()), row["expires"] if row else 0) + days*86400
    core.db.execute("""INSERT INTO vpn_access(uid,name,expires) VALUES(?,?,?)
        ON CONFLICT(uid) DO UPDATE SET expires=excluded.expires,retry=CASE WHEN synced=expires THEN 0 ELSE retry END""",
        (uid, "um"+uuid.uuid4().hex[:16], end))
    return end


def record(core, uid, payment):
    plan = verify(payment, uid)
    if not plan:
        return "invalid"
    product, term = parse(plan)
    charge = payment.telegram_payment_charge_id
    with core.db:
        if not core.db.execute("""INSERT INTO charges VALUES(?,?,?,?,?)
                ON CONFLICT(charge_id) DO NOTHING""",
                (charge, uid, plan, payment.total_amount, int(time.time()))).rowcount:
            return "duplicate"
        if term == "trial" and core.db.execute("""
                SELECT 1 FROM charges WHERE owner_id=? AND charge_id<>?
                AND (plan GLOB 'vpn_*' OR plan GLOB 'premium_*') LIMIT 1""",
                (uid, charge)).fetchone():
            core.db.execute("DELETE FROM charges WHERE charge_id=?", (charge,))
            return "refund"
        days = core.PLANS[term][1]
        extend(core, uid, days)
        if product == "premium":
            core.activate_sub(uid, term, days, term == "trial", commit=False)
        core.reward_inviter(uid, term, charge)
        core.db.execute("DELETE FROM vpn_reservations WHERE uid=?", (uid,))
    return "paid"


class PanelError(Exception):
    pass


async def request(session, method, path, body=None):
    async with session.request(method, URL+path, json=body, allow_redirects=False,
                               headers={"Authorization": "Bearer "+TOKEN}) as response:
        if method == "GET" and response.status == 404:
            return None
        if not 200 <= response.status < 300:
            raise PanelError(response.status)
        data = await response.json(content_type=None)
        if not isinstance(data, dict) or data.get("ok") is False:
            raise PanelError("response")
        return data.get("client", data)


async def client(row, write=False):
    path = "/clients/"+row["name"]
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=4)) as session:
        data = await request(session, "GET", path)
        if write:
            fields = dict(expires_at=row["expires"], device_limit=3)
            if data is None:
                await request(session, "POST", "/create", dict(fields, name=row["name"]))
            else:
                await request(session, "PATCH", path, fields)
            data = await request(session, "GET", path)
        if not isinstance(data, dict):
            raise PanelError("missing")
        link = data.get("subscription_url") or data.get("sub_url")
        if not isinstance(link, str) or not link.startswith("https://") or not urlsplit(link).hostname:
            raise PanelError("link")
        if write and (int(data.get("expires_at", 0)) != row["expires"]
                      or int(data.get("device_limit", 0)) != 3):
            raise PanelError("limits")
        return dict(link=link, devices=data.get("devices_count"), gb=data.get("traffic_used_gb"))


async def sync(core, uid):
    now = int(time.time())
    with core.db:
        if not core.db.execute("""UPDATE vpn_access SET retry=? WHERE uid=? AND
                retry<=? AND expires>? AND synced!=expires""", (now+60, uid, now, now)).rowcount:
            return False
        row = access(core, uid)
    try:
        await client(row, True)
    except Exception as exc:
        log.warning("H1 sync failed: %s", type(exc).__name__)
        return False
    with core.db:
        return bool(core.db.execute("""UPDATE vpn_access SET synced=expires,retry=0
            WHERE uid=? AND expires=?""", (uid, row["expires"])).rowcount)


async def worker(core, bot):
    while True:
        try:
            if ENABLED:
                now = int(time.time())
                rows = core.db.execute("""SELECT uid FROM vpn_access WHERE expires>?
                    AND synced!=expires AND retry<=? ORDER BY retry LIMIT 20""", (now, now)).fetchall()
                for (uid,) in rows:
                    if await sync(core, uid):
                        try:
                            await bot.send_message(uid, "🌐 VPN готов. Получить ссылку — /vpn")
                        except Exception as exc:
                            log.warning("VPN notice: %s", type(exc).__name__)
        except Exception as exc:
            log.error("VPN worker: %s", type(exc).__name__)
        await asyncio.sleep(10)


async def details(core, uid):
    if not ENABLED:
        raise PanelError("disabled")
    if uid == core.ADMIN_ID:
        with core.db:
            row = access(core, uid)
            if not row or row["expires"] < time.time()+86400:
                extend(core, uid, 365)
        await sync(core, uid)
    row = access(core, uid)
    if not row or row["expires"] <= time.time() or row["synced"] != row["expires"]:
        raise PanelError("pending")
    return await client(row)


MSK = timezone(timedelta(hours=3))


def track_open(core, uid):
    if not ENABLED or uid == core.ADMIN_ID:
        return
    with core.db:
        core.db.execute("INSERT OR IGNORE INTO vpn_opens VALUES(?)", (uid,))


def statistics(core):
    now = int(time.time())
    today = datetime.fromtimestamp(now, MSK)
    start = int(today.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp())
    db = core.db
    since, days = db.execute("SELECT since,referral_days FROM vpn_metrics").fetchone()
    opened, invited = db.execute("""SELECT count(*), count(r.invitee)
        FROM vpn_opens o LEFT JOIN referrals r ON r.invitee=o.uid
        WHERE o.uid!=?""", (core.ADMIN_ID,)).fetchone()
    buyers = db.execute("""SELECT count(DISTINCT owner_id) FROM charges
        WHERE owner_id!=? AND (plan GLOB 'vpn_*' OR plan GLOB 'premium_*')""",
        (core.ADMIN_ID,)).fetchone()[0]
    referrals = db.execute("SELECT count(*) FROM referrals WHERE invitee!=?",
                           (core.ADMIN_ID,)).fetchone()[0]
    active, pending = db.execute("""SELECT count(*), coalesce(sum(synced!=expires),0)
        FROM vpn_access WHERE expires>? AND uid!=?""", (now, core.ADMIN_ID)).fetchone()
    trials, converted = db.execute("""SELECT count(*),coalesce(sum(EXISTS(
        SELECT 1 FROM charges c WHERE c.owner_id=t.uid AND c.paid_at>=t.started
        AND (c.plan GLOB 'vpn_*' OR c.plan GLOB 'premium_*'))),0) FROM vpn_trials t""").fetchone()
    stars = dict(db.execute("""SELECT substr(plan,1,instr(plan,'_')-1),sum(stars)
        FROM charges WHERE paid_at BETWEEN ? AND ? AND
        (plan GLOB 'vpn_*' OR plan GLOB 'premium_*') GROUP BY 1""", (start, now)))
    rate = f"{converted/trials:.1%}" if trials else "нет данных"
    return (
        f"🌐 VPN · {today:%d.%m.%Y %H:%M} МСК\n"
        f"Открыли раздел VPN с обновления — {opened} (по приглашению — {invited})\n"
        f"Всего пришли в бот по приглашению — {referrals}\n"
        f"Покупатели VPN или Premium за всё время — {buyers}\n\n"
        f"Действующих доступов, включая бонусы и пробные — {active}\n"
        f"Из них ожидают синхронизации — {pending}\n\n"
        f"С {datetime.fromtimestamp(since, MSK):%d.%m.%Y %H:%M} МСК\n"
        f"Активировали бесплатные 72 часа — {trials}\n"
        f"Затем купили VPN или Premium — {converted} ({rate})\n"
        f"Выдано дней VPN за друзей — {days}\n\n"
        f"За {today:%m.%Y} до вычетов — {sum(stars.values())} ⭐\n"
        f"VPN — {stars.get('vpn',0)} ⭐ · Premium целиком — {stars.get('premium',0)} ⭐"
    )


async def send_notices(core, bot):
    db = core.db
    now = int(time.time())
    # Only the most recent stage is relevant after downtime.
    rows = db.execute("""WITH due AS (
        SELECT uid,expires,CASE WHEN expires<=? THEN 3 WHEN expires<=? THEN 2 ELSE 1 END stage
        FROM vpn_access WHERE uid!=? AND expires BETWEEN ? AND ?)
        SELECT d.* FROM due d LEFT JOIN vpn_notices n USING(uid)
        WHERE n.uid IS NULL OR n.expires!=d.expires OR n.stage<d.stage
        OR (n.retry>0 AND n.retry<=?)
        ORDER BY d.expires LIMIT 40""",
        (now, now+10800, core.ADMIN_ID, now-86400, now+86400, now)).fetchall()
    for uid, end, stage in rows:
        current = access(core, uid)
        if not current or current["expires"] != end:
            continue
        stamp = datetime.fromtimestamp(end, MSK).strftime("%d.%m %H:%M")
        text = (f"🌐 Срок VPN истёк {stamp} МСК." if stage == 3 else
                f"🌐 До окончания VPN осталось не больше {24 if stage == 1 else 3} ч. Доступ до {stamp} МСК.")
        buttons = [core.nav("Продлить VPN", "vpn_menu"),
                   core.nav("Пригласить друга · +2 дня VPN", "invite")]
        retry = 0
        pause = 0
        try:
            await bot.send_message(uid, text + "\nЗа первое подключение друга к Telegram Business по твоему приглашению получишь 2 дня VPN.",
                                   reply_markup=core.InlineKeyboardMarkup(inline_keyboard=buttons))
        except TelegramForbiddenError:
            pass
        except TelegramRetryAfter as exc:
            pause = exc.retry_after
            retry = int(time.time()) + pause
        except Exception as exc:
            log.warning("VPN reminder: %s", type(exc).__name__)
            retry = int(time.time()) + 600
        with db:
            db.execute("INSERT OR REPLACE INTO vpn_notices VALUES(?,?,?,?)", (uid, end, stage, retry))
        if pause:
            await asyncio.sleep(pause)
            return
        await asyncio.sleep(0.1)


async def notice_worker(core, bot):
    while True:
        try:
            if ENABLED:
                await send_notices(core, bot)
        except Exception:
            log.exception("VPN reminders failed")
        await asyncio.sleep(60)
