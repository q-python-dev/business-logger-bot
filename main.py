import asyncio
import vpn
import friends
import pulse
import html
import os
import re
import sqlite3
import sys
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramNotFound
from aiogram.filters import Command
from aiogram.types import (
    BusinessConnection,
    BusinessMessagesDeleted,
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaAnimation,
    InputMediaPhoto,
    InputRichBlockPhoto,
    InputRichBlockAnimation,
    InputRichBlockButtons,
    InputRichBlockParagraph,
    InputRichMessage,
    RichMessageButton,
    RichTextBold,
    RichTextCode,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
    SuccessfulPayment,
    WebAppInfo,
)
from PIL import Image, ImageDraw, ImageFont

from server import start_server

# ==========================================
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
SUPPORT_URL = "https://t.me/flygods"

PRICE_TRIAL_STARS = 13
PRICE_MONTH_STARS = 75
PRICE_HALF_STARS = 350
PRICE_YEAR_STARS = 620

TRIAL_DAYS = 7
MONTH_DAYS = 30
HALF_DAYS = 180
YEAR_DAYS = 365
CONNECTION_BONUS_DAYS = 3
REFERRAL_DAYS = {"month": 7, "half": 14, "year": 30}
PLANS = {
    "trial": ("Пробный", TRIAL_DAYS, PRICE_TRIAL_STARS),
    "month": ("Месяц", MONTH_DAYS, PRICE_MONTH_STARS),
    "half": ("Полгода", HALF_DAYS, PRICE_HALF_STARS),
    "year": ("Год", YEAR_DAYS, PRICE_YEAR_STARS),
}
ROOT = Path(__file__).resolve().parent
WELCOME_VIDEO_PATH = "welcome.mp4"
WELCOME_VIDEO_URL = os.getenv("WELCOME_VIDEO_URL", "")
WEBAPP_URL = os.getenv("WEBAPP_URL", "").strip().rstrip("/")
if WEBAPP_URL:
    url = urlsplit(WEBAPP_URL)
    if (
        url.scheme != "https"
        or not url.hostname
        or url.username
        or url.query
        or url.fragment
        or url.path
    ):
        raise ValueError("WEBAPP_URL должен содержать HTTPS-домен без пути")
PORT = int(os.getenv("PORT", "8080"))
_data_root = os.getenv("DATA_DIR") or "/app/data"

DB_PATH = os.path.join(_data_root, "business_log.db")
MEDIA_DIR = os.path.join(_data_root, "media")
CARDS_DIR = os.path.join(_data_root, "cards")
FONTS_DIR = str(ROOT / "fonts")

os.makedirs(MEDIA_DIR, exist_ok=True)
os.makedirs(CARDS_DIR, exist_ok=True)

PROCESSING_VIEW = set()
PROTECTED_SENTINEL = "__protected__"

db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row
db.execute("PRAGMA journal_mode=WAL")
db.execute("""
CREATE TABLE IF NOT EXISTS connections (
    conn_id TEXT PRIMARY KEY,
    owner_id INTEGER NOT NULL,
    user_chat_id INTEGER,
    enabled INTEGER DEFAULT 1,
    log_own INTEGER DEFAULT 0,
    created_at TEXT
)
""")
db.execute("""
CREATE TABLE IF NOT EXISTS subscriptions (
    owner_id INTEGER PRIMARY KEY,
    plan TEXT,
    expires_at TEXT,
    trial_used INTEGER DEFAULT 0,
    created_at TEXT
)
""")
db.commit()


def migrate_db():
    with db:
        db.execute("BEGIN IMMEDIATE")
        vpn.migrate(db)
        friends.migrate(db)
        pulse.migrate(db, int(time.time()))
        for table, columns in {
            "connections": {
                "log_own": "INTEGER DEFAULT 0",
                "enabled": "INTEGER DEFAULT 1",
                "created_at": "TEXT",
                "user_chat_id": "INTEGER",
            },
            "subscriptions": {
                "trial_used": "INTEGER DEFAULT 0",
                "created_at": "TEXT",
                "plan": "TEXT",
                "expires_at": "TEXT",
            },
        }.items():
            fields = {r["name"] for r in db.execute(f"PRAGMA table_info({table})")}
            for key, kind in columns.items():
                if key not in fields:
                    db.execute(f"ALTER TABLE {table} ADD COLUMN {key} {kind}")
        db.execute(
            "UPDATE subscriptions SET trial_used=1 WHERE plan='trial' AND COALESCE(trial_used,0)=0"
        )
        db.execute("CREATE INDEX IF NOT EXISTS conn_owner ON connections(owner_id)")
        db.execute("""CREATE TABLE IF NOT EXISTS charges(
            charge_id TEXT PRIMARY KEY, owner_id INTEGER NOT NULL, plan TEXT NOT NULL,
            stars INTEGER NOT NULL, paid_at INTEGER NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS trial_reservations(
            owner_id INTEGER PRIMARY KEY, query_id TEXT, until_ts INTEGER)""")
        db.execute("CREATE INDEX IF NOT EXISTS charges_owner ON charges(owner_id)")
        db.execute("""CREATE TABLE IF NOT EXISTS game_stats(
            owner_id INTEGER PRIMARY KEY, starts INTEGER NOT NULL DEFAULT 0,
            wins INTEGER NOT NULL DEFAULT 0, best INTEGER NOT NULL DEFAULT 0,
            redemption TEXT UNIQUE)""")
        if "discount" not in {r["name"] for r in db.execute("PRAGMA table_info(game_stats)")}:
            db.execute("ALTER TABLE game_stats ADD COLUMN discount INTEGER NOT NULL DEFAULT 0")
            db.execute("UPDATE game_stats SET discount=20 WHERE wins>0")
        db.execute("""CREATE TABLE IF NOT EXISTS game_checkout(
            owner_id INTEGER PRIMARY KEY, query_id TEXT NOT NULL, until_ts INTEGER NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS acquisition(
            owner_id INTEGER PRIMARY KEY, source TEXT NOT NULL,
            started INTEGER NOT NULL, connected INTEGER)""")
        db.execute("""CREATE TABLE IF NOT EXISTS funnel_users(
            owner_id INTEGER PRIMARY KEY, guide INTEGER, offers INTEGER, invoice INTEGER)""")
        db.execute("""CREATE TABLE IF NOT EXISTS partners(
            owner_id INTEGER PRIMARY KEY, source TEXT UNIQUE NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 1, created_at INTEGER NOT NULL)""")
        db.execute("CREATE INDEX IF NOT EXISTS acq_by_source ON acquisition(source)")
        db.execute("""CREATE TABLE IF NOT EXISTS invite_codes(
            owner_id INTEGER PRIMARY KEY, code TEXT NOT NULL UNIQUE)""")
        db.execute("""CREATE TABLE IF NOT EXISTS referrals(
            invitee INTEGER PRIMARY KEY, inviter INTEGER NOT NULL,
            charge_id TEXT UNIQUE, days INTEGER NOT NULL DEFAULT 0,
            rewarded_at INTEGER, CHECK(inviter <> invitee))""")
        db.execute("CREATE INDEX IF NOT EXISTS referrals_inviter ON referrals(inviter)")
        db.execute("""CREATE TABLE IF NOT EXISTS referral_connections(
            invitee INTEGER PRIMARY KEY REFERENCES referrals(invitee),
            days INTEGER NOT NULL CHECK(days > 0), rewarded_at INTEGER NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS promo_codes(
            code TEXT PRIMARY KEY, days INTEGER NOT NULL, cap INTEGER NOT NULL, enabled INTEGER NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS promo_uses(
            code TEXT NOT NULL, uid INTEGER NOT NULL, used_at INTEGER NOT NULL, PRIMARY KEY(code,uid))""")
        db.execute("""CREATE TABLE IF NOT EXISTS journal_preferences(
            owner_id INTEGER PRIMARY KEY, keep_days INTEGER DEFAULT 0 NOT NULL,
            reminders INTEGER DEFAULT 0 NOT NULL, next_week INTEGER DEFAULT 0 NOT NULL,
            setup_sent INTEGER DEFAULT 0 NOT NULL, warned_expiry TEXT DEFAULT '' NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS milestones(
            uid INTEGER, goal INTEGER, days INTEGER NOT NULL, stamp INTEGER NOT NULL, PRIMARY KEY(uid,goal))""")
        db.execute("CREATE TABLE IF NOT EXISTS user_themes(uid INTEGER PRIMARY KEY,theme TEXT NOT NULL)")
        db.execute("""CREATE TABLE IF NOT EXISTS gifts(
            charge TEXT PRIMARY KEY, code TEXT UNIQUE NOT NULL, buyer INTEGER NOT NULL,
            plan TEXT NOT NULL, stars INTEGER NOT NULL, created INTEGER NOT NULL,
            recipient INTEGER, redeemed INTEGER)""")
        db.execute("CREATE INDEX IF NOT EXISTS gifts_by_buyer ON gifts(buyer,recipient)")
        schema = """CREATE TABLE messages(
          owner_id INTEGER NOT NULL,chat_id INTEGER NOT NULL,message_id INTEGER NOT NULL,
          user_id INTEGER,username TEXT,date TEXT,text TEXT,media_type TEXT,file_path TEXT,
          deleted INTEGER DEFAULT 0,PRIMARY KEY(owner_id,chat_id,message_id))"""
        fields = {r["name"]: r["pk"] for r in db.execute("PRAGMA table_info(messages)")}
        keys = [k for k in sorted(fields, key=fields.get) if fields[k]]
        if not fields:
            db.execute(schema)
        elif keys != ["owner_id", "chat_id", "message_id"]:
            if not {"chat_id", "message_id"} <= fields.keys():
                raise RuntimeError("Неизвестная схема messages")
            db.execute("ALTER TABLE messages RENAME TO messages_old")
            db.execute(schema)
            names = [r["name"] for r in db.execute("PRAGMA table_info(messages)")]
            expressions = []
            for name in names:
                if name in ("owner_id", "deleted"):
                    expressions.append(f"COALESCE({name},0)" if name in fields else "0")
                else:
                    expressions.append(name if name in fields else "NULL")
            db.execute(
                "INSERT INTO messages SELECT "
                + ",".join(expressions)
                + " FROM messages_old"
            )
            db.execute("DROP TABLE messages_old")
        else:
            for name in (
                "user_id",
                "username",
                "date",
                "text",
                "media_type",
                "file_path",
                "deleted",
            ):
                if name not in fields:
                    kind = {"user_id": "INTEGER", "deleted": "INTEGER DEFAULT 0"}.get(
                        name, "TEXT"
                    )
                    db.execute(f"ALTER TABLE messages ADD COLUMN {name} {kind}")


migrate_db()


def esc(s: str) -> str:
    return html.escape(s or "", quote=False)


def trim_caption(s: str, limit: int = 1024) -> str:
    return s if len(s) <= limit else s[: limit - 1] + "…"


def media_type_ru(mtype: str) -> str:
    return {
        "photo": "фото",
        "video": "видео",
        "video_note": "кружок",
        "animation": "гиф",
        "voice": "голосовое",
        "document": "документ",
        "media": "медиа",
    }.get(mtype, mtype or "медиа")


def upsert_conn(conn_id, owner_id, user_chat_id, enabled):
    with db:
        db.execute(
            """
        INSERT INTO connections (conn_id, owner_id, user_chat_id, enabled, created_at, log_own)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(conn_id) DO UPDATE SET
            owner_id=excluded.owner_id,
            user_chat_id=COALESCE(excluded.user_chat_id, connections.user_chat_id),
            enabled=excluded.enabled
        """,
            (
                conn_id,
                owner_id,
                user_chat_id,
                int(enabled),
                datetime.now().isoformat(timespec="seconds"),
                int(get_log_own(owner_id)),
            ),
        )
        if enabled:
            now = int(time.time())
            first = db.execute(
                "UPDATE acquisition SET connected=? WHERE owner_id=? AND connected IS NULL",
                (now, owner_id),
            )
            if first.rowcount == 1 and owner_id != ADMIN_ID:
                reward_connection(owner_id, now)


def get_conn(conn_id):
    if not conn_id:
        return None
    return db.execute(
        "SELECT * FROM connections WHERE conn_id=?", (conn_id,)
    ).fetchone()


def get_user_chat(owner_id):
    row = db.execute(
        "SELECT user_chat_id FROM connections WHERE owner_id=? "
        "AND user_chat_id IS NOT NULL ORDER BY created_at DESC LIMIT 1",
        (owner_id,),
    ).fetchone()
    return row["user_chat_id"] if row else None


def get_log_own(owner_id) -> bool:
    row = db.execute(
        "SELECT MAX(log_own) AS m FROM connections WHERE owner_id=?", (owner_id,)
    ).fetchone()
    return bool(row and row["m"])


def set_log_own(owner_id, value: bool):
    db.execute(
        "UPDATE connections SET log_own=? WHERE owner_id=?", (int(value), owner_id)
    )
    db.commit()


# ---------- подписки ----------


def get_sub(owner_id):
    return db.execute(
        "SELECT * FROM subscriptions WHERE owner_id=?", (owner_id,)
    ).fetchone()


def has_active_sub(owner_id) -> bool:
    if ADMIN_ID and owner_id == ADMIN_ID:
        return True
    row = get_sub(owner_id)
    if not row or not row["expires_at"]:
        return False
    try:
        exp = datetime.fromisoformat(row["expires_at"])
    except Exception:
        return False
    return exp > datetime.now()


def is_trial_available(owner_id) -> bool:
    if ADMIN_ID and owner_id == ADMIN_ID:
        return False
    row = get_sub(owner_id)
    if not row:
        return True
    return row["trial_used"] == 0 and not has_active_sub(owner_id)


def activate_sub(owner_id, plan, days, is_trial=False, *, commit=True):
    row = get_sub(owner_id)
    now = datetime.now()
    base = now
    if row and row["expires_at"]:
        try:
            exp = datetime.fromisoformat(row["expires_at"])
            if exp > now:
                base = exp
        except Exception:
            pass
    new_exp = base + timedelta(days=days)
    # A standalone referral bonus does not consume an unused trial.
    trial_used = (row["trial_used"] if row else 0) if plan in ("bonus", "gift") else 1
    db.execute(
        """
    INSERT INTO subscriptions (owner_id, plan, expires_at, trial_used, created_at)
    VALUES (?, ?, ?, ?, ?)
    ON CONFLICT(owner_id) DO UPDATE SET
        plan=excluded.plan,
        expires_at=excluded.expires_at,
        trial_used=excluded.trial_used
    """,
        (
            owner_id,
            plan,
            new_exp.isoformat(timespec="seconds"),
            trial_used,
            now.isoformat(timespec="seconds"),
        ),
    )
    if commit:
        db.commit()
    return new_exp


async def ensure_conn(bot: Bot, conn_id):
    conn = get_conn(conn_id)
    if conn:
        return conn
    if not conn_id:
        return None
    try:
        bc = await bot.get_business_connection(conn_id)
        owner_id = bc.user.id
        user_chat_id = getattr(bc, "user_chat_id", None) or owner_id
        upsert_conn(conn_id, owner_id, user_chat_id, bc.is_enabled)
        return get_conn(conn_id)
    except Exception as e:
        print("ensure_conn error:", e)
        return None


def save_msg(
    owner_id, chat_id, message_id, user_id, username, date, text, mtype, fpath
):
    db.execute(
        """
    INSERT INTO messages (owner_id, chat_id, message_id, user_id, username,
                          date, text, media_type, file_path)
    VALUES (?,?,?,?,?,?,?,?,?)
    ON CONFLICT(owner_id, chat_id, message_id) DO UPDATE SET
        user_id=COALESCE(excluded.user_id, messages.user_id),
        username=COALESCE(excluded.username, messages.username),
        text=excluded.text,
        media_type=COALESCE(excluded.media_type, messages.media_type),
        file_path=COALESCE(excluded.file_path, messages.file_path)
    """,
        (owner_id, chat_id, message_id, user_id, username, date, text, mtype, fpath),
    )
    db.commit()


def get_msg(owner_id, chat_id, message_id):
    return db.execute(
        "SELECT * FROM messages WHERE owner_id=? AND chat_id=? AND message_id=?",
        (owner_id, chat_id, message_id),
    ).fetchone()


def get_msg_any(chat_id, message_id):
    return db.execute(
        "SELECT * FROM messages WHERE chat_id=? AND message_id=? ORDER BY rowid DESC LIMIT 1",
        (chat_id, message_id),
    ).fetchone()


def update_text(owner_id, chat_id, message_id, text):
    db.execute(
        "UPDATE messages SET text=? WHERE owner_id=? AND chat_id=? AND message_id=?",
        (text, owner_id, chat_id, message_id),
    )
    db.commit()


def mark_deleted(owner_id, chat_id, message_id):
    db.execute(
        "UPDATE messages SET deleted=1 WHERE owner_id=? AND chat_id=? AND message_id=?",
        (owner_id, chat_id, message_id),
    )
    db.commit()


def stats_for_owner(owner_id):
    total = db.execute(
        "SELECT COUNT(*) AS c FROM messages WHERE owner_id=?", (owner_id,)
    ).fetchone()["c"]
    deleted = db.execute(
        "SELECT COUNT(*) AS c FROM messages WHERE owner_id=? AND deleted=1", (owner_id,)
    ).fetchone()["c"]
    return total, deleted


def detect_media(msg: Message):
    if msg.photo:
        return "photo", msg.photo[-1].file_id, ".jpg"
    if msg.video_note:
        return "video_note", msg.video_note.file_id, ".mp4"
    if msg.video:
        return "video", msg.video.file_id, ".mp4"
    if msg.animation:
        return "animation", msg.animation.file_id, ".mp4"
    if msg.voice:
        return "voice", msg.voice.file_id, ".ogg"
    if msg.document:
        return "document", msg.document.file_id, ".bin"
    return None, None, None


def had_file(rec) -> bool:
    if rec is None:
        return False
    fp = rec["file_path"]
    if not fp:
        return False
    fp = str(fp).strip()
    if not fp or fp.lower() in ("none", "null"):
        return False
    if fp == PROTECTED_SENTINEL:
        return False
    return True


async def download_atomic(bot, file_id, path):
    tmp = Path(path + "." + uuid.uuid4().hex + ".part")
    try:
        await bot.download(file_id, destination=str(tmp))
        if tmp.stat().st_size > 0:
            tmp.replace(path)
            return path
    except Exception as exc:
        print("media download failed", type(exc).__name__)
    finally:
        tmp.unlink(missing_ok=True)
    return None


async def download_message_media(bot: Bot, msg: Message, owner_id: int):
    mtype, file_id, ext = detect_media(msg)
    if not mtype or not file_id:
        return mtype, None
    if getattr(msg, "has_protected_content", False):
        return mtype, PROTECTED_SENTINEL
    filename = f"{owner_id}_{msg.chat.id}_{msg.message_id}_{mtype}{ext}"
    path = os.path.join(MEDIA_DIR, filename)
    return mtype, await download_atomic(bot, file_id, path)


def who_label(msg: Message):
    u = msg.from_user
    if not u:
        return None, "Кто-то"
    name = u.username or (u.full_name or str(u.id))
    return u.id, name


def user_link(uid, name):
    if uid:
        return f'<a href="tg://user?id={uid}">{esc(name)}</a>'
    return esc(name)


# ---------- шрифты ----------

_FONT_CACHE = {}


def get_font(size: int, bold: bool = False):
    key = (size, bold)
    if key in _FONT_CACHE:
        return _FONT_CACHE[key]

    candidates = []
    if bold:
        candidates += [
            os.path.join(FONTS_DIR, "DejaVuSans-Bold.ttf"),
            os.path.join(FONTS_DIR, "DejaVuSans.ttf"),
            os.path.join(_data_root, "fonts", "DejaVuSans-Bold.ttf"),
            os.path.join(_data_root, "fonts", "DejaVuSans.ttf"),
            "DejaVuSans-Bold.ttf",
            "DejaVuSans.ttf",
            "/app/fonts/DejaVuSans-Bold.ttf",
            "/app/fonts/DejaVuSans.ttf",
            r"C:\Windows\Fonts\segoeuib.ttf",
            r"C:\Windows\Fonts\arialbd.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        ]
    else:
        candidates += [
            os.path.join(FONTS_DIR, "DejaVuSans.ttf"),
            os.path.join(_data_root, "fonts", "DejaVuSans.ttf"),
            "DejaVuSans.ttf",
            "/app/fonts/DejaVuSans.ttf",
            r"C:\Windows\Fonts\segoeui.ttf",
            r"C:\Windows\Fonts\arial.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        ]

    font = None
    for path in candidates:
        if os.path.isfile(path) and os.path.getsize(path) > 1000:
            try:
                font = ImageFont.truetype(path, size=size)
                break
            except Exception as e:
                print(f"font load failed {path}:", e)

    if font is None:
        try:
            font = ImageFont.load_default()
        except Exception:
            font = None

    _FONT_CACHE[key] = font
    return font


def has_ttf_font() -> bool:
    f = get_font(24, bold=False)
    return bool(getattr(f, "path", None))


# ---------- рисование инструкции ----------


def _draw_digit_fallback(d: ImageDraw.ImageDraw, digit: int, cx: int, cy: int, s: int):
    w = max(4, s // 7)
    if digit == 1:
        d.line((cx, cy - s // 2, cx, cy + s // 2), fill="white", width=w)
        d.line((cx - s // 4, cy - s // 3, cx, cy - s // 2), fill="white", width=w)
        d.line(
            (cx - s // 3, cy + s // 2, cx + s // 3, cy + s // 2), fill="white", width=w
        )
    elif digit == 2:
        r = s // 3
        d.arc(
            (cx - r, cy - s // 2, cx + r, cy - s // 2 + 2 * r),
            180,
            0,
            fill="white",
            width=w,
        )
        d.line((cx + r, cy - s // 6, cx - s // 3, cy + s // 2), fill="white", width=w)
        d.line(
            (cx - s // 3, cy + s // 2, cx + s // 3, cy + s // 2), fill="white", width=w
        )
    elif digit == 3:
        r = s // 3
        d.arc(
            (cx - r, cy - s // 2, cx + r, cy - s // 10), 270, 110, fill="white", width=w
        )
        d.arc(
            (cx - r, cy - s // 10, cx + r, cy + s // 2), 250, 90, fill="white", width=w
        )


def draw_centered_text(
    d: ImageDraw.ImageDraw, cx: int, cy: int, txt: str, font, fill: str
):
    bbox = d.textbbox((0, 0), txt, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    x = cx - tw / 2 - bbox[0]
    y = cy - th / 2 - bbox[1]
    d.text((x, y), txt, fill=fill, font=font)


def _wrap(d: ImageDraw.ImageDraw, text: str, font, max_w: int) -> list[str]:
    words = text.split()
    lines, cur = [], ""
    for w in words:
        test = (cur + " " + w).strip()
        try:
            length = d.textlength(test, font=font)
        except Exception:
            length = len(test) * 12
        if length <= max_w:
            cur = test
        else:
            if cur:
                lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def _draw_icon(d: ImageDraw.ImageDraw, cx: int, cy: int, kind: str):
    if kind == "profile":
        d.ellipse((cx - 18, cy - 36, cx + 18, cy), outline="#111111", width=5)
        d.arc((cx - 34, cy - 2, cx + 34, cy + 60), 180, 360, fill="#111111", width=5)
        d.line((cx + 32, cy - 34, cx + 60, cy - 34), fill="#111111", width=4)
        d.line((cx + 46, cy - 48, cx + 46, cy - 20), fill="#111111", width=4)
    elif kind == "chats":
        d.rounded_rectangle(
            (cx - 38, cy - 34, cx + 38, cy + 22), radius=12, outline="#111111", width=5
        )
        d.line(
            (cx - 18, cy + 22, cx - 28, cy + 42, cx + 2, cy + 22),
            fill="#111111",
            width=5,
        )
        for dx in (-18, 0, 18):
            d.ellipse((cx + dx - 3, cy - 8, cx + dx + 3, cy - 2), fill="#111111")
    else:
        d.rounded_rectangle(
            (cx - 34, cy - 28, cx + 34, cy + 34), radius=12, outline="#111111", width=5
        )
        d.ellipse((cx - 16, cy - 8, cx - 6, cy + 2), fill="#111111")
        d.ellipse((cx + 6, cy - 8, cx + 16, cy + 2), fill="#111111")
        d.line((cx, cy - 28, cx, cy - 44), fill="#111111", width=5)
        d.ellipse((cx - 5, cy - 50, cx + 5, cy - 40), fill="#111111")
        d.line((cx + 44, cy + 10, cx + 64, cy + 10), fill="#111111", width=4)
        d.line((cx + 54, cy, cx + 54, cy + 20), fill="#111111", width=4)


def make_instruction_card(out_path: str, bot_username: str):
    img = Image.new("RGB", (960, 920))
    d = ImageDraw.Draw(img)
    for y in range(920):
        d.line(
            (0, y, 960, y),
            fill=tuple(
                a + (b - a) * y // 919 for a, b in zip((15, 23, 42), (30, 41, 59))
            ),
        )
    font_ok = has_ttf_font()

    def label(x, y, text, size, color="#14203a", width=580):
        if not font_ok:
            return
        while size > 14 and d.textlength(text, font=get_font(size, True)) > width:
            size -= 1
        draw_centered_text(d, x, y, text, get_font(size, True), color)

    label(480, 63, "Подключение Ultra Modex", 44, "white", 850)
    steps = [
        ("profile", "Откройте Telegram", "Перейдите в настройки"),
        ("chats", "Найдите раздел", "«Автоматизация чатов»"),
        ("bot", f"@{bot_username}", "Добавьте бота и выберите чаты"),
    ]
    for i, (icon, title, desc) in enumerate(steps):
        cy = 208 + i * 201
        d.rounded_rectangle((41, cy - 78, 919, cy + 96), 24, fill="#090e20")
        d.rounded_rectangle((40, cy - 87, 920, cy + 87), 24, fill="white")
        for dy in range(-52, 53):
            w = int((52**2 - dy**2) ** 0.5)
            d.line((126 - w, cy + dy, 126 + w, cy + dy), fill=(92 + dy, 95 - dy, 238))
        if font_ok:
            label(126, cy, str(i + 1), 52, "white")
        else:
            _draw_digit_fallback(d, i + 1, 126, cy, 52)
        _draw_icon(d, 825, cy, icon)
        label(478, cy - 24, title, 33, width=536)
        label(478, cy + 25, desc, 28, "#475569", 536)
    d.rounded_rectangle((40, 732, 920, 878), 24, fill="#ffe28a")
    if font_ok:
        label(480, 782, "Выбирайте чаты с согласия собеседников.", 33, width=834)
        label(480, 831, "Срок хранения и очистка доступны в /privacy.", 26, width=830)
    else:
        draw_centered_text(
            d, 480, 800, "/help", ImageFont.load_default(size=44), "#111111"
        )
    img.save(out_path, format="PNG")


def ensure_card(bot_username: str) -> str | None:
    p = Path(CARDS_DIR) / "instruction_v6.png"
    try:
        if (
            not p.is_file()
            or not p.stat().st_size
            or p.stat().st_mtime < Path(__file__).stat().st_mtime
            or not p.with_suffix(".version").exists()
            or p.with_suffix(".version").read_text() != bot_username
        ):
            tmp = p.with_suffix(".tmp")
            make_instruction_card(tmp, bot_username)
            tmp.replace(p)
            p.with_suffix(".version").write_text(bot_username)
        return str(p)
    except Exception as exc:
        print("card generation error", type(exc).__name__)
        return None


def app_rows(title="📱 Открыть приложение"):
    if not WEBAPP_URL:
        return []
    return [
        [InlineKeyboardButton(text=title, web_app=WebAppInfo(url=f"{WEBAPP_URL}/app"))]
    ]


# ---------- клавиатуры ----------


def support_button() -> InlineKeyboardButton:
    return InlineKeyboardButton(text="🆘 Поддержка", url=SUPPORT_URL)


def invite_payload(uid):
    if not uid or uid <= 0 or uid == ADMIN_ID:
        return "share"
    with db:
        db.execute("INSERT INTO invite_codes VALUES(?,?) ON CONFLICT(owner_id) DO NOTHING",
                   (uid, uuid.uuid4().hex))
        code = db.execute("SELECT code FROM invite_codes WHERE owner_id=?", (uid,)).fetchone()[0]
    return "ref_" + code


def share_button(username, payload):
    return InlineKeyboardButton(
        text="↗ Поделиться ботом",
        url=f"https://t.me/share/url?url=https%3A%2F%2Ft.me%2F{username}%3Fstart%3D{payload}",
    )


def copy_username_button(bot_username):
    label = f"Скопировать @{bot_username}"
    try:
        from aiogram.types import CopyTextButton
        return InlineKeyboardButton(text=label, copy_text=CopyTextButton(text=f"@{bot_username}"))
    except (ImportError, ValueError):
        return InlineKeyboardButton(text=label, callback_data="copy_username")


def start_inline(bot_username: str, owner_id=None):
    if owner_id and owner_id > 0:
        return InlineKeyboardMarkup(inline_keyboard=home_rows(owner_id))
    copy_btn = copy_username_button(bot_username)
    return InlineKeyboardMarkup(
        inline_keyboard=[
            nav("⚡ Подключить бота" if not connected(owner_id) else "✅ Проверить подключение", "setup"),
            [copy_btn],
            [
                InlineKeyboardButton(text="🎬 Как это работает", callback_data="welcome"),
                InlineKeyboardButton(text="📖 Инструкция", callback_data="full_help"),
            ],
            *app_rows(),
            nav("📊 Журнал и настройки", "journal"),
            [
                InlineKeyboardButton(text="💎 Подписка", callback_data="sub_menu"),
                support_button(),
            ],
            [share_button(bot_username, invite_payload(owner_id))],
        ]
    )


def skip_inline():
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Пропустить", callback_data="skip_msg")]
        ]
    )


def menu_inline(owner_id: int):
    log_own = get_log_own(owner_id)
    toggle_label = f"⚙️ Мои правки и удаления · {'ВКЛ' if log_own else 'ВЫКЛ'}"
    sub = has_active_sub(owner_id)
    sub_label = "💎 Подписка: активна" if sub else "💎 Подписка: нет"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📊 Статус", callback_data="menu_status"),
                InlineKeyboardButton(text="🕘 События", callback_data="menu_last"),
            ],
            [InlineKeyboardButton(text=toggle_label, callback_data="toggle_log_own")],
            [InlineKeyboardButton(text=sub_label, callback_data="sub_menu")],
            *app_rows("📱 Приложение"),
            [InlineKeyboardButton(text="🎁 Пригласить друзей", callback_data="invite")],
            [
                InlineKeyboardButton(text="📖 Инструкция", callback_data="full_help"),
                support_button(),
            ],
            nav("🔐 Приватность", "privacy"),
            nav("🔔 Напоминания", "reminders"),
            [InlineKeyboardButton(text="🧹 Очистить журнал", callback_data="menu_clear")],
            nav("‹ Главное меню", "home"),
        ]
    )


def help_inline(username=None):
    rows = []
    if username:
        rows.extend([[copy_username_button(username)], nav("🎬 Демо", "demo"),
                     nav("🔐 Приватность", "privacy")])
    return InlineKeyboardMarkup(inline_keyboard=[*rows, [support_button()]])


def sub_lock_inline(uid=None):
    rows = []
    if uid and can_buy(uid, "trial"):
        rows.append(nav(f"✨ Попробовать · {TRIAL_DAYS} дней за {PRICE_TRIAL_STARS} ⭐", "buy_trial"))
    rows.append(nav("💎 Все тарифы", "sub_menu"))
    return InlineKeyboardMarkup(inline_keyboard=rows)


dp = Dispatcher()
dp.message.filter(F.chat.type == "private")
dp.callback_query.filter(F.message.chat.type == "private")


# Serialise updates for a connection without delaying another user's checkout.
_business_locks = [asyncio.Lock() for _ in range(256)]


async def ordered_business(handler, event, data):
    key = getattr(event, "business_connection_id", None) or event.id
    async with _business_locks[hash(key) % len(_business_locks)]:
        return await handler(event, data)


for observer in (
    dp.business_connection,
    dp.business_message,
    dp.edited_business_message,
    dp.deleted_business_messages,
):
    observer.outer_middleware(ordered_business)


async def send_long(bot, chat_id, text, kb=None):
    if len(text) <= 4000:
        return await bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=kb)
    plain = html.unescape(re.sub(r"<[^>]*>", "", text))
    for pos in range(0, len(plain), 3800):
        await bot.send_message(
            chat_id, plain[pos : pos + 3800], reply_markup=kb if pos == 0 else None
        )


async def send_log(
    bot: Bot,
    chat_id: int,
    header: str,
    body_html: str,
    media_path: str | None = None,
    mtype: str | None = None,
    with_skip: bool = False,
):
    kb = skip_inline() if with_skip else None
    text = f"<b>{header}</b>\n\n{body_html}" if body_html else f"<b>{header}</b>"

    if media_path and media_path != PROTECTED_SENTINEL and os.path.isfile(media_path):
        if len(text) > 1024 and mtype != "video_note":
            await send_long(bot, chat_id, text, kb)
            text = ""
            kb = None
        cap = trim_caption(text)
        if mtype == "photo":
            await bot.send_photo(
                chat_id,
                FSInputFile(media_path),
                caption=cap,
                parse_mode="HTML",
                reply_markup=kb,
            )
            return
        if mtype == "video_note":
            await bot.send_video_note(chat_id, FSInputFile(media_path))
            if text:
                await send_long(bot, chat_id, text, kb)
            return
        if mtype == "video":
            await bot.send_video(
                chat_id,
                FSInputFile(media_path),
                caption=cap,
                parse_mode="HTML",
                reply_markup=kb,
            )
            return
        if mtype == "animation":
            await bot.send_animation(
                chat_id,
                FSInputFile(media_path),
                caption=cap,
                parse_mode="HTML",
                reply_markup=kb,
            )
            return
        if mtype == "voice":
            await bot.send_voice(
                chat_id,
                FSInputFile(media_path),
                caption=cap,
                parse_mode="HTML",
                reply_markup=kb,
            )
            return
        if mtype == "document":
            await bot.send_document(
                chat_id,
                FSInputFile(media_path),
                caption=cap,
                parse_mode="HTML",
                reply_markup=kb,
            )
            return

    await send_long(bot, chat_id, text, kb)


USP = "<b>Сохраняю удалённые, изменённые и одноразовые сообщения</b>"


async def send_card(bot, chat_id, username, caption, kb):
    card = ensure_card(username)
    if card:
        try:
            return await bot.send_photo(
                chat_id,
                FSInputFile(card),
                caption=caption,
                parse_mode="HTML",
                reply_markup=kb,
            )
        except (TelegramAPIError, OSError, TimeoutError):
            pass
    return await bot.send_message(chat_id, caption, parse_mode="HTML", reply_markup=kb)


def nav(label, action):
    return [InlineKeyboardButton(text=label, callback_data=action)]


def home_rows(uid):
    if not uid or uid <= 0:
        return [nav("💬 Помощь", "full_help")]
    active = connected(uid)
    journal_btn = InlineKeyboardButton(text="📝 Журнал", callback_data="menu_last" if active else "setup")
    rows = [
        nav("🎲 Планы с друзьями", "plans"),
        [InlineKeyboardButton(text="🎬 Демо", callback_data="demo"), journal_btn],
        *app_rows(),
    ]
    if vpn.ENABLED:
        info = vpn.status(sys.modules[__name__], uid)
        vpn_label = "VPN · 3 дня бесплатно" if info["free_available"] else "🌐 Мой VPN"
        rows.append([InlineKeyboardButton(text=vpn_label, callback_data="vpn_menu"),
                     InlineKeyboardButton(text="💎 Подписка", callback_data="sub_menu")])
    else:
        rows.append(nav("💎 Подписка", "sub_menu"))
    return rows + [
        [InlineKeyboardButton(text="🎁 Пригласить", callback_data="invite"),
         InlineKeyboardButton(text="🔐 Приватность", callback_data="privacy")],
        [InlineKeyboardButton(text="⚙️ Настройки", callback_data="journal"),
         InlineKeyboardButton(text="💬 Помощь", callback_data="full_help")],
    ]


def rich_paragraph(text):
    # Parse only the two tags emitted by our panels, before unescaping user text.
    parts = []
    pos = 0
    for match in re.finditer(r"<(b|code)>(.*?)</\1>", text):
        if pos < match.start():
            parts.append(html.unescape(text[pos:match.start()]))
        kind = RichTextBold if match[1] == "b" else RichTextCode
        parts.append(kind(text=html.unescape(match[2])))
        pos = match.end()
    if pos < len(text):
        parts.append(html.unescape(text[pos:]))
    return InputRichBlockParagraph(text=parts[0] if len(parts) == 1 else parts)


def rich_panel(text, rows, banner=None, *, main_menu=False):
    blocks = [banner] if banner else []
    blocks.extend(rich_paragraph(line) for line in text.split("\n\n") if line.strip())
    for i, row in enumerate(rows):
        buttons = [
            RichMessageButton(
                text=b.text, callback_data=b.callback_data, url=b.url,
                web_app=b.web_app, copy_text=b.copy_text,
                style="success" if main_menu and i == 0 else
                      "danger" if b.callback_data == "confirm_clear" else
                      "primary" if b.callback_data in {"demo_edit", "setup_check"} else None,
            )
            for b in row
        ]
        blocks.append(InputRichBlockButtons(buttons=buttons))
    return InputRichMessage(blocks=blocks)


def rich_home(uid, banner=None):
    return rich_panel(welcome_caption(uid), home_rows(uid), banner, main_menu=True)


def current_banner(message):
    if not message.rich_message:
        return None
    for block in message.rich_message.blocks:
        if block.type == "animation":
            return InputRichBlockAnimation(animation=InputMediaAnimation(media=block.animation.file_id))
        if block.type == "photo" and block.photo:
            return InputRichBlockPhoto(photo=InputMediaPhoto(media=block.photo[-1].file_id))
    return None


def panel_rows(reply_markup, back):
    rows = list(reply_markup.inline_keyboard) if reply_markup else []
    if back and not any(b.callback_data == "home" for row in rows for b in row):
        if back == "home":
            rows.append(nav("‹ Главное меню", "home"))
        else:
            rows.append(nav("‹ Назад", back) + nav("Главное меню", "home"))
    return rows


async def panel(cb, text, reply_markup=None, back="home", *, main_menu=False):
    msg = cb.message
    if back == "home":
        if msg.rich_message:
            previous = [b.buttons for b in msg.rich_message.blocks if b.type == "buttons"]
        else:
            previous = msg.reply_markup.inline_keyboard if msg.reply_markup else []
        if any(b.callback_data == "menu_status" for row in previous for b in row):
            back = "journal"
    return await send_panel(msg.bot, msg.chat.id, text, reply_markup, back=back,
                            message=msg, main_menu=main_menu)


def connected(uid):
    return bool(db.execute("SELECT 1 FROM connections WHERE owner_id=? AND enabled=1 LIMIT 1",
                           (uid,)).fetchone())


def welcome_caption(uid):
    status = ("🟢 Подключено · события в «Журнале»." if connected(uid) else
              "Журнал отключён. Посмотреть пример можно в «Демо».")
    intro = ("<b>Ultra Modex</b>\n\nКино, прогулка или катка? Создай опрос и скинь ссылку друзьям. "
             "Доступ к чатам не нужен.")
    return intro + "\n\n" + status


@dp.callback_query(F.data.in_({"setup", "setup_check"}))
async def setup_panel(cb: CallbackQuery, bot: Bot):
    uid = cb.from_user.id
    active = connected(uid)
    await acknowledge_navigation(cb, "Подключение активно" if active else
                                 "Подключение ещё не получено" if cb.data == "setup_check" else None)
    if active:
        return await panel(cb, "<b>✅ Подключение активно</b>\n\n"
                           "Проверьте журнал на тестовом сообщении в выбранном чате.",
                           InlineKeyboardMarkup(inline_keyboard=[nav("📊 Открыть журнал", "journal")]))
    mark_funnel(uid, "guide")
    name = (await bot.me()).username
    copy_row = [copy_username_button(name)]
    await panel(cb, f"<b>Подключение журнала</b>\n\n"
                f"✅ Бот запущен\n{retention_note(uid)}\n"
                f"1. Скопируйте <code>@{name}</code>.\n"
                "2. В настройках Telegram откройте «Автоматизация чатов» и добавьте бота.\n"
                "3. Выберите чаты с согласия собеседников и сохраните настройки.\n\n"
                "Вернитесь сюда и нажмите «Проверить подключение».",
                InlineKeyboardMarkup(inline_keyboard=[copy_row, nav("🔄 Проверить подключение", "setup_check"),
                    nav("🔐 Срок хранения", "privacy"), nav("📖 Инструкция", "full_help"),
                    nav("🔔 Напоминания", "reminders"), [support_button()]]))


@dp.callback_query(F.data == "home")
async def home(cb: CallbackQuery, bot: Bot):
    await acknowledge_navigation(cb)
    uid = cb.from_user.id
    return await panel(cb, welcome_caption(uid), kb_rows(home_rows(uid)), back=None, main_menu=True)


@dp.callback_query(F.data == "journal")
async def journal(cb: CallbackQuery):
    await acknowledge_navigation(cb)
    await panel(cb, "<b>📊 Журнал и настройки</b>", menu_inline(cb.from_user.id), None)


@dp.callback_query(F.data == "promo_help")
async def promo_help(cb: CallbackQuery):
    await acknowledge_navigation(cb)
    await panel(cb, "<b>🎟 Активация промокода</b>\n\nОтправьте <code>/promo КОД</code>, заменив КОД своим промокодом. Дни добавятся к остатку подписки.", back="sub_menu")


def welcome_banners(sources, username):
    for source in sources:
        yield InputRichBlockAnimation(animation=InputMediaAnimation(media=source))
    card = ensure_card(username)
    if card:
        yield InputRichBlockPhoto(photo=InputMediaPhoto(media=FSInputFile(card)))
    yield None


# Cache only the configured welcome animation, never messages or per-user data.
_welcome_video_ids = {}


async def send_panel(bot, chat_id, text, reply_markup=None, *, back="home",
                     message=None, main_menu=False, username=None):
    rows = panel_rows(reply_markup, back)
    # Legacy standalone media cannot be converted with editMessageText.
    if (message and not message.rich_message
            and (message.animation or message.photo or message.video or message.document)):
        message = None
    editing_rich = bool(message and message.rich_message)
    cached = _welcome_video_ids.get(bot.id)
    if editing_rich:
        banner = current_banner(message)
        banners = (banner, None) if banner else (None,)
    else:
        username = username or (await bot.me()).username
        sources = [cached] if cached else []
        if WELCOME_VIDEO_URL and WELCOME_VIDEO_URL != cached:
            sources.append(WELCOME_VIDEO_URL)
        path = ROOT / WELCOME_VIDEO_PATH
        if path.is_file():
            sources.append(FSInputFile(path))
        banners = welcome_banners(sources, username)

    for banner in banners:
        content = rich_panel(text, rows, banner, main_menu=main_menu)
        try:
            if message:
                result = await message.edit_text(rich_message=content, parse_mode=None)
            else:
                result = await bot.send_rich_message(chat_id=chat_id, rich_message=content)
            if not editing_rich and banner and banner.type == "animation" and isinstance(result, Message):
                saved = current_banner(result)
                if saved and saved.type == "animation":
                    _welcome_video_ids[bot.id] = saved.animation.media
            return result
        except TelegramNotFound:
            break
        except (TelegramBadRequest, OSError) as exc:
            reason = str(exc).lower()
            if "message is not modified" in reason:
                return
            if message and ("message can't be edited" in reason or "message to edit not found" in reason):
                return await send_panel(bot, chat_id, text, kb_rows(rows), back=None, main_menu=main_menu)
            if (not editing_rich and cached and banner and banner.type == "animation"
                    and banner.animation.media == cached and _welcome_video_ids.get(bot.id) == cached):
                _welcome_video_ids.pop(bot.id, None)
            print("Panel rejected:", type(exc).__name__, banner.type if banner else "text")

    # Compatibility for Bot API servers that do not support rich messages.
    kb = kb_rows(rows)
    if message and not editing_rich:
        try:
            return await message.edit_text(text, parse_mode="HTML", reply_markup=kb,
                                           disable_web_page_preview=True)
        except TelegramBadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                raise
            return
    if main_menu and not editing_rich:
        for source in sources:
            try:
                return await bot.send_animation(chat_id, animation=source, caption=text,
                                                parse_mode="HTML", reply_markup=kb)
            except (TelegramBadRequest, TelegramNotFound, OSError):
                continue
        return await send_card(bot, chat_id, username, text, kb)
    return await bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=kb,
                                  disable_web_page_preview=True)


async def send_welcome(bot, chat_id, username):
    return await send_panel(bot, chat_id, welcome_caption(chat_id), start_inline(username, chat_id),
                            back=None, main_menu=True, username=username)


SOURCES = {
    "ig": "Instagram", "yt": "YouTube", "share": "Поделились",
    "partner01": "Партнёр 01", "partner02": "Партнёр 02",
    "partner03": "Партнёр 03", "radar": "Product Radar",
    "catalog": "Каталоги", "site": "Сайт",
    "direct": "Без метки",
    "botdeck": "BotDeck", "tlgbot": "TlgBot", "itservices": "ИТ-сервисы",
    "vk": "ВКонтакте", "site_demo": "Сайт · пример", "site_plans": "Сайт · планы",
    **{f"clip{i:02d}": f"Ролик {i:02d}" for i in range(1, 11)},
}


def track_first_start(uid, text):
    if uid == ADMIN_ID:
        return
    args = (text or "").split()
    source = args[1] if len(args) == 2 and args[1] in SOURCES else "direct"
    if len(args) == 2 and re.fullmatch(r"plan_[A-Za-z0-9_-]{22}", args[1]):
        poll = friends.available(db, args[1][5:], int(time.time()))
        if poll and poll["creator"] != uid:
            source = "plans"
    if len(args) == 2 and args[1].startswith("p_"):
        partner = db.execute("SELECT owner_id FROM partners WHERE source=? AND enabled=1",
                             (args[1],)).fetchone()
        if partner and partner[0] != uid:
            source = args[1]
    inviter = None
    if len(args) == 2 and args[1].startswith("ref_"):
        row = db.execute("SELECT owner_id FROM invite_codes WHERE code=?",
                         (args[1][4:],)).fetchone()
        if row and row[0] not in (uid, ADMIN_ID):
            inviter = row[0]
            source = "share"
    with db:
        registration = db.execute("""
            INSERT INTO acquisition(owner_id, source, started)
            SELECT ?, ?, ?
            WHERE NOT EXISTS (SELECT 1 FROM connections WHERE owner_id=?)
              AND NOT EXISTS (SELECT 1 FROM subscriptions WHERE owner_id=?)
              AND NOT EXISTS (SELECT 1 FROM charges WHERE owner_id=?)
            ON CONFLICT(owner_id) DO NOTHING
        """, (uid, source, int(time.time()), uid, uid, uid))
        if registration.rowcount == 1:
            db.execute("INSERT OR IGNORE INTO funnel_users(owner_id) VALUES(?)", (uid,))
        if registration.rowcount == 1 and inviter is not None:
            db.execute("INSERT INTO referrals(invitee, inviter) VALUES(?,?)", (uid, inviter))


def extend_inviter(inviter, days):
    current = get_sub(inviter)
    label = current["plan"] if has_active_sub(inviter) else "bonus"
    activate_sub(inviter, label, days, commit=False)


def reward_connection(uid, now):
    """Run in the same transaction as the first enabled connection."""
    row = db.execute("SELECT inviter FROM referrals WHERE invitee=?", (uid,)).fetchone()
    if not row or row[0] in (uid, ADMIN_ID):
        return
    awarded = db.execute(
        """INSERT INTO referral_connections(invitee, days, rewarded_at)
           VALUES(?,?,?) ON CONFLICT(invitee) DO NOTHING""",
        (uid, CONNECTION_BONUS_DAYS, now),
    )
    if awarded.rowcount == 1:
        extend_inviter(row[0], CONNECTION_BONUS_DAYS)
        if vpn.ENABLED:
            vpn.referral_bonus(sys.modules[__name__], row[0])
        award_milestones(row[0], invite_stats(row[0])[1], now)


def reward_inviter(uid, plan, charge_id):
    """Called only inside the successful payment transaction."""
    days = REFERRAL_DAYS.get(plan)
    if not days or uid == ADMIN_ID:
        return
    row = db.execute("SELECT inviter FROM referrals WHERE invitee=? AND charge_id IS NULL",
                     (uid,)).fetchone()
    if not row:
        return
    inviter = row[0]
    db.execute("UPDATE referrals SET charge_id=?, days=?, rewarded_at=? WHERE invitee=?",
               (charge_id, days, int(time.time()), uid))
    if inviter == ADMIN_ID:
        db.execute("UPDATE referrals SET days=0 WHERE invitee=?", (uid,))
        return
    extend_inviter(inviter, days)


def invite_stats(uid):
    return db.execute(
        """SELECT COUNT(*), COUNT(c.invitee), COALESCE(SUM(r.days + COALESCE(c.days, 0)), 0)
           + (SELECT COALESCE(SUM(days),0) FROM milestones WHERE uid=?)
           FROM referrals r LEFT JOIN referral_connections c ON c.invitee=r.invitee
           WHERE r.inviter=?""", (uid,uid)
    ).fetchone()


async def show_invites(bot, uid, cb=None):
    username = (await bot.me()).username
    payload = invite_payload(uid)
    count, connected, days = invite_stats(uid)
    terms = (
        "У администратора бессрочный доступ. Переходы по общей ссылке видны в /traffic."
        if uid == ADMIN_ID else
        "Друг должен впервые запустить бота по твоей ссылке. "
        f"Как только он подключит бота к аккаунту в Telegram Business, "
        f"ты получишь +{CONNECTION_BONUS_DAYS} дня подписки{' и 2 дня VPN' if vpn.ENABLED else ''} без покупки. Один раз за друга.\n\n"
        "За 5, 10 и 25 подключённых друзей дополнительно +5, +14 и +30 дней соответственно.\n\n"
        "Дополнительно за его первую покупку основного тарифа\n"
        "Месяц — +7 дней · Полгода — +14 дней · Год — +30 дней\n"
        "За пробный тариф и повторные покупки дни не начисляются.\n\n"
        f"Новых пользователей — {count}\nБонусов за подключение — {connected}\nНачислено дней — {days}"
    )
    text = f"<b>🎁 Пригласить друзей</b>\n\n{terms}\n\nhttps://t.me/{username}?start={payload}"
    kb = kb_rows([[share_button(username, payload)]])
    if cb:
        return await panel(cb, text, kb)
    await send_panel(bot, uid, text, kb, username=username)


@dp.message(Command("invite"))
async def cmd_invite(msg: Message, bot: Bot):
    if msg.chat.type == "private":
        await show_invites(bot, msg.from_user.id)


async def acknowledge_navigation(cb: CallbackQuery, text=None):
    """An expired Telegram acknowledgement must not block the menu refresh."""
    try:
        await cb.answer(text)
    except TelegramBadRequest as exc:
        reason = exc.message.lower()
        if "query is too old" not in reason and "query id is invalid" not in reason:
            raise


@dp.callback_query(F.data == "invite")
async def cb_invite(cb: CallbackQuery, bot: Bot):
    await acknowledge_navigation(cb)
    if cb.message and cb.message.chat.type == "private":
        await show_invites(bot, cb.from_user.id, cb)


PARTNER_PERCENT = 20


def partner_stats(uid):
    row = db.execute("""
        SELECT p.source, COUNT(DISTINCT a.owner_id) starts,
               COUNT(DISTINCT CASE WHEN a.connected IS NOT NULL THEN a.owner_id END) connected,
               COUNT(DISTINCT c.owner_id) buyers, COALESCE(SUM(c.stars),0) stars
        FROM partners p LEFT JOIN acquisition a ON a.source=p.source
        LEFT JOIN charges c ON c.owner_id=a.owner_id
        WHERE p.owner_id=? AND p.enabled=1 GROUP BY p.source
    """, (uid,)).fetchone()
    if not row:
        return None
    return dict(row, percent=PARTNER_PERCENT, hundredths=row["stars"] * PARTNER_PERCENT)


def partner_labels(active_only=False):
    return {r[0]: f"Партнёр {r[1]}" + ("" if r[2] else " (выкл.)")
            for r in db.execute("SELECT source,owner_id,enabled FROM partners")
            if not active_only or r[2]}


@dp.message(Command("partner"))
async def cmd_partner(msg: Message, bot: Bot):
    if msg.chat.type != "private" or not msg.from_user:
        return
    uid = msg.from_user.id
    if uid == ADMIN_ID:
        args = msg.text.split()
        if (len(args) != 3 or args[1] not in ("add", "off")
                or not re.fullmatch(r"[1-9][0-9]{0,15}", args[2])
                or int(args[2]) >= 2**52 or int(args[2]) == ADMIN_ID):
            return await msg.answer("Подключить: /partner add ID\nОтключить: /partner off ID\n"
                                    "Партнёр узнает свой ID по команде /partner. Отчёт — /traffic.")
        uid = int(args[2])
        with db:
            if args[1] == "off":
                changed = db.execute("UPDATE partners SET enabled=0 WHERE owner_id=?", (uid,)).rowcount
            else:
                db.execute("""INSERT INTO partners(owner_id,source,created_at) VALUES(?,?,?)
                              ON CONFLICT(owner_id) DO UPDATE SET enabled=1""",
                           (uid, "p_" + uuid.uuid4().hex, int(time.time())))
        if args[1] == "off":
            return await msg.answer("Доступ и новые переходы отключены. История сохранена."
                                    if changed else "Партнёр не найден.")
    data = partner_stats(uid)
    if not data:
        return await msg.answer(f"Ваш Telegram ID — {uid}. Для подключения передайте его администратору.")
    link = f"https://t.me/{(await bot.me()).username}?start={data['source']}"
    whole, part = divmod(data["hundredths"], 100)
    await msg.answer(
        f"Партнёрская ссылка · {data['percent']}%\n{link}\n\n"
        f"Запуски: {data['starts']} · Подключились: {data['connected']}\n"
        f"Покупатели: {data['buyers']} · Покупки: {data['stars']} ⭐\n"
        f"Расчётная доля: {whole},{part:02d} ⭐ до сверки возвратов. "
        "Автоматических выплат нет. Условия согласуются до публикации.",
        disable_web_page_preview=True,
    )


def acquisition_report():
    return db.execute("""
        WITH payments AS (
            SELECT owner_id, SUM(stars) stars FROM charges GROUP BY owner_id
        )
        SELECT a.source, COUNT(*) starts, COUNT(a.connected) connected,
               COUNT(p.owner_id) buyers, COALESCE(SUM(p.stars),0) stars
        FROM acquisition a LEFT JOIN payments p ON p.owner_id=a.owner_id
        GROUP BY a.source ORDER BY buyers DESC, connected DESC, starts DESC
    """).fetchall()


def mark_funnel(uid, stage):
    if uid == ADMIN_ID or stage not in ("guide", "offers", "invoice"):
        return
    try:
        with db:
            db.execute(f"UPDATE funnel_users SET {stage}=? WHERE owner_id=? AND {stage} IS NULL",
                       (int(time.time()), uid))
    except sqlite3.Error as exc:
        print("Funnel unavailable", type(exc).__name__)


def game_funnel(since):
    # Same cohort as the other steps. Count people, including repeat players once.
    return db.execute("""
        SELECT count(*) players, count(CASE WHEN g.wins>0 THEN 1 END) winners,
               count(g.redemption) redeemed
        FROM game_stats g JOIN funnel_users f USING(owner_id)
        JOIN acquisition a USING(owner_id)
        WHERE a.started >= ? AND a.owner_id != ? AND g.starts>0
    """, (since, ADMIN_ID or 0)).fetchone()


def funnel_counts(since=0):
    return dict(db.execute("""
        SELECT count(*) starts, count(f.guide) guide, count(a.connected) connected,
               count(f.offers) offers, count(f.invoice) invoice,
               count(p.owner_id) buyers,
               count(CASE WHEN f.invoice <= p.last_paid THEN p.owner_id END) paid_invoice
        FROM funnel_users f JOIN acquisition a USING(owner_id)
        LEFT JOIN (SELECT owner_id, max(paid_at) last_paid FROM charges GROUP BY owner_id) p USING(owner_id)
        WHERE a.started >= ? AND a.owner_id != ?
    """, (since, ADMIN_ID or 0)).fetchone())


@dp.message(Command("funnel"))
async def cmd_funnel(msg: Message):
    if not ADMIN_ID or msg.chat.type != "private" or msg.from_user.id != ADMIN_ID:
        return
    arg = (msg.text or "").split()[1:]
    if arg and arg not in (["7"], ["30"]):
        return await msg.answer("Команды: /funnel, /funnel 7 или /funnel 30")
    days = int(arg[0]) if arg else 0
    since = int(time.time()) - days * 86400 if days else 0
    data = funnel_counts(since)
    period = f"за последние {days} дн." if days else "с запуска воронки"
    n = data["starts"]
    lines = [f"📊 Новые пользователи {period}", f"Первый запуск — {n}"]
    if n:
        for key, label in (("guide", "Открыли инструкцию"), ("connected", "Подключили чаты"),
                           ("offers", "Открыли тарифы"), ("invoice", "Создали счёт"),
                           ("buyers", "Оплатили")):
            count = data[key]
            lines.append(f"{label} — {count} ({count/n:.1%})")
        if data["invoice"]:
            lines.append(f"Из создавших счёт оплатили: {data['paid_invoice']} из {data['invoice']}")
        lines.append("Каждый учтён один раз на шаг. Проценты от запусков. Шаги можно пропускать.")
    else:
        lines.append("За этот период новых запусков пока нет.")
    players, winners, redeemed = game_funnel(since)
    lines.extend(["🎮 Поймай сообщение", f"Играли — {players} · Победили — {winners}",
                  f"Купили со скидкой — {redeemed}"])
    if not days:
        games, wins, used = db.execute("""
            SELECT coalesce(sum(starts),0),coalesce(sum(wins),0),count(redemption)
            FROM game_stats WHERE owner_id != ?
        """, (ADMIN_ID or 0,)).fetchone()
        lines.append(f"Все игроки за всё время, включая прежних пользователей — "
                     f"запусков {games}, побед {wins}, покупок со скидкой {used}.")
    lines.append("Период по дате первого запуска. /funnel 7 · /funnel 30 · /funnel")
    await msg.answer("\n".join(lines))


@dp.message(Command("traffic"))
async def cmd_traffic(msg: Message, bot: Bot):
    if not ADMIN_ID or msg.from_user.id != ADMIN_ID:
        return
    lines = ["📊 С установки обновления", "Старты / подключились / покупатели / ⭐"]
    labels = {**SOURCES, **partner_labels()}
    labels["plans"] = "Планы с друзьями"
    for row in acquisition_report():
        lines.append(f"{labels.get(row['source'], 'Без метки')} — {row['starts']} / {row['connected']} / {row['buyers']} / {row['stars']}")
    if len(lines) == 2:
        lines.append("Новых запусков пока нет.")
    name = (await bot.me()).username
    lines.append("\nСсылки для размещений")
    for code, label in SOURCES.items():
        if code != "direct":
            lines.append(f"{label} → https://t.me/{name}?start={code}")
    if WEBAPP_URL:
        lines.append(f"Сайт → {WEBAPP_URL}/")
    for offset in range(0, len(lines), 32):
        await msg.answer("\n".join(lines[offset:offset+32]), disable_web_page_preview=True)


MILESTONES = {5: 5, 10: 14, 25: 30}
THEMES = {"cosmic": 0, "black": 0, "ice": 0, "sakura": 3, "crimson": 10}


def award_milestones(uid, count, now):
    if uid == ADMIN_ID:
        return
    for goal, days in MILESTONES.items():
        if count >= goal and db.execute(
            "INSERT OR IGNORE INTO milestones VALUES(?,?,?,?)", (uid, goal, days, now)
        ).rowcount:
            extend_inviter(uid, days)


def backfill_milestones():
    with db:
        for uid, count in db.execute(
            """SELECT inviter, COUNT(*) FROM referrals JOIN referral_connections USING(invitee)
               GROUP BY inviter HAVING COUNT(*) >= 5"""
        ).fetchall():
            award_milestones(uid, count, int(time.time()))


def theme_allowed(uid, name, count):
    return isinstance(name, str) and name in THEMES and (uid == ADMIN_ID or count >= THEMES[name])


def extras(uid):
    count = invite_stats(uid)[1]
    row = db.execute("SELECT theme FROM user_themes WHERE uid=?", (uid,)).fetchone()
    return dict(
        theme=row[0] if row and theme_allowed(uid, row[0], count) else "cosmic",
        themes={name: (0 if uid == ADMIN_ID else goal) for name, goal in THEMES.items()},
        friends=count,
        milestones=MILESTONES,
        gifts=[dict(plan=k, days=PLANS[k][1], stars=PLANS[k][2]) for k in MAIN_PLANS],
    )


def gift_invoice(uid, plan):
    label, days, price = PLANS[plan]
    return dict(title="Подарок · " + label, description=f"Подписка другу на {days} дн. По одноразовой ссылке.",
                payload=f"gift:{uid}:{plan}", currency="XTR", provider_token="",
                prices=[LabeledPrice(label=label, amount=price)])


def gift_plan(payment, uid):
    for plan in MAIN_PLANS:
        if (payment.invoice_payload == f"gift:{uid}:{plan}" and payment.currency == "XTR"
                and payment.total_amount == PLANS[plan][2]):
            return plan
    return None


async def deliver_gift(msg, bot, payment):
    uid = msg.from_user.id
    plan = gift_plan(payment, uid)
    if not plan:
        return await msg.answer("Не удалось сверить подарок. Напиши /paysupport.")
    charge = payment.telegram_payment_charge_id
    with db:
        db.execute("""INSERT INTO gifts(charge,code,buyer,plan,stars,created)
                      VALUES(?,?,?,?,?,?) ON CONFLICT(charge) DO NOTHING""",
                   (charge, uuid.uuid4().hex, uid, plan, payment.total_amount, int(time.time())))
        row = db.execute("SELECT code FROM gifts WHERE charge=? AND buyer=? AND plan=? AND recipient IS NULL",
                         (charge, uid, plan)).fetchone()
    if row:
        username = (await bot.me()).username
        await msg.answer(f"🎁 Подписка на {PLANS[plan][1]} дн. оплачена! Перешли ссылку другу. "
                         f"Активировать её сможет один человек. Не публикуй ссылку.\\nhttps://t.me/{username}?start=gift_{row[0]}")


@dp.message(Command("gifts"))
async def list_gifts(msg: Message, bot: Bot):
    rows = db.execute("SELECT plan,code FROM gifts WHERE buyer=? AND recipient IS NULL ORDER BY created DESC",
                      (msg.from_user.id,)).fetchall()
    if not rows:
        return await msg.answer("Нет неиспользованных подарков.")
    username = (await bot.me()).username
    for i in range(0, len(rows), 20):
        await msg.answer("🎁 Неиспользованные подарки\\n" + "\\n".join(
            f"{PLANS[p][1]} дн. · https://t.me/{username}?start=gift_{code}" for p, code in rows[i:i+20]))


def redeem_gift(uid, code):
    if uid == ADMIN_ID:
        return None
    with db:
        row = db.execute("""UPDATE gifts SET recipient=?, redeemed=? WHERE code=? AND buyer<>?
                            AND recipient IS NULL RETURNING plan""", (uid, int(time.time()), code, uid)).fetchone()
        if row:
            return activate_sub(uid, "gift", PLANS[row[0]][1], commit=False)
    return None


@dp.callback_query(F.data.startswith("redeem:"))
async def claim_gift(cb: CallbackQuery):
    expiry = redeem_gift(cb.from_user.id, cb.data[7:])
    if not expiry:
        return await cb.answer("Подарок недоступен или уже активирован.", show_alert=True)
    await acknowledge_navigation(cb, "Подарок активирован!")
    await panel(cb, f"<b>🎁 Подарок активирован</b>\n\nПодписка до {expiry:%d.%m.%Y %H:%M}.")


def record_day(uid, event="visit"):
    pulse.mark(db, ADMIN_ID, uid, event, int(time.time()))


async def product_visit(handler, event, data):
    # Only intentional interactions with the bot, never business messages.
    msg = event.message if isinstance(event, CallbackQuery) else event
    if msg and msg.chat.type == "private" and event.from_user:
        record_day(event.from_user.id)
    return await handler(event, data)


dp.message.middleware(product_visit)
dp.callback_query.middleware(product_visit)


def daily_text(day):
    private_labels = {key: "Партнёрская ссылка" for key in partner_labels()}
    private_labels["plans"] = "Планы с друзьями"
    return pulse.report(db, ADMIN_ID, day, {**SOURCES, **private_labels})


@dp.message(Command("daily"))
async def cmd_daily(msg: Message):
    if not ADMIN_ID or msg.from_user.id != ADMIN_ID or msg.chat.type != "private":
        return
    args = msg.text.split()[1:]
    if args in (["on"], ["off"]):
        with db:
            db.execute("UPDATE daily_config SET enabled=? WHERE id=1", (int(args == ["on"]),))
    elif args and args != ["yesterday"]:
        return await msg.answer("/daily · /daily yesterday · /daily on · /daily off")
    day = pulse.midnight(time.time())
    if args == ["yesterday"]:
        day -= pulse.DAY
    await msg.answer(daily_text(day))


async def daily_delivery(bot, now):
    if not ADMIN_ID:
        return
    today = pulse.midnight(now)
    enabled, last, since = db.execute("SELECT enabled,last_sent,since FROM daily_config WHERE id=1").fetchone()
    if not enabled or now < today + 36000 or since >= today or last >= today:
        return
    await bot.send_message(ADMIN_ID, daily_text(today - pulse.DAY))
    with db:
        db.execute("UPDATE daily_config SET last_sent=? WHERE id=1", (today,))


def kb_rows(rows):
    return InlineKeyboardMarkup(inline_keyboard=rows)


def plans_view(uid):
    rows = [nav(title, "newplan:" + key) for key, (title, _) in friends.TOPICS.items()]
    for code, topic, closed in friends.owned(db, uid, int(time.time())):
        label = "Итоги" if closed else "Мой опрос"
        rows.append(nav(f"{label} · {friends.TOPICS[topic][0]} · {code[:4]}", "plan:" + code))
    rows.append(nav("‹ Главное меню", "home"))
    return ("<b>🎲 Планы с друзьями</b>\n\nВыбери вопрос и отправь ссылку в чат. "
            "Голосовать может любой, у кого есть ссылка. Имена в результатах скрыты.\n\n"
            "Опрос действует 24 часа. До трёх новых опросов за сутки. Чаты подключать не нужно.",
            kb_rows(rows))


def poll_view(item):
    code = item["code"]
    total = sum(item["counts"])
    end = datetime.fromtimestamp(item["expires"], pulse.MSK)
    lines = ["<b>" + item["question"] + "</b>", f"Голосов — {total} · до {end:%d.%m %H:%M} МСК"]
    if item["result"]:
        lines.append(item["result"])
    rows = []
    for index, (label, count) in enumerate(zip(item["answers"], item["counts"])):
        marked = "✓ " if item["mine"] == index else ""
        if item["closed"]:
            lines.append(f"{marked}{label} — {count}")
        else:
            rows.append(nav(f"{marked}{label}  ·  {count}", f"vote:{code}:{index}"))
    if item["closed"]:
        lines.insert(1, "Голосование завершено")
    else:
        lines.append("Имена скрыты. Для подсчёта бот хранит твой ID и выбор до очистки опроса через сутки.")
        if item["mine"] is not None:
            rows.append(nav("Убрать мой голос", "undo:" + code))
        rows.append([InlineKeyboardButton(text="↗ В чат с друзьями", url=item["share"])])
        rows.append(nav("↻ Обновить результат", "plan:" + code))
        if item["owner"]:
            rows.append(nav("Завершить голосование", "finish:" + code))
    rows.extend([nav("🎲 Мои планы", "plans"), nav("‹ Главное меню", "home")])
    return "\n\n".join(lines), kb_rows(rows)


@dp.message(Command("plans"))
async def cmd_plans(msg: Message):
    await send_panel(msg.bot, msg.chat.id, *plans_view(msg.from_user.id))


async def open_plan(msg, bot, code):
    uid = msg.from_user.id
    try:
        item = friends.view(db, uid, code, int(time.time()), (await bot.me()).username)
    except ValueError as exc:
        return await send_panel(bot, msg.chat.id, esc(str(exc)), kb_rows([nav("Мои планы", "plans")]))
    if not item["owner"]:
        record_day(uid, "joined")
    return await send_panel(bot, msg.chat.id, *poll_view(item))


@dp.callback_query(F.data == "plans")
async def show_plans(cb: CallbackQuery):
    await acknowledge_navigation(cb)
    await panel(cb, *plans_view(cb.from_user.id), back=None)


@dp.callback_query(F.data.regexp(r"^(newplan|plan|vote|undo|finish|close):"))
async def plan_callback(cb: CallbackQuery, bot: Bot):
    uid = cb.from_user.id
    action, key, *args = cb.data.split(":")
    now = int(time.time())
    username = (await bot.me()).username
    try:
        if action == "newplan":
            key = friends.create(db, uid, key, now)
            record_day(uid, "created")
        if action == "vote" and (len(args) != 1 or args[0] not in ("0", "1", "2", "3")):
            raise ValueError("Такого варианта нет.")
        item = friends.view(db, uid, key, now, username,
                            action if action in ("vote", "undo", "close") else "show",
                            int(args[0]) if action == "vote" else None)
        if action == "finish" and item["owner"] and not item["closed"]:
            await acknowledge_navigation(cb)
            return await panel(cb, "Завершить голосование? Менять ответы больше не получится.",
                               kb_rows([nav("Да, завершить", "close:" + key),
                                        nav("Вернуться", "plan:" + key)]), back=None)
        if action == "vote":
            record_day(uid, "voted")
    except ValueError as exc:
        return await cb.answer(str(exc), show_alert=True)
    await acknowledge_navigation(cb)
    await panel(cb, *poll_view(item), back=None)


def demo_view(edited):
    text = "<b>Демо · вымышленный чат</b>\n\n"
    if edited:
        text += ("✏️ Время поменялось\nБыло — «У кино в 18:00»\nСтало — «У кино в 19:00»\n\n"
                 "Так журнал показывает правку в заранее подключённом чате.")
    else:
        text += "🍿 Саша\n«У кино в 18:00»\n\nНажми кнопку, чтобы Саша перенёс встречу на час."
    return text, kb_rows([nav("Ещё раз", "demo") if edited else nav("Перенести встречу", "demo_edit"),
                          nav("🔐 Что сохраняется", "privacy"), nav("‹ Главное меню", "home")])


@dp.callback_query(F.data.in_({"demo", "demo_edit"}))
async def show_demo(cb: CallbackQuery):
    await acknowledge_navigation(cb)
    edited = cb.data == "demo_edit"
    if edited:
        record_day(cb.from_user.id, "demo")
    await panel(cb, *demo_view(edited), back=None)


def retention_note(uid):
    days = preferences(uid)["keep_days"]
    return f"Автоочистка журнала через {days} дн." if days else "Автоочистка журнала выключена."


def privacy_view(uid):
    text = ("<b>🔐 Приватность</b>\n\n"
            "Планы и демо работают без доступа к переписке. Для опроса сохраняются ID автора, "
            "ID участников и их ответы. Имена не показываются. Через сутки опрос недоступен, "
            "записи удаляются при ближайшей проверке.\n\n"
            "Журнал хранит тексты, данные отправителей, время, ID чатов и сообщений и доступные вложения "
            "для уведомлений о правках и удалениях. Выбирай только чаты с согласием собеседников. "
            "Отключить доступ можно в настройках Telegram → Автоматизация чатов.\n\n"
            + retention_note(uid) + " Без неё записи остаются до ручной очистки. "
            "Проверка каждые 15 минут. Очистка не удаляет уже доставленные в Telegram сообщения.\n\n"
            "В счётчиках действий за последние 8 дней хранятся ID, день и тип действия без переписки. "
            "Первый запуск и источник учитываются отдельно.")
    rows = [[InlineKeyboardButton(text=f"{d} дн.", callback_data=f"retain:{d}") for d in (7, 30, 90)],
            nav("Выключить автоочистку", "retain:0"), nav("🧹 Очистить журнал", "menu_clear"),
            nav("‹ Главное меню", "home")]
    return text, kb_rows(rows)


@dp.message(Command("privacy"))
async def cmd_privacy(msg: Message):
    await send_panel(msg.bot, msg.chat.id, *privacy_view(msg.from_user.id))


@dp.callback_query(F.data == "privacy")
async def show_privacy(cb: CallbackQuery):
    await acknowledge_navigation(cb)
    await panel(cb, *privacy_view(cb.from_user.id), back=None)


def set_retention(uid, days):
    if type(days) is not int or days not in (0, 7, 30, 90):
        raise ValueError("Некорректный срок")
    with db:
        db.execute("""INSERT INTO journal_preferences(owner_id,keep_days) VALUES(?,?)
            ON CONFLICT(owner_id) DO UPDATE SET keep_days=excluded.keep_days""", (uid, days))


@dp.callback_query(F.data.regexp(r"^(retain|keep):(0|7|30|90)$"))
async def change_retention(cb: CallbackQuery):
    uid = cb.from_user.id
    action, arg = cb.data.split(":")
    days = int(arg)
    await acknowledge_navigation(cb)
    if action == "retain":
        warning = (f"Записи журнала и файлы старше {days} дн. будут удаляться "
                   "безвозвратно. Продолжить?" if days else "Выключить автоочистку? Удалённое не восстановится.")
        return await panel(cb, warning, kb_rows([nav("Подтвердить", f"keep:{days}"),
                                                nav("Отменить", "privacy")]), back=None)
    set_retention(uid, days)
    await panel(cb, *privacy_view(uid), back=None)


@dp.message(Command("start"))
async def cmd_start(msg: Message, bot: Bot):
    try:
        if msg.chat.type == "private":
            track_first_start(msg.from_user.id, msg.text)
    except sqlite3.Error as exc:
        print("Attribution unavailable", type(exc).__name__)
    args = (msg.text or "").split()
    if len(args) == 2 and args[1].startswith("plan_"):
        return await open_plan(msg, bot, args[1][5:])
    if len(args) == 2 and (args[1] == "site_plans" or re.fullmatch(r"clip(?:0[1-9]|10)", args[1])):
        return await cmd_plans(msg)
    if len(args) == 2 and args[1] == "site_demo":
        return await send_panel(bot, msg.chat.id, *demo_view(False))
    if len(args) == 2 and args[1].startswith("gift_"):
        code = args[1][5:]
        gift = db.execute("SELECT buyer,plan FROM gifts WHERE code=? AND recipient IS NULL", (code,)).fetchone()
        if not gift:
            return await send_panel(bot, msg.chat.id, "Ссылка недействительна или подарок уже активирован.")
        if gift[0] == msg.from_user.id:
            return await send_panel(bot, msg.chat.id, "Перешли ссылку другу. Получить её снова можно через /gifts.")
        if msg.from_user.id == ADMIN_ID:
            return await send_panel(bot, msg.chat.id, "У тебя уже бессрочный доступ. Подарок не использован.")
        return await send_panel(bot, msg.chat.id, f"🎁 Тебе подарили {PLANS[gift[1]][1]} дней Ultra Modex!",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[nav("Получить подарок", "redeem:" + code)]))
    await send_welcome(bot, msg.chat.id, (await bot.me()).username)



@dp.callback_query(F.data == "welcome")
async def replay(cb: CallbackQuery, bot: Bot):
    await acknowledge_navigation(cb)
    await panel(cb, *demo_view(False), back=None)


@dp.callback_query(F.data == "copy_username")
async def cb_copy_username(cb: CallbackQuery, bot: Bot):
    me = await bot.get_me()
    await cb.answer(f"@{me.username}", show_alert=True)


@dp.message(Command("help"))
async def cmd_help(msg: Message, bot: Bot):
    username = (await bot.me()).username
    mark_funnel(msg.from_user.id, "guide")
    await send_panel(bot, msg.chat.id, instructions(username), help_inline(username), username=username)


def instructions(username):
    return (
        "<b>Планы с друзьями</b>\nОткрой /plans, выбери вопрос и отправь ссылку в свой чат. "
        "Голос можно изменить. Опрос живёт сутки."
        "\n\n<b>Журнал</b>\nСначала согласуй сохранение переписки с собеседниками. "
        "Проверь срок хранения в /privacy."
        f"\n1. Открой настройки Telegram → «Автоматизация чатов».\n2. Добавь <code>@{username}</code> "
        "и выбери только нужные чаты.\n3. Открой /menu → Настройки → Статус."
        "\n\nСтарая переписка не появится. Защищённые вложения пропускаются."
    )


@dp.callback_query(F.data == "full_help")
async def cb_full_help(cb: CallbackQuery, bot: Bot):
    await acknowledge_navigation(cb)
    mark_funnel(cb.from_user.id, "guide")
    name = (await bot.me()).username
    await panel(cb, instructions(name), help_inline(name))


@dp.message(Command("paysupport"))
async def payment_help(msg: Message):
    await send_panel(msg.bot, msg.chat.id,
        "По вопросам оплаты напишите в поддержку. Укажите дату, сумму и номер операции из квитанции Stars.",
        help_inline())


@dp.callback_query(F.data == "skip_msg")
async def cb_skip_msg(cb: CallbackQuery):
    try:
        await cb.message.delete()
    except Exception:
        pass
    await cb.answer()


@dp.message(F.text == "Меню")
@dp.message(Command("menu"))
async def cmd_menu(msg: Message):
    if msg.chat.type != "private":
        return
    await send_welcome(msg.bot, msg.chat.id, (await msg.bot.me()).username)


@dp.callback_query(F.data == "menu_status")
async def cb_status(cb: CallbackQuery):
    await acknowledge_navigation(cb)
    uid = cb.from_user.id
    total, deleted = stats_for_owner(uid)
    conns = db.execute(
        "SELECT conn_id, enabled, log_own FROM connections WHERE owner_id=?", (uid,)
    ).fetchall()
    conn_lines = (
        "\n".join(
            f"• <code>{esc(c['conn_id'][:45])}</code> — {'вкл' if c['enabled'] else 'выкл'}"
            for c in conns[:6]
        )
        or "(нет подключений)"
    )
    if ADMIN_ID and uid == ADMIN_ID:
        sub = "админ-доступ (бесплатно)"
    else:
        sub = "активна" if has_active_sub(uid) else "нет"
    text = (
        f"<b>📊 Статус</b>\n"
        f"Сообщений в базе: <b>{total}</b>\n"
        f"Удалено зафиксировано: <b>{deleted}</b>\n"
        f"Логирование моих действий: "
        f"<b>{'ВКЛ' if get_log_own(uid) else 'ВЫКЛ'}</b>\n"
        f"Подписка: <b>{sub}</b>\n"
        f"Подключения:\n{conn_lines}"
    )
    await panel(cb, text, back="journal")


@dp.callback_query(F.data == "menu_last")
async def cb_last(cb: CallbackQuery):
    await acknowledge_navigation(cb)
    uid = cb.from_user.id
    rows = db.execute(
        "SELECT chat_id, message_id, username, text, media_type, deleted "
        "FROM messages WHERE owner_id=? ORDER BY rowid DESC LIMIT 10",
        (uid,),
    ).fetchall()
    if not rows:
        out = "<b>🕘 События</b>\n\nПока пусто."
    else:
        lines = []
        for r in rows:
            flag = "🗑" if r["deleted"] else ("🖼" if r["media_type"] else "💬")
            preview = (r["text"] or f"[{r['media_type'] or 'текст'}]")[:20].replace(
                "\n", " "
            )
            lines.append(
                f"{flag} {esc((r['username'] or str(r['chat_id']))[:18])} "
                f"#{r['message_id']}: {esc(preview)}"
            )
        out = "<b>🕘 Последние 10 событий</b>\n" + "\n".join(lines)
    await panel(cb, out, back="journal")


@dp.callback_query(F.data == "toggle_log_own")
async def cb_toggle_log_own(cb: CallbackQuery):
    uid = cb.from_user.id
    if not get_user_chat(uid):
        return await cb.answer("Сначала подключите бота", show_alert=True)
    new_val = not get_log_own(uid)
    set_log_own(uid, new_val)
    await acknowledge_navigation(cb, f"Мои правки и удаления · {'ВКЛ' if new_val else 'ВЫКЛ'}")
    await panel(cb, "<b>📊 Журнал и настройки</b>", menu_inline(uid), None)


@dp.callback_query(F.data == "menu_clear")
async def ask_clear(cb: CallbackQuery):
    await acknowledge_navigation(cb)
    await panel(cb,
        "Удалить весь журнал и сохранённые файлы? Подписка останется.",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="Удалить журнал", callback_data="confirm_clear"
                    ),
                    InlineKeyboardButton(text="Отмена", callback_data="journal"),
                ]
            ]
        ),
        back=None,
    )


@dp.callback_query(F.data == "confirm_clear")
async def cb_clear(cb: CallbackQuery):
    uid = cb.from_user.id
    rows = db.execute(
        "SELECT file_path FROM messages WHERE owner_id=? AND file_path IS NOT NULL",
        (uid,),
    ).fetchall()
    for row in rows:
        path = row["file_path"]
        if (
            path
            and path != PROTECTED_SENTINEL
            and Path(path).resolve().parent == Path(MEDIA_DIR).resolve()
            and os.path.isfile(path)
        ):
            try:
                os.remove(path)
            except OSError as exc:
                print("media cleanup error:", exc)
    db.execute("DELETE FROM messages WHERE owner_id=?", (uid,))
    db.commit()
    await acknowledge_navigation(cb)
    await panel(cb, "🧹 Журнал очищен.", back="journal")


# ---------- подписка: меню и оплата ----------


GAME_LEVELS = {
    "easy": dict(label="Легко", goal=20, percent=20, lifetime=1700),
    "medium": dict(label="Средне", goal=22, percent=25, lifetime=1200),
    "hard": dict(label="Сложно", goal=24, percent=30, lifetime=850),
}
GAME_GOAL = GAME_LEVELS["easy"]["goal"]
MAIN_PLANS = ("month", "half", "year")


def game_status(uid):
    row = db.execute("SELECT best, wins, redemption, discount FROM game_stats WHERE owner_id=?", (uid,)).fetchone()
    paid = db.execute("SELECT 1 FROM charges WHERE owner_id=? AND plan IN ('month','half','year') LIMIT 1",
                      (uid,)).fetchone()
    sub = get_sub(uid)
    if uid == ADMIN_ID:
        reward = "admin"
    elif row and row["redemption"]:
        reward = "used"
    elif paid or (sub and sub["plan"] in MAIN_PLANS):
        reward = "ineligible"
    elif row and row["wins"]:
        reward = "ready"
    else:
        reward = "available"
    return dict(best=row["best"] if row else 0, reward=reward, goal=GAME_GOAL,
                discount=row["discount"] if reward == "ready" else 0, levels=GAME_LEVELS)


def game_start(uid):
    with db:
        db.execute("""INSERT INTO game_stats(owner_id,starts) VALUES(?,1)
                      ON CONFLICT(owner_id) DO UPDATE SET starts=starts+1""", (uid,))


def game_finish(uid, score, level="easy"):
    rules = GAME_LEVELS[level]
    won = score >= rules["goal"]
    with db:
        db.execute("""UPDATE game_stats SET best=max(best,?), wins=wins+?,
                   discount=max(discount,?) WHERE owner_id=?""",
                   (score, int(won), rules["percent"] if won else 0, uid))
    status = game_status(uid)
    status.update(score=score, won=won, goal=rules["goal"])
    return status


def game_price(plan, percent):
    # Round the price down to whole Stars in the player's favour.
    return PLANS[plan][2] * (100 - percent) // 100


def plan_price(plan, game):
    if plan in MAIN_PLANS and game["reward"] == "ready":
        return game_price(plan, game["discount"])
    return PLANS[plan][2]


async def show_sub_menu(bot: Bot, chat_id: int, uid: int, cb=None):
    mark_funnel(uid, "offers")
    lines = [USP, ""]
    kb = []
    if uid == ADMIN_ID:
        lines.append("💎 <b>Админ-доступ</b> · бесплатно, без срока")
    else:
        active = has_active_sub(uid)
        lines.append(
            "💎 Standard до " + get_sub(uid)["expires_at"].replace("T", " ")
            if active
            else "💎 Standard не активен"
        )
        lines.append(
            "Одноразовые медиа · разовая оплата без автопродления. Срок добавляется к остатку."
        )
        game = game_status(uid)
        if game["reward"] == "ready":
            lines.append(f"🎮 Скидка {game['discount']}% учтена в ценах основных тарифов. Действует на одну покупку.")
        for plan, (label, days, _) in PLANS.items():
            price = plan_price(plan, game)
            if plan == "trial" and not is_trial_available(uid):
                continue
            kb.append(
                [
                    InlineKeyboardButton(
                        text=f"{label} · {days} дн. · {price} ⭐",
                        callback_data=f"buy_{plan}",
                    )
                ]
            )
    if vpn.ENABLED:
        lines.append("\nVPN и Premium доступны отдельно через /vpn.")
        label = "🎁 VPN · 3 дня бесплатно" if vpn.status(sys.modules[__name__], uid)["free_available"] else "🌐 VPN и Premium"
        kb.insert(0, nav(label, "vpn_menu"))
    kb.append(nav("🎟 Промокод", "promo_help"))
    kb.extend(app_rows())
    kb.append([support_button()])
    text = "\n".join(lines)
    if cb:
        return await panel(cb, text, kb_rows(kb))
    await send_panel(bot, chat_id, text, kb_rows(kb))


def vpn_menu(uid):
    info = vpn.status(sys.modules[__name__], uid)
    if not info:
        return "VPN временно недоступен.", None
    vpn.track_open(sys.modules[__name__], uid)
    lines = ["<b>🌐 Ultra Modex VPN · Польша</b>", "", "До 3 устройств · без автопродления"]
    rows = []
    if info["free_available"]:
        lines.append("🎁 Попробуй VPN на 72 часа без оплаты. Срок начнётся по нажатию.")
        rows.append(nav("🎁 Активировать 3 дня VPN", "vpn_free"))
    if info["active"] or info["admin"]:
        lines.append("Админ-доступ" if info["admin"] else
                     "VPN до " + datetime.fromtimestamp(info["expires"]).strftime("%d.%m.%Y %H:%M"))
        if info["pending"]:
            lines.append("Готовим доступ. Сообщим, когда он будет готов.")
        rows.append(nav("🔑 Получить ссылку VPN", "vpn_link"))
    if info["offers"]:
        lines.extend(["", "Premium добавляет дни к VPN и Standard отдельно.",
                      "7 дней — один раз на выбор для VPN или Premium."])
        for product, label in vpn.PRODUCTS.items():
            for offer in info["offers"]:
                if offer["product"] == product:
                    rows.append(nav(f"{label} · {offer['days']} дн. · {offer['price']} ⭐",
                                    "order:"+offer["id"]))
    rows.append([InlineKeyboardButton(text="‹ Standard", callback_data="sub_menu"),
                 InlineKeyboardButton(text="Главное меню", callback_data="home")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


@dp.message(Command("vpn"))
async def cmd_vpn(msg: Message):
    if msg.chat.type == "private":
        await send_panel(msg.bot, msg.chat.id, *vpn_menu(msg.from_user.id))


@dp.callback_query(F.data.in_({"vpn_menu", "vpn_link", "vpn_free"}) | F.data.startswith("order:"))
async def vpn_callback(cb: CallbackQuery, bot: Bot):
    uid = cb.from_user.id
    core = sys.modules[__name__]
    if not cb.message or cb.message.chat.id != uid or not vpn.ENABLED:
        return await cb.answer("Открой /vpn в личном чате с ботом.")
    if cb.data == "vpn_free":
        granted = vpn.claim_free(core, uid)
        await acknowledge_navigation(cb, "VPN на 3 дня активирован!" if granted else "Бесплатный период уже недоступен.")
        text, kb = vpn_menu(uid)
        return await panel(cb, text, kb, back=None)
    if cb.data == "vpn_menu":
        await acknowledge_navigation(cb)
        text, kb = vpn_menu(uid)
        return await panel(cb, text, kb, back=None)
    await cb.answer()
    if cb.data == "vpn_link":
        try:
            item = await vpn.details(core, uid)
        except Exception:
            return await bot.send_message(uid, "Ссылка пока недоступна. Проверь /vpn через минуту или напиши /paysupport.")
        return await bot.send_message(uid, "Личная ссылка для Happ или INCY. Не передавай её другим.\n<code>" +
            html.escape(item["link"]) + "</code>", parse_mode="HTML", protect_content=True,
            disable_web_page_preview=True)
    plan = cb.data.removeprefix("order:")
    if vpn.available(core, uid, plan):
        await bot.send_invoice(chat_id=uid, **vpn.invoice(core, uid, plan))
        mark_funnel(uid, "invoice")
        return
    text, kb = vpn_menu(uid)
    await panel(cb, text, kb, back=None)


@dp.message(Command("subscribe"))
async def cmd_subscribe(msg: Message, bot: Bot):
    if msg.chat.type != "private":
        return
    await show_sub_menu(bot, msg.chat.id, msg.from_user.id)


@dp.callback_query(F.data == "sub_menu")
async def cb_sub_menu(cb: CallbackQuery, bot: Bot):
    await acknowledge_navigation(cb)
    await show_sub_menu(bot, cb.message.chat.id, cb.from_user.id, cb)


def can_buy(uid, plan):
    return (
        uid != ADMIN_ID
        and isinstance(plan, str)
        and plan in PLANS
        and (plan != "trial" or is_trial_available(uid))
    )


def invoice_args(owner_id, plan):
    label, days, regular = PLANS[plan]
    game = game_status(owner_id)
    price = plan_price(plan, game)
    suffix = f":game{game['discount']}" if price != regular else ""
    return dict(
        title=f"Ultra Modex · {label}",
        description=f"Одноразовые медиа · {days} дн. Без автопродления.",
        payload=f"{plan}:{owner_id}{suffix}",
        currency="XTR",
        provider_token="",
        prices=[LabeledPrice(label=label, amount=price)],
    )


async def send_invoice_for(bot: Bot, chat_id: int, owner_id: int, plan: str):
    if not can_buy(owner_id, plan):
        return await show_sub_menu(bot, chat_id, owner_id)
    await bot.send_invoice(chat_id=chat_id, **invoice_args(owner_id, plan))
    mark_funnel(owner_id, "invoice")


@dp.callback_query(F.data == "buy_trial")
async def cb_buy_trial(cb: CallbackQuery, bot: Bot):
    uid = cb.from_user.id
    if not is_trial_available(uid):
        await cb.answer("Пробный тариф уже использован", show_alert=True)
        return
    await send_invoice_for(bot, cb.message.chat.id, uid, "trial")
    await cb.answer()


@dp.callback_query(F.data == "buy_month")
async def cb_buy_month(cb: CallbackQuery, bot: Bot):
    await send_invoice_for(bot, cb.message.chat.id, cb.from_user.id, "month")
    await cb.answer()


@dp.callback_query(F.data == "buy_half")
async def cb_buy_half(cb: CallbackQuery, bot: Bot):
    await send_invoice_for(bot, cb.message.chat.id, cb.from_user.id, "half")
    await cb.answer()


@dp.callback_query(F.data == "buy_year")
async def cb_buy_year(cb: CallbackQuery, bot: Bot):
    await send_invoice_for(bot, cb.message.chat.id, cb.from_user.id, "year")
    await cb.answer()


def payment_plan(payment, uid):
    plan = payment.invoice_payload.partition(":")[0]
    if plan not in PLANS or payment.currency != "XTR":
        return None
    if payment.invoice_payload == f"{plan}:{uid}" and payment.total_amount == PLANS[plan][2]:
        return plan
    if plan in MAIN_PLANS:
        for rules in GAME_LEVELS.values():
            percent = rules["percent"]
            if (payment.invoice_payload == f"{plan}:{uid}:game{percent}"
                    and payment.total_amount == game_price(plan, percent)):
                return plan
    return None


def reserve_checkout(uid, query_id, trial):
    now = int(time.time())
    table = "trial_reservations" if trial else "game_checkout"
    return db.execute(f"""INSERT INTO {table} VALUES(?,?,?)
        ON CONFLICT(owner_id) DO UPDATE SET query_id=excluded.query_id,until_ts=excluded.until_ts
        WHERE until_ts<=? OR query_id=excluded.query_id""",
        (uid, query_id, now+300, now)).rowcount == 1


@dp.pre_checkout_query()
async def pre_checkout(q: PreCheckoutQuery, bot: Bot):
    uid = q.from_user.id
    if q.invoice_payload.startswith(("vpn_", "premium_")):
        valid = vpn.checkout(sys.modules[__name__], uid, q)
        return await bot.answer_pre_checkout_query(q.id, ok=valid,
            error_message=None if valid else "Тариф недоступен. Обнови /vpn.")
    if q.invoice_payload.startswith("gift:"):
        valid = bool(gift_plan(q, uid))
        return await bot.answer_pre_checkout_query(q.id, ok=valid,
            error_message=None if valid else "Проверь сумму и создай новый счёт.")
    plan = payment_plan(q, uid)
    ok = can_buy(uid, plan)
    if ok:
        with db:
            if plan == "trial":
                ok = reserve_checkout(uid, q.id, True)
            else:
                status = game_status(uid)
                ok = q.total_amount == plan_price(plan, status)
                if ok and status["reward"] in ("available", "ready"):
                    ok = reserve_checkout(uid, q.id, False)
    await bot.answer_pre_checkout_query(
        q.id,
        ok=ok,
        error_message=None
        if ok
        else "Счёт недоступен. Обновите /subscribe. После отмены оплаты подождите до 5 минут.",
    )


@dp.message(F.successful_payment)
async def on_payment(msg: Message, bot: Bot):
    sp: SuccessfulPayment = msg.successful_payment
    uid = msg.from_user.id
    if sp.invoice_payload.startswith(("vpn_", "premium_")):
        result = vpn.record(sys.modules[__name__], uid, sp)
        if result == "duplicate":
            return
        if result == "refund":
            try:
                await bot.refund_star_payment(user_id=uid, telegram_payment_charge_id=sp.telegram_payment_charge_id)
                return await msg.answer("Пробный VPN уже использован. Платёж возвращён.")
            except TelegramAPIError:
                return await msg.answer("Для возврата повторной оплаты напиши /paysupport.")
        if result != "paid":
            return await msg.answer("Не удалось сверить платёж. Напиши /paysupport.")
        return await msg.answer("✅ Платёж получен. Готовим VPN. Статус и ссылка — /vpn.")
    if sp.invoice_payload.startswith("gift:"):
        return await deliver_gift(msg, bot, sp)
    plan = payment_plan(sp, uid)
    if not plan:
        return await msg.answer(
            "Не удалось сверить платёж. Сохраните квитанцию и обратитесь в /paysupport."
        )
    with db:
        discounted = sp.invoice_payload != f"{plan}:{uid}"
        # A player may improve the discount after an earlier checkout was approved.
        invalid_reward = discounted and int(sp.invoice_payload.split(":game")[1]) > game_status(uid)["discount"]
        inserted = db.execute(
            "INSERT INTO charges VALUES(?,?,?,?,?) ON CONFLICT(charge_id) DO NOTHING",
            (
                sp.telegram_payment_charge_id,
                uid,
                plan,
                sp.total_amount,
                int(time.time()),
            ),
        ).rowcount
        if not inserted:
            return
        duplicate_trial = plan == "trial" and bool(
            get_sub(uid) and get_sub(uid)["trial_used"]
        )
        if duplicate_trial or invalid_reward:
            db.execute(
                "DELETE FROM charges WHERE charge_id=?",
                (sp.telegram_payment_charge_id,),
            )
        else:
            exp = activate_sub(uid, plan, PLANS[plan][1], plan == "trial", commit=False)
            reward_inviter(uid, plan, sp.telegram_payment_charge_id)
            if discounted:
                db.execute("UPDATE game_stats SET redemption=? WHERE owner_id=?",
                           (sp.telegram_payment_charge_id, uid))
            if plan == "trial":
                db.execute("DELETE FROM trial_reservations WHERE owner_id=?", (uid,))
            else:
                db.execute("DELETE FROM game_checkout WHERE owner_id=?", (uid,))
    if duplicate_trial or invalid_reward:
        reason = "Пробный тариф уже использован." if duplicate_trial else "Скидка недоступна."
        try:
            await bot.refund_star_payment(
                user_id=uid, telegram_payment_charge_id=sp.telegram_payment_charge_id
            )
        except TelegramAPIError:
            return await msg.answer(
                reason + " Для возврата свяжитесь с /paysupport."
            )
        return await msg.answer(
            reason + " Платёж возвращён."
        )
    await msg.answer(f"✅ {PLANS[plan][0]} · подписка до {exp:%d.%m.%Y %H:%M}.")


# ---------- админ: статистика и ручное управление ----------


def promo_action(uid, args):
    admin = bool(ADMIN_ID and uid == ADMIN_ID)
    if admin and not args:
        rows = db.execute("""SELECT p.code,p.days,p.cap,p.enabled,count(u.uid)
            FROM promo_codes p LEFT JOIN promo_uses u ON p.code=u.code
            GROUP BY p.code ORDER BY p.rowid DESC LIMIT 25""")
        return "\n".join(["Создать: /promo START3 3 50 (код, дни, лимит)",
                          "Отключить: /promo START3 off", "Последние 25 кодов:"] +
                         [f"{c} · {d} дн. · {n}/{cap}" + ("" if on else " · отключён")
                          for c,d,cap,on,n in rows])
    if not args or not re.fullmatch(r"[a-zA-Z0-9_-]{3,32}", args[0]):
        return "Введите /promo КОД (3–32 символа: латиница, цифры, _ или -)."
    code = args[0].upper()
    with db:
        db.execute("BEGIN IMMEDIATE")
        if admin:
            if len(args)==2 and args[1].lower()=="off":
                changed = db.execute("UPDATE promo_codes SET enabled=0 WHERE code=?", (code,))
                return "Код отключён." if changed.rowcount else "Код не найден."
            if len(args)!=3 or not all(re.fullmatch("[1-9][0-9]{0,5}", s) for s in args[1:]) or int(args[1])>365:
                return "Пример: /promo START3 3 50. Дни 1–365, лимит 1–999999."
            created = db.execute("INSERT OR IGNORE INTO promo_codes VALUES(?,?,?,1)",
                                 (code,int(args[1]),int(args[2])))
            return f"Создан /promo {code} · {args[1]} дн. · лимит {args[2]}" if created.rowcount else "Код уже существует."
        if len(args)!=1:
            return "Используйте /promo КОД"
        row = db.execute("SELECT days,cap FROM promo_codes WHERE code=? AND enabled=1",(code,)).fetchone()
        if not row:
            return "Промокод не найден или отключён."
        if db.execute("SELECT 1 FROM promo_uses WHERE code=? AND uid=?", (code,uid)).fetchone():
            return "Вы уже использовали этот код."
        if db.execute("SELECT count(*) FROM promo_uses WHERE code=?", (code,)).fetchone()[0]>=row[1]:
            return "Лимит активаций исчерпан."
        db.execute("INSERT INTO promo_uses VALUES(?,?,?)",(code,uid,int(time.time())))
        extend_inviter(uid,row[0])
        return f"✅ +{row[0]} дн. Подписка до {datetime.fromisoformat(get_sub(uid)['expires_at']):%d.%m.%Y %H:%M}."


@dp.message(Command("promo"))
async def cmd_promo(msg: Message):
    if msg.chat.type == "private" and msg.from_user:
        result = promo_action(msg.from_user.id, msg.text.split()[1:])
        if msg.from_user.id == ADMIN_ID:
            return await msg.answer(result, parse_mode=None)
        await send_panel(msg.bot, msg.chat.id, esc(result), kb_rows([nav("💎 Подписка", "sub_menu")]))


def stats_summary():
    since = int(time.time()) - 86400
    starts, recent, connected = db.execute(
        "SELECT count(*),coalesce(sum(started>=?),0),count(connected) FROM acquisition", (since,)
    ).fetchone()
    sales, buyers, stars, today = db.execute(
        "SELECT count(*),count(DISTINCT owner_id),coalesce(sum(stars),0),coalesce(sum(paid_at>=?),0) FROM charges",
        (since,)).fetchone()
    subs = db.execute("SELECT count(*) FROM subscriptions WHERE owner_id<>? AND expires_at>?",
                      (ADMIN_ID,datetime.now().isoformat())).fetchone()[0]
    uses = db.execute("SELECT count(*) FROM promo_uses").fetchone()[0]
    return [f"Первые запуски с начала учёта: {starts} (24 ч: {recent})",
            f"Из них подключились: {connected}",
            f"Активные подписки с бонусами и пробными: {subs}",
            f"Покупки: {sales} (24 ч: {today}) · покупателей: {buyers}",
            f"Получено до вычетов: {stars} ⭐",
            f"Активации промокодов: {uses} · /promo"]


@dp.message(Command("vpnstats"))
async def cmd_vpnstats(msg: Message):
    if ADMIN_ID and msg.chat.type == "private" and msg.from_user.id == ADMIN_ID:
        await msg.answer(vpn.statistics(sys.modules[__name__]))


@dp.message(Command("stats"))
async def cmd_stats(msg: Message):
    if msg.chat.type != "private":
        return
    if not ADMIN_ID or msg.from_user.id != ADMIN_ID:
        return
    conns = db.execute(
        "SELECT conn_id, owner_id, user_chat_id, enabled, log_own, created_at "
        "FROM connections ORDER BY created_at"
    ).fetchall()
    active = sum(1 for c in conns if c["enabled"])
    lines = [
        "<b>📈 Статистика бота</b>",
        *stats_summary(),
        f"Всего подключений: <b>{len(conns)}</b>",
        f"Активных: <b>{active}</b>",
        "",
    ]
    for c in conns:
        cnt = db.execute(
            "SELECT COUNT(*) AS c FROM messages WHERE owner_id=?", (c["owner_id"],)
        ).fetchone()["c"]
        status = "вкл" if c["enabled"] else "выкл"
        if ADMIN_ID and c["owner_id"] == ADMIN_ID:
            sub = "админ"
        else:
            sub = "подписан" if has_active_sub(c["owner_id"]) else "—"
        lines.append(
            f"• owner <code>{c['owner_id']}</code> — {status}, "
            f"сообщений: {cnt}, подписка: {sub}, с {c['created_at']}"
        )
    for start in range(0, len(lines), 20):
        await msg.answer("\n".join(lines[start : start + 20]), parse_mode="HTML")


@dp.message(Command("users"))
async def cmd_users(msg: Message):
    if not ADMIN_ID or msg.from_user.id != ADMIN_ID:
        return
    conns = db.execute(
        "SELECT owner_id, user_chat_id, enabled, created_at FROM connections ORDER BY created_at"
    ).fetchall()
    if not conns:
        await msg.answer("Подключений пока нет.")
        return
    lines = ["<b>👥 Пользователи</b>"]
    for c in conns:
        if ADMIN_ID and c["owner_id"] == ADMIN_ID:
            sub_info = "админ"
        else:
            sub_row = get_sub(c["owner_id"])
            sub_info = "—"
            if sub_row and sub_row["expires_at"]:
                sub_info = sub_row["expires_at"]
        lines.append(
            f"• <code>{c['owner_id']}</code> (chat {c['user_chat_id']}) — "
            f"{'вкл' if c['enabled'] else 'выкл'} с {c['created_at']}, подписка: {sub_info}"
        )
    for start in range(0, len(lines), 20):
        await msg.answer("\n".join(lines[start : start + 20]), parse_mode="HTML")


@dp.message(Command("grant"))
async def cmd_grant(msg: Message):
    if not ADMIN_ID or msg.from_user.id != ADMIN_ID:
        return
    parts = (msg.text or "").split()
    if len(parts) < 3:
        await msg.answer("Использование: /grant <owner_id> <days>")
        return
    try:
        owner_id = int(parts[1])
        days = int(parts[2])
    except Exception:
        await msg.answer("Неверные аргументы")
        return
    if not (0 < owner_id < 2**63 and 1 <= days <= 36500):
        return await msg.answer("Проверьте ID и срок (1–36500 дней).")
    exp = activate_sub(owner_id, "manual", days, is_trial=False)
    await msg.answer(
        f"✅ Выдана подписка {owner_id} на {days} дн. до "
        f"{exp.isoformat(timespec='seconds')}"
    )


@dp.message(Command("revoke"))
async def cmd_revoke(msg: Message):
    if not ADMIN_ID or msg.from_user.id != ADMIN_ID:
        return
    parts = (msg.text or "").split()
    if len(parts) < 2:
        await msg.answer("Использование: /revoke <owner_id>")
        return
    try:
        owner_id = int(parts[1])
    except Exception:
        await msg.answer("Неверный ID")
        return
    db.execute(
        "UPDATE subscriptions SET expires_at=? WHERE owner_id=?",
        (datetime.now().isoformat(timespec="seconds"), owner_id),
    )
    db.commit()
    await msg.answer(f"✅ Подписка {owner_id} отозвана.")


@dp.business_connection()
async def on_connection(conn: BusinessConnection, bot: Bot):
    owner_id = conn.user.id
    user_chat_id = getattr(conn, "user_chat_id", None) or owner_id
    upsert_conn(conn.id, owner_id, user_chat_id, conn.is_enabled)

    try:
        if conn.is_enabled:
            await send_panel(
                bot, user_chat_id, "<b>✅ Подключение активно</b>\n\nЖурнал готов.",
                kb_rows([nav("📊 Журнал и настройки", "journal")]),
            )
        else:
            await bot.send_message(
                user_chat_id, "⚠️ <b>Подключение отключено</b>", parse_mode="HTML"
            )
    except Exception as e:
        print("conn notify error:", e)


# One private, short-lived diagnostic per owner. No message content or file IDs.
_reply_checks: dict[int, str] = {}


@dp.message(Command("replycheck"))
async def replycheck(msg: Message):
    owner = msg.from_user.id
    if owner in _reply_checks:
        result = _reply_checks[owner] or "Исходящее событие пока не получено. Проверь подключение и доступ к этому чату."
        await msg.answer("Диагностика · " + result)
        return
    _reply_checks[owner] = ""
    asyncio.get_running_loop().call_later(180, _reply_checks.pop, owner, None)
    await msg.answer(
        "Диагностика включена на 3 минуты. Ответь на тестовое вложение в подключённом чате "
        "и повтори /replycheck. Покажу результат последнего исходящего события."
    )


async def handle_owner_reply(msg: Message, bot: Bot, owner: int, target: int) -> str:
    r = msg.reply_to_message
    if r.chat.id != msg.chat.id:
        return "Ответ относится к другому чату."
    key = (owner, msg.chat.id, r.message_id)
    rec = get_msg(*key)
    if had_file(rec):
        return "В журнале уже есть путь к файлу. Повторная отправка пропущена."
    if rec is None and (not r.date or not 0 <= time.time() - r.date.timestamp() < 7200):
        return "Нет записи и подходящей даты исходного сообщения (до двух часов)."

    kind, file_id, ext = detect_media(r)
    known_kind = kind or (rec["media_type"] if rec else None)
    if not known_kind:
        if r.content_type == "unknown" and not r.caption:
            notice = "В ответе нет содержимого исходного сообщения. Сохранить файл невозможно."
            if not has_active_sub(owner):
                notice += "\nПодписка не активна. Покупка не восстановит этот файл."
            await bot.send_message(target, notice)
            return "Пустое исходное сообщение."
        return "В ответе нет поддерживаемого медиа."

    flagged = bool(getattr(r, "has_protected_content", False))
    stored = rec is not None and rec["file_path"] == PROTECTED_SENTINEL
    if flagged or stored:
        source = "Telegram и база" if flagged and stored else "Telegram" if flagged else "только база"
        await bot.send_message(target, "🔒 Вложение защищено. Покупка не снимет защиту.")
        return f"Пропущено защищённое вложение — {media_type_ru(known_kind)} ({source})."

    missing = "Telegram не передал файл в ответе. Сохранить его сейчас невозможно."
    if not has_active_sub(owner):
        notice = "🔒 Для сохранения медиа нужна подписка."
        if not file_id:
            notice = missing + "\nПодписка не восстановит этот файл."
        await bot.send_message(target, notice, reply_markup=sub_lock_inline(owner))
        return "Нет подписки. " + (missing if not file_id else "Отправлено меню тарифов.")
    if not file_id:
        await bot.send_message(target, missing)
        return missing
    if key in PROCESSING_VIEW:
        return "Вложение уже обрабатывается."

    PROCESSING_VIEW.add(key)
    try:
        path = os.path.join(MEDIA_DIR, f"{owner}_{msg.chat.id}_{r.message_id}_{kind}{ext}")
        saved = await download_atomic(bot, file_id, path)
        if not saved:
            error = f"Не удалось скачать вложение ({media_type_ru(kind)}). Файл может быть недоступен."
            await bot.send_message(target, error)
            return error
        uid, name = who_label(r)
        caption = r.caption or r.text or ""
        header = f"👁 <i>одноразовое сообщение</i> · {user_link(uid, name)}"
        body = f"<blockquote>{esc(caption)}</blockquote>" if caption else ""
        try:
            await send_log(bot, target, header, body, saved, kind)
        except (TelegramAPIError, OSError, TimeoutError) as exc:
            print("reply delivery failed", kind, type(exc).__name__)
            Path(saved).unlink(missing_ok=True)
            await bot.send_message(target, "Не удалось доставить вложение. Попробуй ответить на него ещё раз.")
            return f"Ошибка отправки ({kind}, {type(exc).__name__})."
        save_msg(*key, uid, name, r.date.isoformat(), caption, kind, saved)
        return f"Вложение доставлено ({media_type_ru(kind)})."
    finally:
        PROCESSING_VIEW.discard(key)


@dp.business_message()
async def on_business_message(msg: Message, bot: Bot):
    conn = await ensure_conn(bot, msg.business_connection_id)
    if not conn or not conn["enabled"]:
        return

    owner_id = conn["owner_id"]
    user_chat_id = conn["user_chat_id"] or owner_id
    log_own = bool(conn["log_own"])
    uid, uname = who_label(msg)
    text = msg.text or msg.caption or ""

    if uid == owner_id and owner_id in _reply_checks:
        _reply_checks[owner_id] = (
            "Ответ получен, идёт обработка." if msg.reply_to_message
            else "Исходящее сообщение получено без reply_to_message."
        )

    if msg.reply_to_message and uid == owner_id:
        try:
            result = await handle_owner_reply(msg, bot, owner_id, user_chat_id)
        except (TelegramAPIError, OSError, TimeoutError, sqlite3.Error) as exc:
            result = f"Ошибка обработки ответа ({type(exc).__name__})."
            print("reply processing failed", type(exc).__name__)
        if owner_id in _reply_checks:
            _reply_checks[owner_id] = result

        rmtype, rfpath = await download_message_media(bot, msg, owner_id)
        save_msg(
            owner_id,
            msg.chat.id,
            msg.message_id,
            uid,
            uname,
            msg.date.isoformat() if msg.date else "",
            text,
            rmtype,
            rfpath,
        )
        return

    # 2) Обычное новое сообщение
    protected_flag = bool(getattr(msg, "has_protected_content", False))
    mtype, fpath = await download_message_media(bot, msg, owner_id)

    save_fpath = fpath
    if mtype and not fpath and protected_flag:
        save_fpath = PROTECTED_SENTINEL

    save_msg(
        owner_id,
        msg.chat.id,
        msg.message_id,
        uid,
        uname,
        msg.date.isoformat() if msg.date else "",
        text,
        mtype,
        save_fpath,
    )

    if mtype and (not fpath or protected_flag):
        if protected_flag:
            await bot.send_message(
                user_chat_id,
                "ℹ️ Telegram пометил вложение как защищённое; оно не сохранено.\n",
            )
        elif uid != owner_id or log_own:
            await bot.send_message(
                user_chat_id,
                f"👁 <i>вероятно одноразовое {mtype}</i> · {user_link(uid, uname)}\n\n"
                f"⚠️ Не открывай его. Ответь на него reply в чате, чтобы сохранить "
                f"(по подписке).",
                parse_mode="HTML",
            )


@dp.edited_business_message()
async def on_edit(msg: Message, bot: Bot):
    conn = await ensure_conn(bot, msg.business_connection_id)
    if not conn or not conn["enabled"]:
        return
    owner_id = conn["owner_id"]
    user_chat_id = conn["user_chat_id"] or owner_id
    log_own = bool(conn["log_own"])
    uid, uname = who_label(msg)

    new_text = msg.text or msg.caption or ""
    rec = get_msg(owner_id, msg.chat.id, msg.message_id)

    if rec is None:
        old_text = "(сообщение до правки не сохранено)"
    elif rec["text"]:
        old_text = rec["text"]
    elif rec["media_type"]:
        old_text = f"(без подписи, {rec['media_type']})"
    else:
        old_text = "(без текста)"

    mtype, fpath = await download_message_media(bot, msg, owner_id)
    save_msg(
        owner_id,
        msg.chat.id,
        msg.message_id,
        uid,
        uname,
        msg.date.isoformat() if msg.date else "",
        new_text,
        mtype,
        fpath,
    )

    if not log_own and uid == owner_id:
        return

    body = (
        f"<blockquote>{esc(old_text)}</blockquote>\n\n"
        f"На:\n"
        f"<blockquote>{esc(new_text)}</blockquote>"
    )
    header = f"✏️ <i>изменил(а) сообщение</i> · {user_link(uid, uname)}"
    await send_log(bot, user_chat_id, header, body, fpath, mtype, with_skip=True)


@dp.deleted_business_messages()
async def on_deleted(event: BusinessMessagesDeleted, bot: Bot):
    conn = await ensure_conn(bot, event.business_connection_id)
    if not conn or not conn["enabled"]:
        return
    owner_id = conn["owner_id"]
    user_chat_id = conn["user_chat_id"] or owner_id
    log_own = bool(conn["log_own"])

    seen = set()
    for mid in event.message_ids:
        if mid in seen:
            continue
        seen.add(mid)

        rec = get_msg(owner_id, event.chat.id, mid)
        if not rec:
            continue

        uid = rec["user_id"]
        if not log_own and uid == owner_id:
            mark_deleted(owner_id, event.chat.id, mid)
            continue
        if rec["deleted"] == 1:
            continue

        header = f"🗑 <i>удалил(а) сообщение</i> · {user_link(uid, rec['username'])}"
        body = f"<blockquote>{esc(rec['text'])}</blockquote>" if rec["text"] else ""
        fpath = rec["file_path"]

        if fpath and fpath != PROTECTED_SENTINEL and os.path.exists(fpath):
            await send_log(bot, user_chat_id, header, body, fpath, rec["media_type"])
        else:
            await send_long(bot, user_chat_id, f"{header}\n\n{body}".strip())
        mark_deleted(owner_id, event.chat.id, mid)


async def set_commands(bot: Bot):
    from aiogram.types import (
        BotCommand,
        BotCommandScopeAllPrivateChats,
        BotCommandScopeChat,
        BotCommandScopeDefault,
    )

    public_cmds = [
        BotCommand(command="promo", description="Промокоды"),
        BotCommand(command="start", description="Запуск и инструкция"),
        BotCommand(command="menu", description="Главное меню"),
        BotCommand(command="plans", description="Планы с друзьями"),
        BotCommand(command="privacy", description="Мои данные и автоочистка"),
        BotCommand(command="invite", description="Пригласить друзей"),
        BotCommand(command="subscribe", description="Подписка"),
    ]

    try:
        await bot.set_my_commands(public_cmds, scope=BotCommandScopeDefault())
        await bot.set_my_commands(public_cmds, scope=BotCommandScopeAllPrivateChats())
    except Exception as e:
        print("set public commands error:", e)

    if ADMIN_ID:
        admin_cmds = public_cmds + [
            BotCommand(command="funnel", description="Воронка от запуска до оплаты"),
            BotCommand(command="traffic", description="Источники новых пользователей"),
            BotCommand(command="daily", description="Сводка и возвраты за день"),
            BotCommand(command="vpnstats", description="VPN и Premium · статистика"),
            BotCommand(command="stats", description="Статистика (админ)"),
            BotCommand(command="users", description="Пользователи (админ)"),
            BotCommand(command="grant", description="Выдать подписку (админ)"),
            BotCommand(command="revoke", description="Отозвать подписку (админ)"),
        ]
        try:
            await bot.set_my_commands(
                admin_cmds, scope=BotCommandScopeChat(chat_id=ADMIN_ID)
            )
        except Exception as e:
            print("set admin commands error:", e)


def preferences(uid):
    row = db.execute("SELECT keep_days, reminders FROM journal_preferences WHERE owner_id=?", (uid,)).fetchone()
    return dict(keep_days=row[0] if row else 0, reminders=bool(row and row[1]))


def set_reminders(uid, enabled):
    with db:
        db.execute("""INSERT INTO journal_preferences(owner_id,reminders,next_week) VALUES(?,?,?)
            ON CONFLICT(owner_id) DO UPDATE SET reminders=excluded.reminders,next_week=excluded.next_week""",
            (uid, int(enabled), int(time.time()) + 604800))


@dp.callback_query(F.data.in_({"reminders", "notify_on", "notify_off"}))
async def reminder_menu(cb: CallbackQuery):
    uid = cb.from_user.id
    if cb.data != "reminders":
        set_reminders(uid, cb.data == "notify_on")
    on = preferences(uid)["reminders"]
    await acknowledge_navigation(cb)
    await panel(cb, "<b>Напоминания " + ("включены" if on else "выключены") +
                "</b>\n\nОдин раз через сутки после запуска, если вы не подключились, "
                "за сутки до конца подписки и раз в неделю со статистикой журнала.",
                InlineKeyboardMarkup(inline_keyboard=[nav("Выключить" if on else "Включить",
                                                         "notify_off" if on else "notify_on")]))


def purge_batch(uid, days):
    if days not in (7, 30, 90) or preferences(uid)["keep_days"] != days:
        return 0
    rows = db.execute("""SELECT chat_id,message_id,file_path FROM messages
        WHERE owner_id=? AND julianday(date)<julianday('now')-? LIMIT 100""", (uid, days)).fetchall()
    root = Path(MEDIA_DIR).resolve()
    removed = []
    for chat, mid, file in rows:
        if file and file != PROTECTED_SENTINEL:
            path = Path(file)
            try:
                if path.parent.resolve() == root and path.name.startswith(f"{uid}_{chat}_{mid}_"):
                    path.unlink(missing_ok=True)
            except OSError:
                continue
        removed.append((uid, chat, mid))
    with db:
        db.executemany("DELETE FROM messages WHERE owner_id=? AND chat_id=? AND message_id=?", removed)
    return len(removed)


async def notify_owner(bot, uid, now):
    row = db.execute("""SELECT p.next_week,p.setup_sent,p.warned_expiry,a.started,a.connected,s.expires_at
        FROM journal_preferences p LEFT JOIN acquisition a USING(owner_id)
        LEFT JOIN subscriptions s USING(owner_id) WHERE p.owner_id=? AND p.reminders=1""", (uid,)).fetchone()
    if not row:
        return
    week, sent, warned, started, first, expiry = row
    active = connected(uid)
    lines = []
    if started and not first and not active and not sent and 86400 <= now-started < 172800:
        lines.append("Подключение ещё не завершено. Откройте /menu → «Журнал».")
        sent = 1
    if expiry and expiry != warned and uid != ADMIN_ID:
        try:
            remaining = datetime.fromisoformat(expiry).timestamp() - now
        except ValueError:
            remaining = 0
        if 0 < remaining <= 86400:
            lines.append("Подписка закончится в ближайшие сутки. Продление — /subscribe.")
            warned = expiry
    if active and week <= now:
        total, deleted = db.execute("""SELECT count(*),coalesce(sum(deleted),0) FROM messages
            WHERE owner_id=? AND julianday(date) BETWEEN julianday(?,'unixepoch')-7 AND julianday(?,'unixepoch')""",
            (uid, now, now)).fetchone()
        lines.append(f"За 7 дней в журнале сообщений — {total}. Из них удалено — {deleted}.")
        week = now + 604800
    if lines:
        with db:
            db.execute("UPDATE journal_preferences SET next_week=?,setup_sent=?,warned_expiry=? WHERE owner_id=?",
                       (week, sent, warned, uid))
        await bot.send_message(uid, "\n\n".join(lines), reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[nav("🔕 Выключить напоминания", "notify_off")]))


async def maintenance(bot):
    while True:
        try:
            now = int(time.time())
            friends.clean(db, now)
            with db:
                db.execute("DELETE FROM product_days WHERE day<?", (pulse.midnight(now) - 7*pulse.DAY,))
            try:
                await daily_delivery(bot, now)
            except (TelegramAPIError, TimeoutError, OSError) as exc:
                print("Daily digest:", type(exc).__name__)
            rows = db.execute("SELECT owner_id,keep_days,reminders FROM journal_preferences WHERE keep_days>0 OR reminders=1").fetchall()
            for uid, days, enabled in rows:
                try:
                    while days and purge_batch(uid, days)==100:
                        await asyncio.sleep(.1)
                    if enabled:
                        await notify_owner(bot, uid, int(time.time()))
                except (TelegramAPIError, TimeoutError, OSError, sqlite3.Error) as exc:
                    print("Maintenance:", type(exc).__name__)
                await asyncio.sleep(.08)
        except sqlite3.Error as exc:
            print("Maintenance database:", type(exc).__name__)
        await asyncio.sleep(900)


async def main():
    backfill_milestones()
    if not BOT_TOKEN:
        raise RuntimeError(
            "Не задан BOT_TOKEN. Установите переменную окружения BOT_TOKEN."
        )
    bot = Bot(BOT_TOKEN)
    async with bot:
        runner = await start_server(bot, sys.modules[__name__], PORT)
        vpn_worker = asyncio.create_task(vpn.worker(sys.modules[__name__], bot))
        notices = asyncio.create_task(vpn.notice_worker(sys.modules[__name__], bot))
        worker = asyncio.create_task(maintenance(bot))
        try:
            await set_commands(bot)
            await dp.start_polling(
                bot,
                allowed_updates=dp.resolve_used_update_types(),
                close_bot_session=False,
                handle_as_tasks=True,
            )
        finally:
            worker.cancel()
            vpn_worker.cancel()
            notices.cancel()
            await asyncio.gather(worker, vpn_worker, notices, return_exceptions=True)
            await runner.cleanup()
            db.close()


if __name__ == "__main__":
    asyncio.run(main())
