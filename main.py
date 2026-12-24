import asyncio
import html
import os
import sqlite3
from datetime import datetime, timedelta

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import (BusinessConnection, BusinessMessagesDeleted,
                           CallbackQuery, FSInputFile, InlineKeyboardButton,
                           InlineKeyboardMarkup, KeyboardButton, LabeledPrice,
                           Message, PreCheckoutQuery, ReplyKeyboardMarkup,
                           SuccessfulPayment)
from PIL import Image, ImageDraw, ImageFont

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
# ==========================================

_data_root = os.getenv("DATA_DIR")
if not _data_root:
    if os.path.isdir("/app/data") and os.access("/app/data", os.W_OK):
        _data_root = "/app/data"
    else:
        _data_root = "."

DB_PATH = os.path.join(_data_root, "business_log.db")
MEDIA_DIR = os.path.join(_data_root, "media")
CARDS_DIR = os.path.join(_data_root, "cards")
FONTS_DIR = "fonts"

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
    row = db.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='messages'"
    ).fetchone()
    if not row:
        db.execute("""
        CREATE TABLE messages (
            owner_id INTEGER NOT NULL,
            chat_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            user_id INTEGER,
            username TEXT,
            date TEXT,
            text TEXT,
            media_type TEXT,
            file_path TEXT,
            deleted INTEGER DEFAULT 0,
            PRIMARY KEY (owner_id, chat_id, message_id)
        )
        """)
        db.commit()
        return

    sql = row["sql"] if isinstance(row, sqlite3.Row) else row[0]
    if "PRIMARY KEY (owner_id, chat_id, message_id)" not in sql:
        db.execute("ALTER TABLE messages RENAME TO messages_old")
        db.execute("""
        CREATE TABLE messages (
            owner_id INTEGER NOT NULL,
            chat_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            user_id INTEGER,
            username TEXT,
            date TEXT,
            text TEXT,
            media_type TEXT,
            file_path TEXT,
            deleted INTEGER DEFAULT 0,
            PRIMARY KEY (owner_id, chat_id, message_id)
        )
        """)
        db.execute("""
        INSERT OR IGNORE INTO messages
            (owner_id, chat_id, message_id, user_id, username, date,
             text, media_type, file_path, deleted)
        SELECT COALESCE(owner_id, 0), chat_id, message_id, user_id, username, date,
               text, media_type, file_path, deleted
        FROM messages_old
        """)
        db.execute("DROP TABLE messages_old")
        db.commit()


migrate_db()


def esc(s: str) -> str:
    return html.escape(s or "", quote=False)


def trim_caption(s: str, limit: int = 1024) -> str:
    return s if len(s) <= limit else s[:limit - 3] + "..."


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
    db.execute("""
    INSERT INTO connections (conn_id, owner_id, user_chat_id, enabled, created_at)
    VALUES (?, ?, ?, ?, ?)
    ON CONFLICT(conn_id) DO UPDATE SET
        owner_id=excluded.owner_id,
        user_chat_id=COALESCE(excluded.user_chat_id, connections.user_chat_id),
        enabled=excluded.enabled
    """, (conn_id, owner_id, user_chat_id, int(enabled),
          datetime.now().isoformat(timespec="seconds")))
    db.commit()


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
        (owner_id,)
    ).fetchone()
    return row["user_chat_id"] if row else None


def get_log_own(owner_id) -> bool:
    row = db.execute(
        "SELECT MAX(log_own) AS m FROM connections WHERE owner_id=?", (owner_id,)
    ).fetchone()
    return bool(row and row["m"])


def set_log_own(owner_id, value: bool):
    db.execute("UPDATE connections SET log_own=? WHERE owner_id=?",
               (int(value), owner_id))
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


def activate_sub(owner_id, plan, days, is_trial=False):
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
    trial_used = 1
    db.execute("""
    INSERT INTO subscriptions (owner_id, plan, expires_at, trial_used, created_at)
    VALUES (?, ?, ?, ?, ?)
    ON CONFLICT(owner_id) DO UPDATE SET
        plan=excluded.plan,
        expires_at=excluded.expires_at,
        trial_used=excluded.trial_used
    """, (owner_id, plan, new_exp.isoformat(timespec="seconds"),
          trial_used, now.isoformat(timespec="seconds")))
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


def save_msg(owner_id, chat_id, message_id, user_id, username, date,
             text, mtype, fpath):
    db.execute("""
    INSERT INTO messages (owner_id, chat_id, message_id, user_id, username,
                          date, text, media_type, file_path)
    VALUES (?,?,?,?,?,?,?,?,?)
    ON CONFLICT(owner_id, chat_id, message_id) DO UPDATE SET
        user_id=COALESCE(excluded.user_id, messages.user_id),
        username=COALESCE(excluded.username, messages.username),
        text=excluded.text,
        media_type=COALESCE(excluded.media_type, messages.media_type),
        file_path=COALESCE(excluded.file_path, messages.file_path)
    """, (owner_id, chat_id, message_id, user_id, username, date,
          text, mtype, fpath))
    db.commit()


def get_msg(owner_id, chat_id, message_id):
    return db.execute(
        "SELECT * FROM messages WHERE owner_id=? AND chat_id=? AND message_id=?",
        (owner_id, chat_id, message_id)
    ).fetchone()


def get_msg_any(chat_id, message_id):
    return db.execute(
        "SELECT * FROM messages WHERE chat_id=? AND message_id=? ORDER BY rowid DESC LIMIT 1",
        (chat_id, message_id)
    ).fetchone()


def update_text(owner_id, chat_id, message_id, text):
    db.execute(
        "UPDATE messages SET text=? WHERE owner_id=? AND chat_id=? AND message_id=?",
        (text, owner_id, chat_id, message_id)
    )
    db.commit()


def mark_deleted(owner_id, chat_id, message_id):
    db.execute(
        "UPDATE messages SET deleted=1 WHERE owner_id=? AND chat_id=? AND message_id=?",
        (owner_id, chat_id, message_id)
    )
    db.commit()


def stats_for_owner(owner_id):
    total = db.execute(
        "SELECT COUNT(*) AS c FROM messages WHERE owner_id=?", (owner_id,)
    ).fetchone()["c"]
    deleted = db.execute(
        "SELECT COUNT(*) AS c FROM messages WHERE owner_id=? AND deleted=1",
        (owner_id,)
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


async def download_message_media(bot: Bot, msg: Message, owner_id: int):
    mtype, file_id, ext = detect_media(msg)
    if not mtype or not file_id:
        return mtype, None
    if getattr(msg, "has_protected_content", False):
        return mtype, None
    filename = f"{owner_id}_{msg.chat.id}_{msg.message_id}_{mtype}{ext}"
    path = os.path.join(MEDIA_DIR, filename)
    try:
        await bot.download(file_id, destination=path)
        if os.path.isfile(path) and os.path.getsize(path) > 0:
            return mtype, path
    except Exception as exc:
        print(f"media download failed ({msg.chat.id}/{msg.message_id}):", exc)
    return mtype, None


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
    return f is not None and hasattr(f, "getbbox")


# ---------- рисование инструкции ----------

def _draw_digit_fallback(d: ImageDraw.ImageDraw, digit: int, cx: int, cy: int, s: int):
    w = max(4, s // 7)
    if digit == 1:
        d.line((cx, cy - s // 2, cx, cy + s // 2), fill="white", width=w)
        d.line((cx - s // 4, cy - s // 3, cx, cy - s // 2), fill="white", width=w)
        d.line((cx - s // 3, cy + s // 2, cx + s // 3, cy + s // 2), fill="white", width=w)
    elif digit == 2:
        r = s // 3
        d.arc((cx - r, cy - s // 2, cx + r, cy - s // 2 + 2 * r), 180, 0, fill="white", width=w)
        d.line((cx + r, cy - s // 6, cx - s // 3, cy + s // 2), fill="white", width=w)
        d.line((cx - s // 3, cy + s // 2, cx + s // 3, cy + s // 2), fill="white", width=w)
    elif digit == 3:
        r = s // 3
        d.arc((cx - r, cy - s // 2, cx + r, cy - s // 10), 270, 110, fill="white", width=w)
        d.arc((cx - r, cy - s // 10, cx + r, cy + s // 2), 250, 90, fill="white", width=w)


def draw_centered_text(d: ImageDraw.ImageDraw, cx: int, cy: int, txt: str, font, fill: str):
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
        d.rounded_rectangle((cx - 38, cy - 34, cx + 38, cy + 22), radius=12, outline="#111111", width=5)
        d.line((cx - 18, cy + 22, cx - 28, cy + 42, cx + 2, cy + 22), fill="#111111", width=5)
        for dx in (-18, 0, 18):
            d.ellipse((cx + dx - 3, cy - 8, cx + dx + 3, cy - 2), fill="#111111")
    else:
        d.rounded_rectangle((cx - 34, cy - 28, cx + 34, cy + 34), radius=12, outline="#111111", width=5)
        d.ellipse((cx - 16, cy - 8, cx - 6, cy + 2), fill="#111111")
        d.ellipse((cx + 6, cy - 8, cx + 16, cy + 2), fill="#111111")
        d.line((cx, cy - 28, cx, cy - 44), fill="#111111", width=5)
        d.ellipse((cx - 5, cy - 50, cx + 5, cy - 40), fill="#111111")
        d.line((cx + 44, cy + 10, cx + 64, cy + 10), fill="#111111", width=4)
        d.line((cx + 54, cy, cx + 54, cy + 20), fill="#111111", width=4)


def make_instruction_card(out_path: str, bot_username: str):
    W, H = 900, 920
    img = Image.new("RGB", (W, H), "#F2F3F5")
    d = ImageDraw.Draw(img)

    cards = [
        (40, 150, "Откройте свой профиль\nи нажмите «Изм.»", "profile"),
        (220, 150, "Прокрутите вниз\nи найдите «Автоматизация чатов»", "chats"),
        (400, 150, f"Введите @{bot_username}\nи нажмите «Добавить»", "bot"),
    ]

    f_text = get_font(32, bold=True)
    f_num = get_font(52, bold=True)
    font_ok = has_ttf_font()
    print("CARD: font_ok =", font_ok, "f_num =", f_num)

    for idx, (top, h, text, kind) in enumerate(cards, 1):
        d.rounded_rectangle((30, top, W - 30, top + h), radius=24,
                            fill="white", outline="#E5E7EB", width=2)

        cx, cy = 95, top + h // 2
        r = 42
        d.ellipse((cx - r, cy - r, cx + r, cy + r), fill="#111111")

        drawn = False
        if font_ok and f_num is not None:
            try:
                draw_centered_text(d, cx, cy, str(idx), f_num, "white")
                drawn = True
            except Exception as e:
                print("digit text draw error:", e)
        if not drawn:
            _draw_digit_fallback(d, idx, cx, cy, 50)

        d.line((168, top + 25, 168, top + h - 25), fill="#E5E7EB", width=3)

        if font_ok:
            lines = []
            for part in text.split("\n"):
                lines += _wrap(d, part, f_text, 500)
            line_h = 42
            total_h = len(lines) * line_h
            y = top + (h - total_h) // 2
            for ln in lines:
                d.text((195, y), ln, fill="#111111", font=f_text)
                y += line_h

        _draw_icon(d, 785, cy, kind)

    note_top = 590
    note_bottom = H - 30
    d.rounded_rectangle((30, note_top, W - 30, note_bottom), radius=24,
                        fill="#FFF7E6", outline="#FFE4A8", width=2)

    f_note = get_font(28, bold=True)
    f_small = get_font(24, bold=False)
    if font_ok:
        d.text((60, note_top + 26), "Одноразовые фото / видео / голосовые",
               fill="#111111", font=f_note)
        note_lines = [
            "Не открывайте сообщение.",
            "Нажмите «Ответить» (reply) на него и отправьте любой текст (например «.»).",
            "Бот пришлёт файл в чат с собой.",
        ]
        y = note_top + 82
        for ln in note_lines:
            for wline in _wrap(d, ln, f_small, W - 120):
                d.text((60, y), wline, fill="#333333", font=f_small)
                y += 36
    else:
        d.text((60, note_top + 26), ". . .", fill="#999999", font=f_small)

    img.save(out_path)


def ensure_card(bot_username: str) -> str | None:
    p = os.path.join(CARDS_DIR, "instruction_v5.png")
    try:
        if os.path.exists(p) and os.path.getsize(p) > 0:
            return p
        make_instruction_card(p, bot_username)
        if os.path.exists(p) and os.path.getsize(p) > 0:
            return p
    except Exception as e:
        print("card generation error:", e)
    return None


# ---------- клавиатуры ----------

def support_button() -> InlineKeyboardButton:
    return InlineKeyboardButton(text="🆘 Поддержка", url=SUPPORT_URL)


def bottom_menu():
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="Меню")]],
        resize_keyboard=True
    )


def start_inline(bot_username: str):
    try:
        from aiogram.types import CopyTextButton
        copy_btn = InlineKeyboardButton(
            text=f"Скопировать @{bot_username}",
            copy_text=CopyTextButton(text=f"@{bot_username}")
        )
    except Exception as e:
        print("CopyTextButton недоступен, fallback на callback:", e)
        copy_btn = InlineKeyboardButton(
            text=f"Скопировать @{bot_username}",
            callback_data="copy_username"
        )
    return InlineKeyboardMarkup(inline_keyboard=[
        [copy_btn],
        [InlineKeyboardButton(text="💎 Подписка", callback_data="sub_menu")],
        [InlineKeyboardButton(text="Подробная инструкция",
                              callback_data="full_help")],
        [support_button()],
    ])


def skip_inline():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Пропустить", callback_data="skip_msg")]
    ])


def menu_inline(owner_id: int):
    log_own = get_log_own(owner_id)
    toggle_label = f"⚙️ Логировать мои действия: {'ВКЛ' if log_own else 'ВЫКЛ'}"
    sub = has_active_sub(owner_id)
    sub_label = "💎 Подписка: активна" if sub else "💎 Подписка: нет"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📊 Статус", callback_data="menu_status")],
        [InlineKeyboardButton(text="🕘 Последние логи", callback_data="menu_last")],
        [InlineKeyboardButton(text=toggle_label, callback_data="toggle_log_own")],
        [InlineKeyboardButton(text=sub_label, callback_data="sub_menu")],
        [InlineKeyboardButton(text="📖 Инструкция", callback_data="full_help")],
        [InlineKeyboardButton(text="🧹 Очистить мою базу", callback_data="menu_clear")],
        [support_button()],
    ])


def help_inline():
    return InlineKeyboardMarkup(inline_keyboard=[
        [support_button()],
    ])


def sub_lock_inline():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💎 Оформить подписку", callback_data="sub_menu")],
    ])


dp = Dispatcher()


async def send_log(bot: Bot, chat_id: int, header: str, body_html: str,
                   media_path: str | None = None, mtype: str | None = None,
                   with_skip: bool = False):
    kb = skip_inline() if with_skip else None
    text = f"<b>{header}</b>\n\n{body_html}" if body_html else f"<b>{header}</b>"

    if media_path and os.path.exists(media_path):
        cap = trim_caption(text)
        if mtype == "photo":
            await bot.send_photo(chat_id, FSInputFile(media_path), caption=cap,
                                 parse_mode="HTML", reply_markup=kb)
            return
        if mtype == "video_note":
            await bot.send_video_note(chat_id, FSInputFile(media_path))
            if text:
                await bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=kb)
            return
        if mtype == "video":
            await bot.send_video(chat_id, FSInputFile(media_path), caption=cap,
                                 parse_mode="HTML", reply_markup=kb)
            return
        if mtype == "animation":
            await bot.send_animation(chat_id, FSInputFile(media_path), caption=cap,
                                     parse_mode="HTML", reply_markup=kb)
            return
        if mtype == "voice":
            await bot.send_voice(chat_id, FSInputFile(media_path), caption=cap,
                                 parse_mode="HTML", reply_markup=kb)
            return
        if mtype == "document":
            await bot.send_document(chat_id, FSInputFile(media_path), caption=cap,
                                    parse_mode="HTML", reply_markup=kb)
            return

    await bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=kb)


@dp.message(Command("start"))
async def cmd_start(msg: Message, bot: Bot):
    if msg.chat.type != "private":
        return
    me = await bot.get_me()
    card = ensure_card(me.username)

    caption = (
        "<b>Подключите бота к аккаунту</b>, чтобы он помогал в переписке "
        "в нужный момент.\n\n"
        "Одноразовые: не открывайте сообщение, ответьте на него reply — "
        "бот пришлёт файл (по подписке).\n\n"
        "По вопросам — @flygods"
    )

    if card:
        try:
            await msg.answer_photo(
                FSInputFile(card),
                caption=caption,
                parse_mode="HTML",
                reply_markup=start_inline(me.username)
            )
        except Exception as e:
            print("send instruction photo error:", e)
            await msg.answer(caption, parse_mode="HTML",
                             reply_markup=start_inline(me.username))
    else:
        await msg.answer(caption, parse_mode="HTML",
                         reply_markup=start_inline(me.username))

    await msg.answer("Готово! Кнопка «Меню» всегда внизу.",
                     reply_markup=bottom_menu())


@dp.callback_query(F.data == "copy_username")
async def cb_copy_username(cb: CallbackQuery, bot: Bot):
    me = await bot.get_me()
    await cb.message.answer(f"<code>@{me.username}</code>", parse_mode="HTML")
    await cb.answer("Нажми на юзернейм выше, чтобы скопировать")


@dp.callback_query(F.data == "full_help")
async def cb_full_help(cb: CallbackQuery):
    await cb.message.answer(
        "<b>Как подключить:</b>\n"
        "1. Откройте профиль → «Изм.» (карандаш).\n"
        "2. Пролистайте вниз до «Автоматизация чатов».\n"
        "3. Введите юзернейм бота и нажмите «Добавить».\n"
        "4. Выберите «Все личные чаты, кроме…».\n\n"
        "<b>Что попадает в журнал:</b>\n"
        "Обычные текстовые сообщения, фото, видео, голосовые и видеосообщения, "
        "а также события редактирования и удаления.\n\n"
        "<b>Как сохранить одноразовое (view-once):</b>\n"
        "Когда приходит одноразовое фото/видео/голосовое/кружок, <b>не открывайте его</b> — "
        "нажмите «Ответить» (reply) на него и отправьте любой текст (например «.»). "
        "Бот пришлёт файл в этот чат. Функция доступна по подписке (💎 Подписка).\n\n"
        "Поддержка: @flygods",
        parse_mode="HTML",
        reply_markup=help_inline()
    )
    await cb.answer()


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
    await msg.answer("<b>Главное меню</b>", parse_mode="HTML",
                     reply_markup=menu_inline(msg.from_user.id))


@dp.callback_query(F.data == "menu_status")
async def cb_status(cb: CallbackQuery):
    uid = cb.from_user.id
    total, deleted = stats_for_owner(uid)
    conns = db.execute(
        "SELECT conn_id, enabled, log_own FROM connections WHERE owner_id=?",
        (uid,)
    ).fetchall()
    conn_lines = "\n".join(
        f"• <code>{c['conn_id']}</code> — {'вкл' if c['enabled'] else 'выкл'}"
        for c in conns
    ) or "(нет подключений)"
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
    await cb.message.answer(text, parse_mode="HTML")
    await cb.answer()


@dp.callback_query(F.data == "menu_last")
async def cb_last(cb: CallbackQuery):
    uid = cb.from_user.id
    rows = db.execute(
        "SELECT chat_id, message_id, username, text, media_type, deleted "
        "FROM messages WHERE owner_id=? ORDER BY rowid DESC LIMIT 10",
        (uid,)
    ).fetchall()
    if not rows:
        out = "Пока пусто."
    else:
        lines = []
        for r in rows:
            flag = "🗑" if r["deleted"] else ("🖼" if r["media_type"] else "💬")
            preview = (r["text"] or f"[{r['media_type'] or 'текст'}]")[:40].replace("\n", " ")
            lines.append(
                f"{flag} {esc(r['username'] or str(r['chat_id']))} "
                f"#{r['message_id']}: {esc(preview)}"
            )
        out = "<b>🕘 Последние 10 событий</b>\n" + "\n".join(lines)
    await cb.message.answer(out, parse_mode="HTML")
    await cb.answer()


@dp.callback_query(F.data == "toggle_log_own")
async def cb_toggle_log_own(cb: CallbackQuery):
    uid = cb.from_user.id
    new_val = not get_log_own(uid)
    set_log_own(uid, new_val)
    try:
        await cb.message.edit_reply_markup(reply_markup=menu_inline(uid))
    except Exception:
        pass
    await cb.answer(f"Логирование моих действий: {'ВКЛ' if new_val else 'ВЫКЛ'}",
                    show_alert=False)


@dp.callback_query(F.data == "menu_clear")
async def cb_clear(cb: CallbackQuery):
    uid = cb.from_user.id
    rows = db.execute(
        "SELECT file_path FROM messages WHERE owner_id=? AND file_path IS NOT NULL",
        (uid,)
    ).fetchall()
    for row in rows:
        path = row["file_path"]
        if path and path != PROTECTED_SENTINEL and os.path.isfile(path):
            try:
                os.remove(path)
            except OSError as exc:
                print("media cleanup error:", exc)
    db.execute("DELETE FROM messages WHERE owner_id=?", (uid,))
    db.commit()
    await cb.message.answer("🧹 База и сохранённые медиафайлы очищены.")
    await cb.answer()


# ---------- подписка: меню и оплата ----------

async def show_sub_menu(bot: Bot, chat_id: int, uid: int):
    if ADMIN_ID and uid == ADMIN_ID:
        await bot.send_message(
            chat_id,
            "💎 <b>Подписка</b>\n\n"
            "У вас <b>админ-доступ</b> — все функции бесплатны без ограничений "
            "и без покупки подписки.",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[support_button()]])
        )
        return

    active = has_active_sub(uid)
    row = get_sub(uid)
    exp = row["expires_at"] if row and row["expires_at"] else "—"
    trial_avail = is_trial_available(uid)

    lines = [
        "<b>💎 Подписка</b>",
        f"Статус: <b>{'активна' if active else 'нет'}</b>",
    ]
    if active:
        lines.append(f"Действует до: <code>{exp}</code>")
    lines.append("")
    lines.append("Сохранение одноразовых (view-once) фото / видео / голосовых / кружков "
                 "доступно только с подпиской.")
    lines.append("")
    if trial_avail:
        lines.append(f"Пробный: {PRICE_TRIAL_STARS} ⭐ / {TRIAL_DAYS} дн. (один раз)")
    lines.append(f"Месяц: {PRICE_MONTH_STARS} ⭐ / {MONTH_DAYS} дн.")
    lines.append(f"Полгода: {PRICE_HALF_STARS} ⭐ / {HALF_DAYS} дн.")
    lines.append(f"Год: {PRICE_YEAR_STARS} ⭐ / {YEAR_DAYS} дн.")

    kb = []
    if trial_avail:
        kb.append([InlineKeyboardButton(
            text=f"Пробный — {PRICE_TRIAL_STARS}⭐ / {TRIAL_DAYS} дн.",
            callback_data="buy_trial")])
    kb.append([InlineKeyboardButton(
        text=f"Месяц — {PRICE_MONTH_STARS}⭐ / {MONTH_DAYS} дн.",
        callback_data="buy_month")])
    kb.append([InlineKeyboardButton(
        text=f"Полгода — {PRICE_HALF_STARS}⭐ / {HALF_DAYS} дн.",
        callback_data="buy_half")])
    kb.append([InlineKeyboardButton(
        text=f"Год — {PRICE_YEAR_STARS}⭐ / {YEAR_DAYS} дн.",
        callback_data="buy_year")])
    kb.append([support_button()])

    await bot.send_message(chat_id, "\n".join(lines), parse_mode="HTML",
                           reply_markup=InlineKeyboardMarkup(inline_keyboard=kb))


@dp.message(Command("subscribe"))
async def cmd_subscribe(msg: Message, bot: Bot):
    if msg.chat.type != "private":
        return
    await show_sub_menu(bot, msg.chat.id, msg.from_user.id)


@dp.callback_query(F.data == "sub_menu")
async def cb_sub_menu(cb: CallbackQuery, bot: Bot):
    await show_sub_menu(bot, cb.message.chat.id, cb.from_user.id)
    await cb.answer()


async def send_invoice_for(bot: Bot, chat_id: int, owner_id: int, plan: str):
    if plan == "trial":
        amount = PRICE_TRIAL_STARS
        title = f"Пробный тариф {TRIAL_DAYS} дней"
        payload = f"trial:{owner_id}"
    elif plan == "month":
        amount = PRICE_MONTH_STARS
        title = f"Подписка на {MONTH_DAYS} дней"
        payload = f"month:{owner_id}"
    elif plan == "half":
        amount = PRICE_HALF_STARS
        title = f"Подписка на {HALF_DAYS} дней (полгода)"
        payload = f"half:{owner_id}"
    elif plan == "year":
        amount = PRICE_YEAR_STARS
        title = f"Подписка на {YEAR_DAYS} дней (год)"
        payload = f"year:{owner_id}"
    else:
        return

    await bot.send_invoice(
        chat_id=chat_id,
        title=title,
        description="Сохранение одноразовых (view-once) медиа и голосовых",
        payload=payload,
        provider_token="",
        currency="XTR",
        prices=[LabeledPrice(label=title, amount=amount)],
    )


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


@dp.pre_checkout_query()
async def pre_checkout(q: PreCheckoutQuery, bot: Bot):
    try:
        payload = q.invoice_payload or ""
        allowed = ("trial:", "month:", "half:", "year:")
        if not payload.startswith(allowed):
            await bot.answer_pre_checkout_query(q.id, ok=False,
                                                error_message="Неверный заказ")
            return
        owner_id = int(payload.split(":", 1)[1])
        if owner_id != q.from_user.id:
            await bot.answer_pre_checkout_query(q.id, ok=False,
                                                error_message="Оплата не для вас")
            return
    except Exception as e:
        print("pre_checkout error:", e)
        await bot.answer_pre_checkout_query(q.id, ok=False, error_message="Ошибка")
        return
    await bot.answer_pre_checkout_query(q.id, ok=True)


@dp.message(F.successful_payment)
async def on_payment(msg: Message, bot: Bot):
    sp: SuccessfulPayment = msg.successful_payment
    payload = sp.invoice_payload or ""
    try:
        if payload.startswith("trial:"):
            owner_id = int(payload.split(":", 1)[1])
            exp = activate_sub(owner_id, "trial", TRIAL_DAYS, is_trial=True)
            text = (f"✅ Пробный тариф активирован.\n"
                    f"Действует до: <code>{exp.isoformat(timespec='seconds')}</code>")
        elif payload.startswith("month:"):
            owner_id = int(payload.split(":", 1)[1])
            exp = activate_sub(owner_id, "month", MONTH_DAYS, is_trial=False)
            text = (f"✅ Подписка на месяц активирована.\n"
                    f"Действует до: <code>{exp.isoformat(timespec='seconds')}</code>")
        elif payload.startswith("half:"):
            owner_id = int(payload.split(":", 1)[1])
            exp = activate_sub(owner_id, "half", HALF_DAYS, is_trial=False)
            text = (f"✅ Подписка на полгода активирована.\n"
                    f"Действует до: <code>{exp.isoformat(timespec='seconds')}</code>")
        elif payload.startswith("year:"):
            owner_id = int(payload.split(":", 1)[1])
            exp = activate_sub(owner_id, "year", YEAR_DAYS, is_trial=False)
            text = (f"✅ Подписка на год активирована.\n"
                    f"Действует до: <code>{exp.isoformat(timespec='seconds')}</code>")
        else:
            text = "⚠️ Неизвестный платёж"
    except Exception as e:
        print("on_payment error:", e)
        text = "⚠️ Ошибка активации подписки"
    await msg.answer(text, parse_mode="HTML")


# ---------- админ: статистика и ручное управление ----------

@dp.message(Command("stats"))
async def cmd_stats(msg: Message):
    if msg.from_user.id != ADMIN_ID:
        return
    conns = db.execute(
        "SELECT conn_id, owner_id, user_chat_id, enabled, log_own, created_at "
        "FROM connections ORDER BY created_at"
    ).fetchall()
    active = sum(1 for c in conns if c["enabled"])
    lines = [
        "<b>📈 Статистика бота</b>",
        f"Всего подключений: <b>{len(conns)}</b>",
        f"Активных: <b>{active}</b>",
        ""
    ]
    for c in conns:
        cnt = db.execute(
            "SELECT COUNT(*) AS c FROM messages WHERE owner_id=?",
            (c["owner_id"],)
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
    await msg.answer("\n".join(lines), parse_mode="HTML")


@dp.message(Command("users"))
async def cmd_users(msg: Message):
    if msg.from_user.id != ADMIN_ID:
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
    await msg.answer("\n".join(lines), parse_mode="HTML")


@dp.message(Command("grant"))
async def cmd_grant(msg: Message):
    if msg.from_user.id != ADMIN_ID:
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
    exp = activate_sub(owner_id, "manual", days, is_trial=False)
    await msg.answer(f"✅ Выдана подписка {owner_id} на {days} дн. до "
                     f"{exp.isoformat(timespec='seconds')}")


@dp.message(Command("revoke"))
async def cmd_revoke(msg: Message):
    if msg.from_user.id != ADMIN_ID:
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
    db.execute("UPDATE subscriptions SET expires_at=? WHERE owner_id=?",
               (datetime.now().isoformat(timespec="seconds"), owner_id))
    db.commit()
    await msg.answer(f"✅ Подписка {owner_id} отозвана.")


@dp.business_connection()
async def on_connection(conn: BusinessConnection, bot: Bot):
    owner_id = conn.user.id
    user_chat_id = getattr(conn, "user_chat_id", None) or owner_id
    upsert_conn(conn.id, owner_id, user_chat_id, conn.is_enabled)
    print(f"NEW_CONNECTION: owner_id={owner_id}, conn_id={conn.id}, enabled={conn.is_enabled}")
    try:
        if conn.is_enabled:
            await bot.send_message(
                user_chat_id,
                "✅ <b>Подключение активно</b>",
                parse_mode="HTML",
                reply_markup=bottom_menu()
            )
        else:
            await bot.send_message(
                user_chat_id,
                "⚠️ <b>Подключение отключено</b>",
                parse_mode="HTML"
            )
    except Exception as e:
        print("conn notify error:", e)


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

    # 1) Reply от владельца на сообщение с медиа — обрабатываем как view-once
    if msg.reply_to_message and uid == owner_id:
        r = msg.reply_to_message
        mtype_r, file_id_r, ext_r = detect_media(r)

        if mtype_r and file_id_r:
            r_uid, r_uname = who_label(r)
            rec = get_msg(owner_id, msg.chat.id, r.message_id)

            if rec is None:
                # Записи нет — вероятно view-once, для которого Telegram не прислал
                # business_message. Пробуем, только если исходное сообщение свежее
                # (за последние 2 часа), чтобы не пересылать старые обычные медиа.
                is_recent = False
                if r.date:
                    try:
                        is_recent = (datetime.now() - r.date.replace(tzinfo=None)) < timedelta(hours=2)
                    except Exception:
                        is_recent = False
                pending = is_recent
            else:
                protected = str(rec["file_path"] or "") == PROTECTED_SENTINEL
                pending = not protected and not had_file(rec)

            if pending:
                if not has_active_sub(owner_id):
                    await bot.send_message(
                        user_chat_id,
                        f"🔒 {user_link(r_uid, r_uname)} отправил(а) одноразовое "
                        f"<b>{media_type_ru(mtype_r)}</b>.\n\n"
                        f"Просмотр и сохранение доступны только с подпиской.",
                        parse_mode="HTML",
                        reply_markup=sub_lock_inline()
                    )
                else:
                    key = (owner_id, msg.chat.id, r.message_id)
                    if key not in PROCESSING_VIEW:
                        PROCESSING_VIEW.add(key)
                        try:
                            filename = f"{owner_id}_{msg.chat.id}_{r.message_id}_{mtype_r}{ext_r}"
                            path = os.path.join(MEDIA_DIR, filename)
                            fpath = None
                            try:
                                await bot.download(file_id_r, destination=path)
                                if os.path.isfile(path) and os.path.getsize(path) > 0:
                                    fpath = path
                            except Exception as exc:
                                print("reply download error:", exc)

                            r_text = r.text or r.caption or ""

                            if fpath:
                                save_msg(owner_id, msg.chat.id, r.message_id, r_uid, r_uname,
                                         r.date.isoformat() if r.date else "",
                                         r_text, mtype_r, fpath)
                                header = (f"👁 <i>одноразовое сообщение</i> · "
                                          f"{user_link(r_uid, r_uname)}")
                                body = f"<blockquote>{esc(r_text)}</blockquote>" if r_text else ""
                                await send_log(bot, user_chat_id, header, body, fpath, mtype_r)
                            else:
                                await bot.send_message(
                                    user_chat_id,
                                    f"⚠️ Не удалось скачать {mtype_r} из reply #{r.message_id} "
                                    f"(возможно, уже открыто).",
                                    parse_mode="HTML"
                                )
                        finally:
                            PROCESSING_VIEW.discard(key)

        rmtype, rfpath = await download_message_media(bot, msg, owner_id)
        save_msg(owner_id, msg.chat.id, msg.message_id, uid, uname,
                 msg.date.isoformat() if msg.date else "",
                 text, rmtype, rfpath)
        return

    # 2) Обычное новое сообщение
    protected_flag = bool(getattr(msg, "has_protected_content", False))
    mtype, fpath = await download_message_media(bot, msg, owner_id)

    save_fpath = fpath
    if mtype and not fpath and protected_flag:
        save_fpath = PROTECTED_SENTINEL

    save_msg(
        owner_id, msg.chat.id, msg.message_id, uid, uname,
        msg.date.isoformat() if msg.date else "",
        text, mtype, save_fpath
    )

    if mtype and not fpath:
        if protected_flag:
            await bot.send_message(
                user_chat_id,
                "ℹ️ Telegram пометил вложение как защищённое; оно не сохранено.\n"
                "Можно попробовать reply — иногда это помогает."
            )
        elif uid != owner_id or log_own:
            await bot.send_message(
                user_chat_id,
                f"👁 <i>вероятно одноразовое {mtype}</i> · {user_link(uid, uname)}\n\n"
                f"⚠️ Не открывай его. Ответь на него reply в чате, чтобы сохранить "
                f"(по подписке).",
                parse_mode="HTML"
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
        owner_id, msg.chat.id, msg.message_id, uid, uname,
        msg.date.isoformat() if msg.date else "",
        new_text, mtype, fpath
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
    if conn:
        owner_id = conn["owner_id"]
        user_chat_id = conn["user_chat_id"] or owner_id
        log_own = bool(conn["log_own"])
    else:
        owner_id = None
        user_chat_id = None
        log_own = False
        for mid in event.message_ids:
            rec = get_msg_any(event.chat.id, mid)
            if rec and rec["owner_id"]:
                owner_id = rec["owner_id"]
                user_chat_id = get_user_chat(owner_id) or owner_id
                log_own = get_log_own(owner_id)
                break
        if not owner_id:
            return

    seen = set()
    for mid in event.message_ids:
        if mid in seen:
            continue
        seen.add(mid)

        rec = get_msg(owner_id, event.chat.id, mid)
        if not rec:
            rec = get_msg_any(event.chat.id, mid)
            if rec and rec["owner_id"] != owner_id:
                rec = None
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
            await send_log(bot, user_chat_id, header, body,
                           fpath, rec["media_type"])
        else:
            await bot.send_message(user_chat_id,
                                   f"{header}\n\n{body}".strip(),
                                   parse_mode="HTML")
        mark_deleted(owner_id, event.chat.id, mid)


async def set_commands(bot: Bot):
    from aiogram.types import (BotCommand, BotCommandScopeChat,
                               BotCommandScopeDefault,
                               BotCommandScopeAllPrivateChats)

    public_cmds = [
        BotCommand(command="start", description="Запуск и инструкция"),
        BotCommand(command="menu", description="Главное меню"),
        BotCommand(command="subscribe", description="Подписка"),
    ]

    try:
        await bot.set_my_commands(public_cmds, scope=BotCommandScopeDefault())
        await bot.set_my_commands(public_cmds, scope=BotCommandScopeAllPrivateChats())
    except Exception as e:
        print("set public commands error:", e)

    if ADMIN_ID:
        admin_cmds = public_cmds + [
            BotCommand(command="stats", description="Статистика (админ)"),
            BotCommand(command="users", description="Пользователи (админ)"),
            BotCommand(command="grant", description="Выдать подписку (админ)"),
            BotCommand(command="revoke", description="Отозвать подписку (админ)"),
        ]
        try:
            await bot.set_my_commands(admin_cmds,
                                      scope=BotCommandScopeChat(chat_id=ADMIN_ID))
        except Exception as e:
            print("set admin commands error:", e)


async def main():
    if not BOT_TOKEN:
        raise RuntimeError("Не задан BOT_TOKEN. Установите переменную окружения BOT_TOKEN.")
    bot = Bot(BOT_TOKEN)
    await set_commands(bot)
    print("business logger bot started")
    await dp.start_polling(
        bot,
        allowed_updates=[
            "message",
            "callback_query",
            "pre_checkout_query",
            "business_connection",
            "business_message",
            "edited_business_message",
            "deleted_business_messages",
        ],
    )


if __name__ == "__main__":
    asyncio.run(main())
