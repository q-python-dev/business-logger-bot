"""Private, link-only polls. Only built-in choices, no contact lists or free text."""

import secrets
from urllib.parse import urlencode

DAY = 86400
TOPICS = {
    "fun": ("Чем займёмся?", ("🎮 Поиграем", "🍿 Посмотрим фильм", "🚶 Погуляем", "🎧 Созвонимся")),
    "movie": ("Что смотрим?", ("😂 Комедию", "🪐 Фантастику", "🔎 Детектив", "🎨 Мультфильм")),
    "when": ("Когда все свободны?", ("☀️ Днём", "🌇 Вечером", "📅 В выходные")),
    "power": ("Какую силу выбираешь?", ("⏸ Остановка времени", "🌀 Телепортация", "🪶 Полёт", "⏪ Перемотка дня")),
}


def migrate(db):
    db.execute("""CREATE TABLE IF NOT EXISTS friend_plans(
        code TEXT PRIMARY KEY, creator INTEGER NOT NULL, topic TEXT NOT NULL,
        created INTEGER NOT NULL, closed INTEGER NOT NULL DEFAULT 0)""")
    db.execute("CREATE INDEX IF NOT EXISTS plan_expiry ON friend_plans(created)")
    db.execute("CREATE INDEX IF NOT EXISTS plans_by_author ON friend_plans(creator,created)")
    db.execute("""CREATE TABLE IF NOT EXISTS friend_votes(
        code TEXT NOT NULL, voter INTEGER NOT NULL, choice INTEGER NOT NULL,
        PRIMARY KEY(code,voter))""")


def clean(db, now):
    with db:
        db.execute("""DELETE FROM friend_votes WHERE code IN
            (SELECT code FROM friend_plans WHERE created<=?)""", (now - DAY,))
        db.execute("DELETE FROM friend_plans WHERE created<=?", (now - DAY,))


def available(db, code, now):
    return db.execute("""SELECT creator, topic, created, closed FROM friend_plans
        WHERE code=? AND created>?""", (code, now - DAY)).fetchone()


def owned(db, uid, now):
    return db.execute("""SELECT code, topic, closed FROM friend_plans
        WHERE creator=? AND created>? ORDER BY created DESC, rowid DESC""",
                      (uid, now - DAY)).fetchall()


def create(db, uid, topic, now):
    if topic not in TOPICS:
        raise ValueError("Такого вопроса нет.")
    with db:
        db.execute("BEGIN IMMEDIATE")
        if len(owned(db, uid, now)) >= 3:
            raise ValueError("Можно создать три опроса за сутки. Результаты доступны в «Моих планах».")
        code = secrets.token_urlsafe(16)
        db.execute("INSERT INTO friend_plans(code,creator,topic,created) VALUES(?,?,?,?)",
                   (code, uid, topic, now))
    return code


def view(db, uid, code, now, username, action="show", choice=None):
    """No awaits inside the transaction. A second vote replaces the first."""
    with db:
        row = available(db, code, now)
        if not row:
            raise ValueError("Опрос закончился или ссылка неверная.")
        creator, topic, created, closed = row
        question, answers = TOPICS[topic]
        if action == "close":
            if creator != uid:
                raise ValueError("Завершить опрос может только автор.")
            db.execute("UPDATE friend_plans SET closed=1 WHERE code=?", (code,))
            closed = True
        elif action in ("vote", "undo"):
            if closed:
                raise ValueError("Голосование уже завершено.")
            if action == "undo":
                db.execute("DELETE FROM friend_votes WHERE code=? AND voter=?", (code, uid))
            else:
                if type(choice) is not int or not 0 <= choice < len(answers):
                    raise ValueError("Выбери один из вариантов.")
                db.execute("""INSERT INTO friend_votes VALUES(?,?,?)
                    ON CONFLICT(code,voter) DO UPDATE SET choice=excluded.choice""",
                           (code, uid, choice))
        elif action != "show":
            raise ValueError("Неизвестное действие.")
        counts = [0] * len(answers)
        own = None
        for index, n, mine in db.execute("""SELECT choice, count(*), max(voter=?)
                FROM friend_votes WHERE code=? GROUP BY choice""", (uid, code)):
            counts[index] = n
            if mine:
                own = index
    link = f"https://t.me/{username}?start=plan_{code}"
    share = "https://t.me/share/url?" + urlencode({"url": link, "text": question + " Давай решим вместе!"})
    result = ""
    if sum(counts) >= 2:
        best = max(counts)
        if counts.count(best) > 1:
            result = "Ничья" if closed else "Пока поровну"
        else:
            result = ("Выбрали" if closed else "Лидирует") + " · " + answers[counts.index(best)]
    return dict(code=code, question=question, answers=answers, counts=counts, mine=own, result=result,
                owner=creator == uid, closed=bool(closed), expires=created + DAY, link=link, share=share)
