"""One marker per user, action and Moscow calendar day. No message bodies or poll choices."""

import sqlite3
from datetime import datetime, timedelta, timezone

MSK = timezone(timedelta(hours=3))
DAY = 86400
EVENTS = ("visit", "demo", "created", "voted", "joined")


def midnight(now):
    return int(datetime.fromtimestamp(now, MSK).replace(hour=0, minute=0, second=0, microsecond=0).timestamp())


def migrate(db, now):
    db.execute("""CREATE TABLE IF NOT EXISTS product_days(
        day INTEGER, uid INTEGER, event TEXT, PRIMARY KEY(day,uid,event))""")
    db.execute("""CREATE TABLE IF NOT EXISTS daily_config(
        id INTEGER PRIMARY KEY CHECK(id=1), since INTEGER NOT NULL,
        enabled INTEGER DEFAULT 0, last_sent INTEGER DEFAULT 0)""")
    db.execute("INSERT OR IGNORE INTO daily_config(id,since) VALUES(1,?)", (now,))


def mark(db, admin, uid, event, now):
    if not uid or uid <= 0 or uid == admin or event not in EVENTS:
        return
    if db.in_transaction:
        return  # Metrics must never commit a pending payment.
    try:
        with db:
            day = midnight(now)
            db.execute("INSERT OR IGNORE INTO product_days VALUES(?,?,'visit')", (day, uid))
            if event != "visit":
                db.execute("INSERT OR IGNORE INTO product_days VALUES(?,?,?)", (day, uid, event))
    except sqlite3.Error as exc:
        print("Daily metric unavailable", type(exc).__name__)


def report(db, admin, day, names):
    end = day + DAY
    since, enabled = db.execute("SELECT since,enabled FROM daily_config WHERE id=1").fetchone()
    metrics = dict(db.execute("SELECT event,count(*) FROM product_days WHERE day=? AND uid!=? GROUP BY event",
                              (day, admin)))
    sources = db.execute("""SELECT a.source, count(*), count(c.uid), count(v.uid) FROM acquisition a
        LEFT JOIN product_days c ON c.uid=a.owner_id AND c.day=? AND c.event='created'
        LEFT JOIN product_days v ON v.uid=a.owner_id AND v.day=? AND v.event='voted'
        WHERE a.owner_id!=? AND a.started>=? AND a.started<? GROUP BY a.source ORDER BY 2 DESC,1""",
                         (day, day, admin, day, end)).fetchall()
    starts = sum(row[1] for row in sources)
    top = ["Из новых за день · запуски / создали опрос / голосовали"] if sources else []
    top.extend(f"{names.get(k, k)} — {n} / {created} / {voted}"
               for k, n, created, voted in sources[:5])
    if len(sources) > 5:
        top.append("Остальные — " + " / ".join(str(sum(col)) for col in zip(*(r[1:] for r in sources[5:]))))
    connects = db.execute("""SELECT count(*) FROM acquisition WHERE owner_id!=?
        AND connected>=? AND connected<?""", (admin, day, end)).fetchone()[0]
    buyers, stars = db.execute("""SELECT count(DISTINCT owner_id),coalesce(sum(stars),0)
        FROM charges WHERE owner_id!=? AND paid_at>=? AND paid_at<?""", (admin, day, end)).fetchone()
    lines = [f"📊 Ultra Modex · {datetime.fromtimestamp(day, MSK):%d.%m.%Y} МСК",
             f"Первые запуски — {starts}", *top, "",
             f"Взаимодействовали с ботом или приложением — {metrics.get('visit', 0)}",
             f"Попробовали демо — {metrics.get('demo', 0)}",
             f"Создали опрос — {metrics.get('created', 0)}",
             f"Открыли чужой опрос — {metrics.get('joined', 0)}",
             f"Проголосовали — {metrics.get('voted', 0)}",
             f"Впервые подключили журнал — {connects}",
             f"Покупатели — {buyers} · до вычетов — {stars} ⭐",
             "", "Возвраты в этот день по дате первого запуска"]
    for gap in (1, 3, 7):
        start = day - gap * DAY
        total, back = db.execute("""SELECT count(*),count(d.uid) FROM acquisition a
            LEFT JOIN product_days d ON d.uid=a.owner_id AND d.day=? AND d.event='visit'
            WHERE a.started>=? AND a.started<? AND a.owner_id!=?""",
                                 (day, start, start + DAY, admin)).fetchone()
        lines.append(f"Через {gap} дн. — " + (f"{back} из {total}" if total else "нет запусков"))
    lines.append("Каждый шаг считается один раз на человека за день. Админ исключён.")
    if since > day:
        lines.append(f"Учёт действий начат {datetime.fromtimestamp(since, MSK):%d.%m %H:%M}. День неполный.")
    lines.append("Сводка с 10:00 МСК — " + ("включена · /daily off" if enabled else "выключена · /daily on"))
    return "\n".join(lines)
