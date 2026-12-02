import os
import asyncio
import sqlite3
import random
import logging
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import Message

# SETTINGS
TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
TZ = ZoneInfo("Europe/Moscow")
MAX_PARTICIPANTS = 20
DELIVERY_AT = datetime(2027, 1, 1, 0, 0, tzinfo=TZ)
REVEAL_AT = datetime(2027, 1, 2, 0, 0, tzinfo=TZ)

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("ava_santa")
if not TOKEN:
    raise RuntimeError("BOT_TOKEN is missing")
if not ADMIN_ID:
    raise RuntimeError("ADMIN_ID is missing")

# DATABASE: existing users/gifts/settings tables are reused, not deleted.
db_path = os.getenv("DB_PATH", "/app/data/santa.db")
Path(db_path).parent.mkdir(parents=True, exist_ok=True)
db = sqlite3.connect(db_path, timeout=30)
db.execute("PRAGMA journal_mode=WAL")
db.executescript("""
CREATE TABLE IF NOT EXISTS users (
 id INTEGER PRIMARY KEY, name TEXT NOT NULL, username TEXT,
 recipient INTEGER, gift_mode INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS gifts (
 id INTEGER PRIMARY KEY AUTOINCREMENT, sender INTEGER NOT NULL,
 chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL, delivered INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS wishlists (user_id INTEGER PRIMARY KEY, wish TEXT NOT NULL);
""")
db.commit()


def setting(key):
    row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def set_setting(key, value):
    db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", (key, str(value)))
    db.commit()


# On upgrade, keep registration open unless a previous manual setting exists.
for key, value in (("registration_open", "1"), ("draw_done", "0"),
                   ("delivery_done", "0"), ("reveal_done", "0")):
    if setting(key) is None:
        set_setting(key, value)

bot = Bot(token=TOKEN)
dp = Dispatcher()


def is_admin(message):
    return bool(message.from_user and message.from_user.id == ADMIN_ID)


def registered(uid):
    return db.execute("SELECT 1 FROM users WHERE id=?", (uid,)).fetchone() is not None


def count_users():
    return db.execute("SELECT COUNT(*) FROM users").fetchone()[0]


def arg(message):
    text = message.text or message.caption or ""
    parts = text.split(maxsplit=1)
    return parts[1].strip() if len(parts) > 1 else ""


async def admin_check(message):
    if not is_admin(message):
        return False
    if message.chat.type != "private":
        await message.answer("Используй команду в личном чате с ботом.")
        return False
    return True


async def send_long(chat_id, text):
    while text:
        if len(text) <= 3900:
            await bot.send_message(chat_id, text)
            return
        cut = text.rfind("\n", 0, 3900)
        if cut < 1000:
            cut = 3900
        await bot.send_message(chat_id, text[:cut])
        text = text[cut:].lstrip()


# REGISTRATION
@dp.message(Command("start"))
async def start(message: Message):
    u = message.from_user
    if not u:
        return
    if registered(u.id):
        await message.answer("Ты уже зарегистрирован в AVA DIGEST SECRET SANTA!\nИспользуй /help.")
        return
    if setting("draw_done") == "1":
        await message.answer("Регистрация завершена: жеребьёвка уже проведена.")
        return
    if setting("registration_open") != "1":
        await message.answer("Регистрация сейчас закрыта.")
        return
    n = count_users()
    if n >= MAX_PARTICIPANTS:
        await message.answer(f"Все {MAX_PARTICIPANTS} мест уже заняты!")
        return
    db.execute("INSERT INTO users (id,name,username) VALUES (?,?,?)",
               (u.id, u.full_name, u.username))
    db.commit()
    await message.answer(
        "Добро пожаловать в AVA DIGEST SECRET SANTA!\n"
        f"Ты зарегистрирован. Участников: {n+1}/{MAX_PARTICIPANTS}."
    )


@dp.message(Command("open"))
async def open_reg(message: Message):
    if not await admin_check(message):
        return
    if setting("draw_done") == "1":
        await message.answer("Жеребьёвка уже проведена. Для сброса используй /redraw.")
        return
    n = count_users()
    if n >= MAX_PARTICIPANTS:
        await message.answer(f"Все {MAX_PARTICIPANTS} мест заняты.")
        return
    set_setting("registration_open", "1")
    await message.answer(f"Регистрация открыта. Участников: {n}/{MAX_PARTICIPANTS}.")


@dp.message(Command("close"))
async def close_reg(message: Message):
    if not await admin_check(message):
        return
    set_setting("registration_open", "0")
    await message.answer(f"Регистрация закрыта. Участников: {count_users()}/{MAX_PARTICIPANTS}. Теперь можно /draw.")


@dp.message(Command("status"))
async def status(message: Message):
    n = count_users()
    reg = "открыта" if setting("registration_open") == "1" else "закрыта"
    draw = "проведена" if setting("draw_done") == "1" else "не проведена"
    if is_admin(message):
        senders = db.execute("SELECT COUNT(DISTINCT sender) FROM gifts").fetchone()[0]
        await message.answer(
            f"Статус игры\nРегистрация: {reg}\nУчастники: {n}/{MAX_PARTICIPANTS}\n"
            f"Жеребьёвка: {draw}\nОтправителей подарков: {senders}\n"
            f"Доставка: {setting('delivery_done')}\nРаскрытие: {setting('reveal_done')}"
        )
    else:
        await message.answer(f"Регистрация {reg}. Участников: {n}/{MAX_PARTICIPANTS}.")


@dp.message(Command("help"))
async def help_cmd(message: Message):
    s = (
        "AVA DIGEST SECRET SANTA\n\n"
        "Участникам:\n/start — регистрация\n/myrecipient — узнать получателя\n"
        "/wishlist — добавить/посмотреть пожелания\n/recipientwish — пожелания получателя\n"
        "/gift — отправить подарок\n/finishgift — закончить отправку\n"
        "/stopgift — выключить режим отправки\n/giftstatus — статус подарка\n"
        "/mygifts — статистика подарков\n/fortune — предсказание\n/rules — правила\n\n"
    )
    if is_admin(message):
        s += (
            "Администратору:\n/open /close /status — регистрация\n"
            "/draw — настоящая жеребьёвка\n/testdraw /testredraw — тестовые жеребьёвки\n"
            "/redraw или /resetdraw — сброс настоящей жеребьёвки\n"
            "/pairs — все пары\n/participants — список участников\n"
            "/remove ID — удалить участника\n/admin /stats — статистика\n"
            "/announce ТЕКСТ — рассылка\n/reveal — раскрытие после 2 января\n"
        )
    await message.answer(s)


@dp.message(Command("rules"))
async def rules(message: Message):
    await message.answer(
        "ПРАВИЛА\n1. Зарегистрируйся через /start.\n"
        "2. Дождись закрытия регистрации и жеребьёвки.\n"
        "3. Узнай получателя через /myrecipient.\n"
        "4. Отправь подарок через /gift и закончи /finishgift.\n"
        "5. Подарки доставляются 1 января 2027 года в 00:00 по Москве.\n"
        "6. Тайные Санты раскрываются 2 января 2027 года в 00:00 по Москве.\n"
        "Не раскрывай получателя заранее!"
    )


# DRAW
@dp.message(Command("draw"))
async def draw(message: Message):
    if not await admin_check(message):
        return
    if setting("draw_done") == "1":
        await message.answer("Настоящая жеребьёвка уже проведена.")
        return
    if setting("registration_open") == "1":
        await message.answer("Сначала закрой регистрацию командой /close.")
        return
    ids = [r[0] for r in db.execute("SELECT id FROM users ORDER BY id").fetchall()]
    if len(ids) < 2:
        await message.answer("Нужно минимум 2 участника.")
        return
    random.SystemRandom().shuffle(ids)
    pairs = [(ids[(i+1) % len(ids)], giver) for i, giver in enumerate(ids)]
    db.execute("BEGIN IMMEDIATE")
    try:
        for recipient, giver in pairs:
            db.execute("UPDATE users SET recipient=?, gift_mode=0 WHERE id=?", (recipient, giver))
        db.execute("INSERT OR REPLACE INTO settings VALUES ('draw_done','1')")
        db.commit()
    except Exception:
        db.rollback()
        raise
    for uid in ids:
        try:
            await bot.send_message(uid, "ЖЕРЕБЬЁВКА ЗАВЕРШЕНА!\nНажми /myrecipient, чтобы узнать получателя. Сохраняй тайну!")
        except Exception:
            log.exception("Draw notification failed for %s", uid)
    await message.answer(f"Жеребьёвка завершена. Участников: {len(ids)}.")


async def test_draw(message, title):
    if not await admin_check(message):
        return
    rows = db.execute("SELECT id,name FROM users ORDER BY id").fetchall()
    if len(rows) < 2:
        await message.answer("Для теста нужно минимум 2 участника.")
        return
    random.SystemRandom().shuffle(rows)
    lines = [title, ""]
    for i, giver in enumerate(rows):
        receiver = rows[(i+1) % len(rows)]
        lines.append(f"{giver[1]} → {receiver[1]}")
    await send_long(message.chat.id, "\n".join(lines))


@dp.message(Command("testdraw"))
async def testdraw(message: Message):
    await test_draw(message, "ТЕСТОВАЯ ЖЕРЕБЬЁВКА")


@dp.message(Command("testredraw"))
async def testredraw(message: Message):
    await test_draw(message, "ПОВТОРНАЯ ТЕСТОВАЯ ЖЕРЕБЬЁВКА")


@dp.message(Command("myrecipient"))
async def myrecipient(message: Message):
    row = db.execute("SELECT recipient FROM users WHERE id=?", (message.from_user.id,)).fetchone()
    if not row:
        await message.answer("Сначала зарегистрируйся через /start.")
        return
    if not row[0]:
        await message.answer("Жеребьёвка ещё не проведена.")
        return
    name = db.execute("SELECT name FROM users WHERE id=?", (row[0],)).fetchone()
    await message.answer(f"ТВОЙ ПОЛУЧАТЕЛЬ:\n\n{name[0]}\n\nСохраняй тайну!")


# WISHLISTS
@dp.message(Command("wishlist"))
async def wishlist(message: Message):
    uid = message.from_user.id
    if not registered(uid):
        await message.answer("Сначала зарегистрируйся через /start.")
        return
    wish = arg(message)
    if wish:
        db.execute("INSERT OR REPLACE INTO wishlists VALUES (?,?)", (uid, wish[:1000]))
        db.commit()
        await message.answer("Пожелания сохранены.")
    else:
        row = db.execute("SELECT wish FROM wishlists WHERE user_id=?", (uid,)).fetchone()
        await message.answer(f"Твои пожелания:\n{row[0]}" if row else "Пожеланий нет. Добавь: /wishlist текст пожеланий")


@dp.message(Command("recipientwish"))
async def recipientwish(message: Message):
    row = db.execute("SELECT recipient FROM users WHERE id=?", (message.from_user.id,)).fetchone()
    if not row or not row[0]:
        await message.answer("Сначала дождись жеребьёвки.")
        return
    wish = db.execute("SELECT wish FROM wishlists WHERE user_id=?", (row[0],)).fetchone()
    await message.answer(f"Пожелания получателя:\n{wish[0]}" if wish else "Получатель пока не оставил пожеланий.")


# GIFT MODE AND COLLECTION
@dp.message(Command("gift"))
async def gift(message: Message):
    row = db.execute("SELECT recipient FROM users WHERE id=?", (message.from_user.id,)).fetchone()
    if not row:
        await message.answer("Сначала зарегистрируйся через /start.")
        return
    if not row[0] or setting("draw_done") != "1":
        await message.answer("Сначала дождись настоящей жеребьёвки.")
        return
    if datetime.now(TZ) >= DELIVERY_AT:
        await message.answer("Приём подарков завершён.")
        return
    db.execute("UPDATE users SET gift_mode=1 WHERE id=?", (message.from_user.id,))
    db.commit()
    await message.answer(
        "РЕЖИМ ПОДАРКА ВКЛЮЧЁН!\nОтправляй текст, фото, видео, GIF, документы, аудио, голосовые и стикеры.\n"
        "Можно несколько сообщений. Закончив, нажми /finishgift.\n"
        "Подарок будет анонимно доставлен 1 января 2027 года в 00:00 по Москве."
    )


@dp.message(Command("finishgift"))
async def finishgift(message: Message):
    uid = message.from_user.id
    db.execute("UPDATE users SET gift_mode=0 WHERE id=?", (uid,))
    db.commit()
    n = db.execute("SELECT COUNT(*) FROM gifts WHERE sender=? AND delivered=0", (uid,)).fetchone()[0]
    await message.answer(f"Отправка завершена. Сохранено сообщений: {n}.")


@dp.message(Command("stopgift"))
async def stopgift(message: Message):
    db.execute("UPDATE users SET gift_mode=0 WHERE id=?", (message.from_user.id,))
    db.commit()
    await message.answer("Режим отправки выключен. Уже сохранённые сообщения останутся в подарке.")


@dp.message(Command("giftstatus"))
async def giftstatus(message: Message):
    row = db.execute("SELECT gift_mode FROM users WHERE id=?", (message.from_user.id,)).fetchone()
    if not row:
        await message.answer("Ты не зарегистрирован.")
        return
    total, delivered = db.execute("SELECT COUNT(*), COALESCE(SUM(delivered),0) FROM gifts WHERE sender=?", (message.from_user.id,)).fetchone()
    await message.answer(
        f"Режим: {'включён' if row[0] else 'выключен'}\n"
        f"Сохранено: {total}\nДоставлено: {delivered}\nОжидает: {total-delivered}"
    )


@dp.message(Command("mygifts"))
async def mygifts(message: Message):
    uid = message.from_user.id
    sent = db.execute("SELECT COUNT(*) FROM gifts WHERE sender=?", (uid,)).fetchone()[0]
    received = db.execute(
        "SELECT COUNT(*) FROM gifts JOIN users giver ON gifts.sender=giver.id WHERE giver.recipient=?",
        (uid,)
    ).fetchone()[0]
    await message.answer(f"Отправлено сообщений: {sent}\nПолучено сообщений: {received}")


# This catch-all must remain below every command handler.
@dp.message(F.text | F.photo | F.video | F.animation | F.document | F.audio | F.voice | F.video_note | F.sticker)
async def receive_gift(message: Message):
    if not message.from_user:
        return
    row = db.execute("SELECT recipient,gift_mode FROM users WHERE id=?", (message.from_user.id,)).fetchone()
    if not row or not row[0] or not row[1]:
        return
    if datetime.now(TZ) >= DELIVERY_AT:
        await message.answer("Приём подарков завершён.")
        return
    db.execute(
        "INSERT INTO gifts (sender,chat_id,message_id,delivered) VALUES (?,?,?,0)",
        (message.from_user.id, message.chat.id, message.message_id)
    )
    db.commit()
    await message.answer("Сохранено! Можешь отправить следующее сообщение или /finishgift.")


# RESET DRAW — preserve participants, block if gifts exist
@dp.message(Command("redraw", "resetdraw"))
async def redraw(message: Message):
    if not await admin_check(message):
        return
    if setting("draw_done") != "1":
        await message.answer("Жеребьёвка ещё не проводилась.")
        return
    gifts = db.execute("SELECT COUNT(*) FROM gifts").fetchone()[0]
    active = db.execute("SELECT COUNT(*) FROM users WHERE gift_mode=1").fetchone()[0]
    if gifts or active:
        await message.answer(f"Сброс заблокирован: сохранённых сообщений {gifts}, активных режимов {active}.")
        return
    db.execute("UPDATE users SET recipient=NULL,gift_mode=0")
    db.commit()
    set_setting("draw_done", "0")
    set_setting("registration_open", "0")
    await message.answer("Жеребьёвка сброшена. Участники сохранены. Регистрация закрыта.")


# ADMIN TOOLS
@dp.message(Command("pairs"))
async def pairs(message: Message):
    if not await admin_check(message):
        return
    rows = db.execute("""
        SELECT a.name,a.username,b.name,b.username
        FROM users a JOIN users b ON a.recipient=b.id ORDER BY a.name
    """).fetchall()
    if not rows:
        await message.answer("Пары пока не найдены.")
        return
    lines = ["ПОЛНЫЙ СПИСОК ПАР:", ""]
    for a, au, b, bu in rows:
        lines.append(f"{a}{' (@'+au+')' if au else ''} → {b}{' (@'+bu+')' if bu else ''}")
    await send_long(message.chat.id, "\n".join(lines))


@dp.message(Command("participants"))
async def participants(message: Message):
    if not await admin_check(message):
        return
    rows = db.execute("SELECT id,name,username FROM users ORDER BY name").fetchall()
    if not rows:
        await message.answer("Участников пока нет.")
        return
    lines = [f"УЧАСТНИКИ {len(rows)}/{MAX_PARTICIPANTS}", ""]
    for uid, name, username in rows:
        lines.append(f"{name} — {'@'+username if username else 'без username'}\nID: {uid}")
    await send_long(message.chat.id, "\n\n".join(lines))


@dp.message(Command("remove"))
async def remove(message: Message):
    if not await admin_check(message):
        return
    if setting("draw_done") == "1":
        await message.answer("После жеребьёвки удаление запрещено.")
        return
    value = arg(message)
    if not value.isdigit():
        await message.answer("Формат: /remove TELEGRAM_ID")
        return
    uid = int(value)
    row = db.execute("SELECT name FROM users WHERE id=?", (uid,)).fetchone()
    if not row:
        await message.answer("Участник не найден.")
        return
    if db.execute("SELECT COUNT(*) FROM gifts WHERE sender=?", (uid,)).fetchone()[0]:
        await message.answer("У участника есть сохранённые подарки; удаление заблокировано.")
        return
    db.execute("UPDATE users SET recipient=NULL WHERE recipient=?", (uid,))
    db.execute("DELETE FROM wishlists WHERE user_id=?", (uid,))
    db.execute("DELETE FROM users WHERE id=?", (uid,))
    db.commit()
    await message.answer(f"{row[0]} удалён. Участников: {count_users()}/{MAX_PARTICIPANTS}.")


@dp.message(Command("admin"))
async def admin(message: Message):
    if not await admin_check(message):
        return
    senders = db.execute("SELECT COUNT(DISTINCT sender) FROM gifts").fetchone()[0]
    gifts = db.execute("SELECT COUNT(*) FROM gifts").fetchone()[0]
    await message.answer(
        f"ADMIN PANEL\nУчастники: {count_users()}/{MAX_PARTICIPANTS}\n"
        f"Регистрация: {'открыта' if setting('registration_open')=='1' else 'закрыта'}\n"
        f"Жеребьёвка: {'проведена' if setting('draw_done')=='1' else 'не проведена'}\n"
        f"Отправителей подарков: {senders}\nСообщений-подарков: {gifts}"
    )


@dp.message(Command("stats"))
async def stats(message: Message):
    await admin(message)


@dp.message(Command("announce"))
async def announce(message: Message):
    if not await admin_check(message):
        return
    ids = [r[0] for r in db.execute("SELECT id FROM users").fetchall()]
    source = message.reply_to_message
    text = arg(message)
    if not source and not text:
        await message.answer("Напиши /announce текст или ответь командой на сообщение/медиа.")
        return
    sent = failed = 0
    for uid in ids:
        try:
            if source:
                await bot.copy_message(uid, source.chat.id, source.message_id)
            else:
                await bot.send_message(uid, text)
            sent += 1
        except Exception:
            failed += 1
            log.exception("Broadcast failed for %s", uid)
    await message.answer(f"Рассылка завершена. Успешно: {sent}, ошибки: {failed}.")


# FUN AND REVEAL
FORTUNES = [
    "В новом году тебя ждёт приятный сюрприз.",
    "Скоро исполнится маленькое желание, которое ты давно откладывал.",
    "Тебя ждёт знакомство, которое подарит много поводов улыбаться.",
    "В новом году смелая идея приведёт к удачному результату.",
    "Самый тёплый момент года может начаться с обычного сообщения."
]


@dp.message(Command("fortune"))
async def fortune(message: Message):
    await message.answer("ТВОЁ НОВОГОДНЕЕ ПРЕДСКАЗАНИЕ:\n\n" + random.choice(FORTUNES))


async def reveal_santas():
    if setting("reveal_done") == "1":
        return "Раскрытие уже проведено."
    if setting("draw_done") != "1":
        return "Сначала нужно провести настоящую жеребьёвку."
    rows = db.execute("SELECT id,recipient FROM users WHERE recipient IS NOT NULL").fetchall()
    failed = False
    for giver_id, receiver_id in rows:
        try:
            name = db.execute("SELECT name FROM users WHERE id=?", (giver_id,)).fetchone()
            if name:
                await bot.send_message(receiver_id, f"ТВОЙ ТАЙНЫЙ САНТА — {name[0]}!\n\nНадеемся, подарок порадовал тебя!")
        except Exception:
            failed = True
            log.exception("Reveal failed for %s", receiver_id)
    if not failed:
        set_setting("reveal_done", "1")
        return f"Раскрытие завершено. Уведомлений: {len(rows)}."
    return "Часть сообщений не доставлена. Повторная попытка будет автоматической."


@dp.message(Command("reveal"))
async def reveal_command(message: Message):
    if not await admin_check(message):
        return
    if datetime.now(TZ) < REVEAL_AT:
        await message.answer("Раскрытие запланировано на 2 января 2027 года, 00:00 по Москве.")
        return
    await message.answer(await reveal_santas())


# AUTOMATIC DELIVERY AND REVEAL
async def deliver_gifts():
    if setting("delivery_done") == "1" or setting("draw_done") != "1":
        return
    rows = db.execute("""
        SELECT gifts.id,gifts.chat_id,gifts.message_id,users.recipient
        FROM gifts JOIN users ON users.id=gifts.sender
        WHERE gifts.delivered=0 ORDER BY gifts.id
    """).fetchall()
    failed = False
    notified = set()
    for gift_id, source_chat, source_message, receiver in rows:
        try:
            if receiver not in notified:
                await bot.send_message(receiver, "С НОВЫМ ГОДОМ! Твой Тайный Санта подготовил для тебя подарок!")
                notified.add(receiver)
            await bot.copy_message(receiver, source_chat, source_message)
            db.execute("UPDATE gifts SET delivered=1 WHERE id=?", (gift_id,))
            db.commit()
        except Exception:
            failed = True
            log.exception("Delivery failed for gift %s", gift_id)
    if not failed:
        set_setting("delivery_done", "1")
        log.info("Gift delivery completed")


async def scheduler():
    while True:
        try:
            now = datetime.now(TZ)
            if now >= DELIVERY_AT and setting("delivery_done") != "1":
                await deliver_gifts()
            if now >= REVEAL_AT and setting("reveal_done") != "1":
                await reveal_santas()
        except Exception:
            log.exception("Scheduler error")
        await asyncio.sleep(30)


async def main():
    asyncio.create_task(scheduler())
    log.info("Bot started; users=%s, registration=%s, draw=%s",
             count_users(), setting("registration_open"), setting("draw_done"))
    await dp.start_polling(bot)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    finally:
        db.close()
