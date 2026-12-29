"""HTTP routes share the bot's event loop. Never expose the data directory."""

import asyncio
import vpn
import friends
import hashlib
import hmac
import json
import math
import secrets
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qsl

from aiogram.exceptions import TelegramAPIError
from aiohttp import web


def verify(raw: str, token: str) -> int:
    try:
        pairs = parse_qsl(
            raw,
            strict_parsing=True,
            keep_blank_values=True,
            max_num_fields=40,
            errors="strict",
        )
        data = dict(pairs)
        if not token or len(data) != len(pairs):
            raise ValueError
        signature = data.pop("hash")
        check = "\n".join(f"{key}={data[key]}" for key in sorted(data))
        secret = hmac.digest(b"WebAppData", token.encode(), hashlib.sha256)
        expected = hmac.digest(secret, check.encode(), hashlib.sha256).hex()
        if not hmac.compare_digest(expected, signature):
            raise ValueError
        if not -30 <= time.time() - int(data["auth_date"]) <= 3600:
            raise ValueError
        uid = json.loads(data["user"])["id"]
        if type(uid) is not int or not 0 < uid < 2**63:
            raise ValueError
        return uid
    except (KeyError, ValueError, TypeError, RecursionError):
        raise web.HTTPUnauthorized(
            text="Откройте приложение заново в Telegram."
        ) from None


def counts(path, uid):
    con = sqlite3.connect(path, timeout=3)
    try:
        con.execute("PRAGMA query_only=ON")
        row = con.execute(
            """SELECT count(*),count(*) FILTER(WHERE deleted=1),
            count(*) FILTER(WHERE media_type IS NOT NULL AND (file_path IS NULL OR file_path=''))
            FROM messages WHERE owner_id=?""",
            (uid,),
        ).fetchone()
        return dict(zip(("total", "deleted", "view_once"), row))
    finally:
        con.close()


def activity(path, uid):
    con = sqlite3.connect(path, timeout=3)
    try:
        rows = con.execute("""WITH RECURSIVE dates(day) AS (
            SELECT date('now','-29 days') UNION ALL SELECT date(day,'+1 day') FROM dates WHERE day<date('now')
        ), totals AS (SELECT date(date) AS day, count(*) AS n FROM messages
            WHERE owner_id=? AND date(date)>=date('now','-29 days') GROUP BY date(date))
        SELECT dates.day,coalesce(totals.n,0) FROM dates LEFT JOIN totals USING(day) ORDER BY dates.day""", (uid,))
        return [dict(day=d, count=n) for d,n in rows]
    finally:
        con.close()


ROUND_MS = 20_000
COUNTDOWN_MS = 2000
GRACE_MS = 600


class CatchRound:
    """One live board per authenticated account in the bot's aiohttp process."""

    def __init__(self, now, level, rules):
        self.level = level
        self.token = secrets.token_urlsafe(18)
        self.start = now + COUNTDOWN_MS / 1000
        self.targets = []
        self.hits = set()
        self.score = 0
        self.result = None
        self.last_hit = -1000
        rng = secrets.SystemRandom()
        # Every board has 26 green and 13 red bubbles, without overlapping cells.
        for group in range(13):
            colors = [1, 1, -1]
            rng.shuffle(colors)
            for value in colors:
                i = len(self.targets)
                occupied = {b["cell"] for b in self.targets[-4:]}
                cell = rng.choice([n for n in range(12) if n not in occupied])
                self.targets.append(dict(cell=cell, at=i*480, until=i*480+rules["lifetime"], value=value))

    def elapsed(self):
        return round((time.monotonic() - self.start) * 1000)

    def hit(self, index):
        if type(index) is not int or not 0 <= index < len(self.targets):
            raise web.HTTPBadRequest()
        now = self.elapsed()
        item = self.targets[index]
        if index in self.hits:
            return True
        if (self.result or now - self.last_hit < 70
                or not item["at"] <= now <= item["until"] + GRACE_MS):
            return False
        self.hits.add(index)
        self.last_hit = now
        self.score += item["value"]
        return True


def create_app(bot, core):
    html = Path(__file__).with_name("mini_app.html").read_text(encoding="utf-8")
    secret = core.BOT_TOKEN
    limit = asyncio.Semaphore(4)
    key_type = getattr(web, "RequestKey", str)
    uid_key = key_type("uid")
    conn_key = key_type("connections")

    @web.middleware
    async def guard(request, handler):
        if request.path.startswith("/api/"):
            uid = verify(request.headers.get("X-Telegram-Init-Data", ""), secret)
            conn = core.db.execute(
                "SELECT count(*),count(*) FILTER(WHERE enabled=1) FROM connections WHERE owner_id=?",
                (uid,),
            ).fetchone()
            vpn_route = request.path in ("/api/vpn", "/api/vpn_free", "/api/vpn_link", "/api/vpn_invoice")
            public_tools = request.path in ("/api/plans", "/api/demo")
            if not public_tools and uid != core.ADMIN_ID and not conn[0] and not core.get_sub(uid) and not (
                vpn_route and vpn.enabled_for(core, uid)
            ):
                raise web.HTTPForbidden(
                    text="Подключите бота через «Автоматизацию чатов» или оформите подписку в /subscribe."
                )
            if request.path == "/api/plans":
                core.record_day(uid)
            request[uid_key] = uid
            request[conn_key] = conn
        return await handler(request)

    async def headers(request, response):
        policy = "default-src 'none'; base-uri 'none'; form-action 'none'"
        if request.path == "/":
            policy += "; media-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'"
        elif request.path == "/app":
            policy += "; script-src 'unsafe-inline' https://telegram.org; style-src 'unsafe-inline'; connect-src 'self'"
        response.headers.update(
            {
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": policy,
            }
        )

    async def page(request):
        return web.Response(text=html, content_type="text/html")

    async def landing(request):
        return web.FileResponse(Path(__file__).with_name("landing.html"))

    async def demo_video(request):
        return web.FileResponse(Path(__file__).with_name("welcome.mp4"))

    async def vpn_free(request):
        if await field(request, "activate") is not True:
            raise web.HTTPBadRequest()
        return web.json_response({"granted": vpn.claim_free(core, request[uid_key])})

    async def vpn_info(request):
        info = vpn.status(core, request[uid_key])
        if info and request.query.get("opened") == "1":
            vpn.track_open(core, request[uid_key])
        return web.json_response(info)

    async def vpn_link(request):
        try:
            info = await vpn.details(core, request[uid_key])
        except Exception:
            raise web.HTTPConflict(text="Доступ пока не готов. Проверьте /vpn через минуту.") from None
        return web.json_response(info)

    async def vpn_invoice(request):
        uid = request[uid_key]
        plan = await field(request, "plan")
        if not isinstance(plan, str) or not vpn.available(core, uid, plan):
            raise web.HTTPConflict(text="Обновите список тарифов.")
        link = await bot.create_invoice_link(**vpn.invoice(core, uid, plan))
        core.mark_funnel(uid, "invoice")
        return web.json_response({"invoice_link": link})

    async def me(request):
        uid = request[uid_key]
        async with limit:
            stats = await asyncio.to_thread(counts, core.DB_PATH, uid)
        admin = uid == core.ADMIN_ID
        row = core.get_sub(uid)
        plan = "admin" if admin else row["plan"] if row else None
        active = core.has_active_sub(uid)
        exp = None
        if row and row["expires_at"] and not admin:
            try:
                exp = datetime.fromisoformat(row["expires_at"]).astimezone()
            except ValueError:
                pass
        days = max(0, math.ceil((exp.timestamp() - time.time()) / 86400)) if exp else 0
        game = core.game_status(uid)
        plans = [
            dict(id=k, label=v[0], days=v[1], price=core.plan_price(k, game), regular=v[2])
            for k, v in core.PLANS.items()
            if core.can_buy(uid, k)
        ]
        name = {"admin": "Админ-доступ", "manual": "Вручную", "bonus": "За приглашение", "gift": "Подарочная"}.get(
            plan, core.PLANS.get(plan, ("Без тарифа",))[0]
        )
        return web.json_response(
            dict(
                extras=core.extras(uid), active=active,
                bonus_days=core.CONNECTION_BONUS_DAYS,
                plan=plan,
                label=name,
                expires_at=exp.isoformat() if exp else None,
                days_left=days,
                period=core.PLANS[plan][1] if plan in core.PLANS else None,
                trial_available=core.is_trial_available(uid),
                plans=plans, game=game,
                stats=stats,
                active_connections=request[conn_key][1],
                can_toggle=bool(request[conn_key][0]),
                log_own=core.get_log_own(uid),
            )
        )

    async def growth(request):
        uid = request[uid_key]
        try:
            username = (await bot.me()).username
        except (TelegramAPIError, TimeoutError):
            raise web.HTTPServiceUnavailable() from None
        prefix = f"https://t.me/{username}?start="
        if uid == core.ADMIN_ID:
            sources = [
                dict(label=label, url=prefix + key)
                for key, label in core.SOURCES.items() if key != "direct"
            ]
            partners = core.partner_labels()
            sources.extend(dict(label=label, url=prefix + key)
                           for key, label in core.partner_labels(active_only=True).items())
            labels = {**core.SOURCES, **partners, "plans": "Планы с друзьями"}
            report = [
                dict(label=labels.get(row["source"], "Без метки"),
                     commission=row["stars"] * core.PARTNER_PERCENT if row["source"] in partners else None,
                     starts=row["starts"], connected=row["connected"],
                     buyers=row["buyers"], stars=row["stars"])
                for row in core.acquisition_report()
            ]
            return web.json_response(dict(sources=sources, report=report, site=core.WEBAPP_URL or None))
        count, connected, days = core.invite_stats(uid)
        partner = core.partner_stats(uid)
        if partner:
            partner["url"] = prefix + partner.pop("source")
        return web.json_response(dict(
            partner=partner, invited=count, connected=connected, days=days,
            bonus=core.CONNECTION_BONUS_DAYS,
            purchases=[dict(label=core.PLANS[key][0], days=n)
                       for key, n in core.REFERRAL_DAYS.items()],
            url=prefix + core.invite_payload(uid),
        ))

    async def field(request, name):
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType()
        try:
            body = await request.json()
        except (ValueError, LookupError, RecursionError):
            raise web.HTTPBadRequest() from None
        if not isinstance(body, dict) or set(body) != {name}:
            raise web.HTTPBadRequest()
        return body[name]

    attempts = {}

    async def demo(request):
        if await field(request, "edited") is not True:
            raise web.HTTPBadRequest()
        core.record_day(request[uid_key], "demo")
        return web.json_response({"ok": True})

    async def plans(request):
        uid = request[uid_key]
        if request.method == "GET":
            owned = friends.owned(core.db, uid, int(time.time()))
            return web.json_response(dict(
                topics={key: item[0] for key, item in friends.TOPICS.items()},
                polls=[dict(code=code, title=friends.TOPICS[key][0], closed=bool(closed))
                       for code, key, closed in owned],
            ))
        payload = await field(request, "action")
        if not isinstance(payload, str) or len(payload) > 40:
            raise web.HTTPBadRequest()
        verb, _, key = payload.partition(":")
        if verb not in ("new", "show", "vote", "undo"):
            raise web.HTTPBadRequest()
        choice = None
        if verb == "vote":
            key, _, arg = key.partition(":")
            if arg not in ("0", "1", "2", "3"):
                raise web.HTTPBadRequest()
            choice = int(arg)
        username = (await bot.me()).username
        now = int(time.time())
        try:
            if verb == "new":
                key = friends.create(core.db, uid, key, now)
                core.record_day(uid, "created")
                verb = "show"
            item = friends.view(core.db, uid, key, now, username, verb, choice)
        except ValueError as exc:
            raise web.HTTPConflict(text=str(exc)) from None
        if verb == "vote":
            core.record_day(uid, "voted")
        return web.json_response(item)

    async def promo(request):
        uid = request[uid_key]
        code = await field(request, "code")
        if uid == core.ADMIN_ID or not isinstance(code, str) or not 1 <= len(code) <= 32:
            raise web.HTTPBadRequest()
        now = time.monotonic()
        if len(attempts) > 500:
            for k in list(attempts):
                if attempts[k][0] <= now:
                    del attempts[k]
        until, tries = attempts.get(uid, (0, 0))
        if now >= until:
            until, tries = now + 60, 0
        if tries >= 5:
            raise web.HTTPConflict(text="Подождите минуту перед следующей попыткой.")
        attempts[uid] = until, tries+1
        return web.json_response({"message": core.promo_action(uid, [code.strip()])})

    async def keep(request):
        uid = request[uid_key]
        days = await field(request, "days")
        if type(days) is not int or days not in (0,7,30,90):
            raise web.HTTPBadRequest()
        core.set_retention(uid, days)
        return web.json_response(core.preferences(uid))

    async def reminders(request):
        uid = request[uid_key]
        value = await field(request, "value")
        if type(value) is not bool:
            raise web.HTTPBadRequest()
        core.set_reminders(uid, value)
        return web.json_response(core.preferences(uid))

    async def insights(request):
        uid = request[uid_key]
        async with limit:
            series = await asyncio.to_thread(activity, core.DB_PATH, uid)
        history = core.db.execute("""SELECT 'Подключение друга' reason,c.days,c.rewarded_at stamp
            FROM referral_connections c JOIN referrals r USING(invitee) WHERE r.inviter=?
            UNION ALL SELECT 'Покупка друга',days,rewarded_at FROM referrals WHERE inviter=? AND days>0
            UNION ALL SELECT 'Достижение · ' || goal || ' друзей',days,stamp FROM milestones WHERE uid=?
            UNION ALL SELECT 'Промокод',p.days,u.used_at FROM promo_uses u JOIN promo_codes p USING(code)
            WHERE u.uid=? ORDER BY stamp DESC LIMIT 50""", (uid,uid,uid,uid))
        return web.json_response(dict(series=series,history=[dict(r) for r in history],**core.preferences(uid)))

    rounds = {}

    async def game_start(request):
        uid = request[uid_key]
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType()
        try:
            body = await request.json()
        except (ValueError, LookupError, RecursionError):
            raise web.HTTPBadRequest() from None
        if not isinstance(body, dict) or set(body) - {"level"}:
            raise web.HTTPBadRequest()
        level = body.get("level", "easy")
        if not isinstance(level, str) or level not in core.GAME_LEVELS:
            raise web.HTTPBadRequest()
        rules = core.GAME_LEVELS[level]
        old = rounds.get(uid)
        if old and old.elapsed() < 0:
            raise web.HTTPConflict(text="Раунд уже запускается. Попробуйте через пару секунд.")
        board = CatchRound(time.monotonic(), level, rules)
        core.game_start(uid)
        rounds[uid] = board
        # The expiry callback keeps no references to superseded boards.
        def expire(token):
            if uid in rounds and rounds[uid].token == token:
                rounds.pop(uid)
        asyncio.get_running_loop().call_later(90, expire, board.token)
        return web.json_response(dict(token=board.token, targets=board.targets,
                                      countdown=-board.elapsed(), duration=ROUND_MS,
                                      goal=rules["goal"]))

    async def game_action(request):
        event = await field(request, "event")
        uid = request[uid_key]
        board = rounds.get(uid)
        if (not board or not isinstance(event, dict) or event.get("token") != board.token):
            raise web.HTTPConflict(text="Раунд завершён или заменён. Начните новый.")
        if set(event) == {"token", "hit"}:
            accepted = board.hit(event["hit"])
            return web.json_response(dict(accepted=accepted, score=board.score, count=len(board.hits)))
        if set(event) != {"token", "finish"} or event["finish"] is not True:
            raise web.HTTPBadRequest()
        if board.elapsed() < ROUND_MS:
            raise web.HTTPConflict(text="Раунд ещё идёт.")
        if board.result is None:
            board.result = core.game_finish(uid, board.score, board.level)
        return web.json_response(board.result)

    async def offers_seen(request):
        core.mark_funnel(request[uid_key], "offers")
        return web.json_response({"ok": True})

    async def invoice(request):
        uid = request[uid_key]
        plan = await field(request, "plan")
        if not isinstance(plan, str) or plan not in core.PLANS:
            raise web.HTTPBadRequest()
        if not core.can_buy(uid, plan):
            raise web.HTTPConflict(text="Тариф недоступен. Обновите статус.")
        try:
            link = await bot.create_invoice_link(**core.invoice_args(uid, plan))
        except (TelegramAPIError, TimeoutError):
            raise web.HTTPBadGateway(
                text="Telegram не выдал счёт. Попробуйте позже."
            ) from None
        core.mark_funnel(uid, "invoice")
        return web.json_response({"invoice_link": link})

    feedback_limits = set()

    async def feedback(request):
        uid = request[uid_key]
        body = await field(request, "text")
        if not isinstance(body, str) or not 3 <= len(body.strip()) <= 800:
            raise web.HTTPConflict(text="Напишите от 3 до 800 символов.")
        if uid in feedback_limits:
            raise web.HTTPConflict(text="Можно отправлять один отзыв в минуту.")
        if not core.ADMIN_ID:
            raise web.HTTPConflict(text="Приём отзывов пока не настроен.")
        feedback_limits.add(uid)
        asyncio.get_running_loop().call_later(60, feedback_limits.discard, uid)
        try:
            await bot.send_message(core.ADMIN_ID, "💌 Анонимный отзыв\n\n" + body.strip(),
                                   parse_mode=None, disable_web_page_preview=True)
        except (TelegramAPIError, TimeoutError):
            raise web.HTTPConflict(text="Отзыв не доставлен. Повторите через минуту.") from None
        return web.json_response({"sent": True})

    async def set_theme(request):
        uid = request[uid_key]
        name = await field(request, "theme")
        if not core.theme_allowed(uid, name, core.invite_stats(uid)[1]):
            raise web.HTTPConflict(text="Тема ещё не открыта.")
        with core.db:
            core.db.execute("INSERT OR REPLACE INTO user_themes VALUES(?,?)", (uid, name))
        return web.json_response({"theme": name})

    async def gift(request):
        uid = request[uid_key]
        plan = await field(request, "plan")
        if plan not in core.MAIN_PLANS:
            raise web.HTTPBadRequest()
        try:
            link = await bot.create_invoice_link(**core.gift_invoice(uid, plan))
        except (TelegramAPIError, TimeoutError):
            raise web.HTTPConflict(text="Не удалось создать счёт. Попробуйте позже.") from None
        return web.json_response({"invoice_link": link})

    async def toggle(request):
        uid = request[uid_key]
        value = await field(request, "value")
        if type(value) is not bool:
            raise web.HTTPBadRequest()
        if not request[conn_key][0]:
            raise web.HTTPConflict(text="Сначала подключите бота.")
        core.set_log_own(uid, value)
        return web.json_response({"log_own": core.get_log_own(uid)})

    app = web.Application(middlewares=[guard], client_max_size=4096)
    app.on_response_prepare.append(headers)
    app.add_routes(
        [
            web.get("/", landing),
            web.get("/welcome.mp4", demo_video),
            web.get("/app", page),
            web.get("/api/vpn", vpn_info),
            web.post("/api/vpn_free", vpn_free),
            web.post("/api/vpn_link", vpn_link),
            web.post("/api/vpn_invoice", vpn_invoice),
            web.get("/api/me", me),
            web.get("/api/plans", plans),
            web.post("/api/plans", plans),
            web.post("/api/demo", demo),
            web.post("/api/game/start", game_start),
            web.post("/api/game/action", game_action),
            web.get("/api/insights", insights),
            web.post("/api/promo", promo),
            web.post("/api/keep", keep),
            web.post("/api/reminders", reminders),
            web.get("/api/growth", growth),
            web.post("/api/offers_seen", offers_seen),
            web.post("/api/invoice", invoice),
            web.post("/api/theme", set_theme),
            web.post("/api/feedback", feedback),
            web.post("/api/gift", gift),
            web.post("/api/toggle_log_own", toggle),
        ]
    )
    return app


async def start_server(bot, core, port):
    runner = web.AppRunner(create_app(bot, core), access_log=None)
    await runner.setup()
    try:
        await web.TCPSite(runner, "0.0.0.0", port).start()
    except BaseException:
        await runner.cleanup()
        raise
    return runner
