
import os
import asyncio
import sqlite3
import random
import logging

from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import Message

# SETTINGS
TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
TZ = ZoneInfo("Europe/Moscow")
MAX_PARTICIPANTS = 20
REG_START = datetime(2026, 12, 1, 0, 0, tzinfo=TZ)
REG_END = datetime(2026, 12, 5, 0, 0, tzinfo=TZ)
DELIVERY_AT = datetime(2027, 1, 1, 0, 0, tzinfo=TZ)
REVEAL_AT = datetime(2027, 1, 2, 0, 0, tzinfo=TZ)

logging.basicConfig(level=logging.INFO)
log = logging.getLogger(__name__)

# DATABASE
db_path = os.getenv("DB_PATH", "/data/santa.db")
Path(db_path).parent.mkdir(parents=True, exist_ok=True)

db = sqlite3.connect(db_path)
db.execute("PRAGMA journal_mode=WAL")

db.executescript("""
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    username TEXT,
    recipient INTEGER,
    gift_mode INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS gifts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sender INTEGER NOT NULL,
    chat_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    delivered INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
);
""")
db.commit()

bot = Bot(token=TOKEN)
dp = Dispatcher()


def setting(key):
    row = db.execute(
        "SELECT value FROM settings WHERE key = ?", (key,)
    ).fetchone()
    return row[0] if row else None


def set_setting(key, value):
    db.execute(
        "INSERT OR REPLACE INTO settings VALUES (?, ?)",
        (key, str(value))
    )
    db.commit()


def is_admin(message):
    return message.from_user.id == ADMIN_ID


def registered(user_id):
    return db.execute(
        "SELECT id FROM users WHERE id = ?", (user_id,)
    ).fetchone() is not None


# START / REGISTRATION
@dp.message(Command("start"))
async def start(message: Message):
    user = message.from_user
    now = datetime.now(TZ)

    if registered(user.id):
        await message.answer(
            "Ты уже зарегистрирован в AVA DIGEST SECRET SANTA!\n\n"
            "Используй /help для просмотра команд."
        )
        return

    if setting("registration_open") != "1":
    await message.answer("Регистрация сейчас закрыта.")
    return
    
    count = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    
    if count >= MAX_PARTICIPANTS:
    await message.answer("Все 20 мест уже заняты!")
    return

    db.execute(
        "INSERT INTO users (id, name, username) VALUES (?, ?, ?)",
        (user.id, user.full_name, user.username)
    )
    db.commit()

    await message.answer(
        "Добро пожаловать в AVA DIGEST SECRET SANTA!\n\n"
        "Ты успешно зарегистрирован.\n"
        "Теперь ты участник нашей новогодней игры!\n\n"
        "Жди окончания регистрации и жеребьёвки."
    )


@dp.message(Command("help"))
async def help_command(message: Message):
    await message.answer(
        "AVA DIGEST SECRET SANTA\n\n"
        "/start — регистрация\n"
        "/myrecipient — узнать своего получателя\n"
        "/gift — начать отправку подарка\n"
        "/finishgift — закончить отправку подарка\n"
        "/stopgift — отменить отправку\n"
        "/help — список команд"
    )


# SECRET DRAW
@dp.message(Command("draw"))
async def draw(message: Message):
    if not is_admin(message):
        return

    if setting("draw_done") == "1":
        await message.answer("Жеребьёвка уже проведена.")
        return

    if datetime.now(TZ) < REG_END:
        await message.answer("Регистрация ещё не завершена.")
        return

    users = [
        row[0] for row in db.execute(
            "SELECT id FROM users ORDER BY id"
        ).fetchall()
    ]

    if len(users) < 2:
        await message.answer("Недостаточно участников.")
        return

    random.SystemRandom().shuffle(users)

    for i, sender in enumerate(users):
        recipient = users[(i + 1) % len(users)]
        db.execute(
            "UPDATE users SET recipient = ?, gift_mode = 0 WHERE id = ?",
            (recipient, sender)
        )

    db.commit()
    set_setting("draw_done", "1")

    for user_id in users:
        try:
            await bot.send_message(
                user_id,
                "ЖЕРЕБЬЁВКА ЗАВЕРШЕНА!\n\n"
                "Твой получатель уже определён.\n"
                "Нажми /myrecipient, чтобы узнать, кому ты даришь подарок.\n\n"
                "Сохраняй тайну!"
            )
        except Exception:
            log.exception("Cannot notify participant")

    await message.answer(
        f"Жеребьёвка завершена! Участников: {len(users)}.\n"
        "Личные пары доступны только самим участникам."
    )


# TEST DRAW — результат видит только администратор
@dp.message(Command("testdraw"))
async def test_draw(message: Message):
    if not is_admin(message):
        return

    users = db.execute(
        "SELECT id, name FROM users ORDER BY id"
    ).fetchall()

    if len(users) < 2:
        await message.answer("Для жеребьёвки нужно минимум 2 участника.")
        return

    shuffled = list(users)
    random.SystemRandom().shuffle(shuffled)

    result = ["ТЕСТОВАЯ ЖЕРЕБЬЁВКА\n"]
    for i, sender in enumerate(shuffled):
        recipient = shuffled[(i + 1) % len(shuffled)]
        result.append(
            f"{sender[1]} → {recipient[1]}"
        )

    await message.answer("\n".join(result))
# TEST REDRAW — повторная тестовая жеребьёвка
@dp.message(Command("testredraw"))
async def test_redraw(message: Message):
    if not is_admin(message):
        return

    users = db.execute(
        "SELECT id, name FROM users ORDER BY id"
    ).fetchall()

    if len(users) < 2:
        await message.answer("Для жеребьёвки нужно минимум 2 участника.")
        return

    shuffled = list(users)
    random.SystemRandom().shuffle(shuffled)

    result = ["ПОВТОРНАЯ ТЕСТОВАЯ ЖЕРЕБЬЁВКА\n"]

    for i, sender in enumerate(shuffled):
        recipient = shuffled[(i + 1) % len(shuffled)]
        result.append(f"{sender[1]} → {recipient[1]}")

    await message.answer("\n".join(result))
@dp.message(Command("myrecipient"))
async def my_recipient(message: Message):
    if not registered(message.from_user.id):
        await message.answer("Сначала зарегистрируйся через /start.")
        return

    row = db.execute(
        "SELECT recipient FROM users WHERE id = ?",
        (message.from_user.id,)
    ).fetchone()

    if not row or not row[0]:
        await message.answer("Жеребьёвка ещё не проведена.")
        return

    recipient = db.execute(
        "SELECT name FROM users WHERE id = ?", (row[0],)
    ).fetchone()

    await message.answer(
        f"ТВОЙ ПОЛУЧАТЕЛЬ:\n\n{recipient[0]}\n\n"
        "Помни: никому не рассказывай, кому готовишь подарок!"
    )


# GIFT COLLECTION
@dp.message(Command("gift"))
async def gift(message: Message):
    user_id = message.from_user.id

    row = db.execute(
        "SELECT recipient FROM users WHERE id = ?", (user_id,)
    ).fetchone()

    if not row or not row[0]:
        await message.answer("Сначала дождись жеребьёвки.")
        return

    if datetime.now(TZ) >= DELIVERY_AT:
        await message.answer("Приём подарков завершён.")
        return

    db.execute(
        "UPDATE users SET gift_mode = 1 WHERE id = ?", (user_id,)
    )
    db.commit()

    await message.answer(
        "РЕЖИМ ОТПРАВКИ ПОДАРКА ВКЛЮЧЁН!\n\n"
        "Теперь присылай фотографии, видео, GIF, документы "
        "и текстовые сообщения.\n\n"
        "Можно отправить несколько сообщений подряд.\n"
        "Когда закончишь, нажми /finishgift.\n\n"
        "Твой подарок будет сохранён и доставлен 1 января "
        "в 00:00 по Москве."
    )


@dp.message(Command("finishgift"))
async def finish_gift(message: Message):
    user_id = message.from_user.id

    db.execute(
        "UPDATE users SET gift_mode = 0 WHERE id = ?", (user_id,)
    )
    db.commit()

    count = db.execute(
        "SELECT COUNT(*) FROM gifts WHERE sender = ? AND delivered = 0",
        (user_id,)
    ).fetchone()[0]

    await message.answer(
        f"Отправка завершена!\n"
        f"Сообщений в твоём подарке: {count}.\n\n"
        "Подарок сохранён для новогодней доставки."
    )


@dp.message(Command("stopgift"))
async def stop_gift(message: Message):
    db.execute(
        "UPDATE users SET gift_mode = 0 WHERE id = ?",
        (message.from_user.id,)
    )
    db.commit()
    await message.answer("Режим отправки подарка выключен.")


# REDRAW — безопасный сброс настоящей жеребьёвки
@dp.message(Command("redraw"))
async def redraw(message: Message):
    if not is_admin(message):
        return

    if message.chat.type != "private":
        await message.answer(
            "Используй эту команду в личном чате с ботом."
        )
        return

    if setting("draw_done") != "1":
        await message.answer(
            "Жеребьёвка ещё не проводилась. "
            "Сбрасывать нечего."
        )
        return

 
    gifts_count = db.execute(
        "SELECT COUNT(*) FROM gifts"
    ).fetchone()[0]

    active_gifts = db.execute(
        "SELECT COUNT(*) FROM users WHERE gift_mode = 1"
    ).fetchone()[0]

    if gifts_count > 0 or active_gifts > 0:
        await message.answer(
            "Сброс невозможен!\n\n"
            f"Отправлено сообщений с подарками: {gifts_count}\n"
            f"Участников в режиме отправки: {active_gifts}\n\n"
            "Сначала необходимо завершить или отменить отправку подарков."
        )
        return
    db.execute(
        "UPDATE users SET recipient = NULL"
    )
    db.commit()
    set_setting("draw_done", "0")

    await message.answer(
        "СТАРАЯ ЖЕРЕБЬЁВКА ОТМЕНЕНА!\n\n"
        "Все прежние пары сброшены.\n"
        "Участники снова смогут узнать получателя "
        "после следующей жеребьёвки.\n\n"
        "Для новой жеребьёвки используй /draw."
    )

@dp.message(Command("pairs"))
async def show_pairs(message: Message):
    if not is_admin(message):
        return

    if message.chat.type != "private":
        await message.answer(
            "Открой личный чат с ботом для просмотра пар."
        )
        return

    rows = db.execute("""
        SELECT giver.name, giver.username,
               receiver.name, receiver.username
        FROM users AS giver
        JOIN users AS receiver
            ON giver.recipient = receiver.id
        ORDER BY giver.name
    """).fetchall()

    if not rows:
        await message.answer("Пары пока не найдены.")
        return

    result = ["🎅 ПОЛНЫЙ СПИСОК ПАР:\n"]

    for giver, giver_username, receiver, receiver_username in rows:
        giver_label = giver
        receiver_label = receiver

        if giver_username:
            giver_label += f" (@{giver_username})"

        if receiver_username:
            receiver_label += f" (@{receiver_username})"

        result.append(f"{giver_label} → {receiver_label}")

    await message.answer("\n".join(result))

@dp.message(Command("admin"))
async def admin_panel(message: Message):
    if not is_admin(message):
        return

    participants = db.execute(
        "SELECT COUNT(*) FROM users"
    ).fetchone()[0]

    senders = db.execute(
        "SELECT COUNT(DISTINCT sender) FROM gifts"
    ).fetchone()[0]

    await message.answer(
        "AVA DIGEST — ADMIN PANEL\n\n"
        f"Участников: {participants}\n"
        f"Участников, отправивших подарки: {senders}\n"
        f"Жеребьёвка: "
        f"{'проведена' if setting('draw_done') == '1' else 'не проведена'}\n\n"
        "Команды:\n"
        "/pairs — просмотр всех пар\n"
        "/draw — провести жеребьёвку"
    )

# PARTICIPANTS LIST
@dp.message(Command("participants"))
async def list_participants(message: Message):
    if not is_admin(message):
        return

    rows = db.execute(
        "SELECT id, name, username FROM users ORDER BY name"
    ).fetchall()

    if not rows:
        await message.answer("Участников пока нет.")
        return

    result = ["СПИСОК УЧАСТНИКОВ:\n"]

    for user_id, name, username in rows:
        label = f"@{username}" if username else "без username"
        result.append(f"{name} — {label}\nID: {user_id}")

    await message.answer("\n\n".join(result))


# REMOVE PARTICIPANT
@dp.message(Command("remove"))
async def remove_participant(message: Message):
    if not is_admin(message):
        return

    if setting("draw_done"):
        await message.answer(
            "После жеребьёвки удаление участников заблокировано."
        )
        return

    parts = (message.text or "").split(maxsplit=1)

    if len(parts) < 2 or not parts[1].isdigit():
        await message.answer(
            "Укажи Telegram ID участника.\n"
            "Сначала используй /participants,\n"
            "затем /remove ID"
        )
        return

    user_id = int(parts[1])

    row = db.execute(
        "SELECT name FROM users WHERE id = ?",
        (user_id,)
    ).fetchone()

    if not row:
        await message.answer("Участник с таким ID не найден.")
        return

    db.execute(
        "UPDATE users SET recipient = NULL WHERE recipient = ?",
        (user_id,)
    )

    db.execute(
        "DELETE FROM users WHERE id = ?",
        (user_id,)
    )

    db.commit()

    await message.answer(
        f"Участник {row[0]} удалён из списка."
    )

# SAVE GIFT MESSAGES
@dp.message(F.text | F.photo | F.video | F.animation | F.document | F.audio | F.voice | F.video_note | F.sticker)
async def receive_gift(message: Message):
    user_id = message.from_user.id

    row = db.execute(
        "SELECT recipient, gift_mode FROM users WHERE id = ?",
        (user_id,)
    ).fetchone()

    if not row or not row[0] or not row[1]:
        return

    if datetime.now(TZ) >= DELIVERY_AT:
        await message.answer("Приём подарков завершён.")
        return

    db.execute(
        "INSERT INTO gifts (sender, chat_id, message_id) VALUES (?, ?, ?)",
        (user_id, message.chat.id, message.message_id)
    )
    db.commit()

    await message.answer(
        "Сохранено! Можешь отправить следующее сообщение "
        "или нажать /finishgift."
    )


# ADMIN PANEL WITHOUT ACCESS TO PAIRS
@dp.message(Command("admin"))
async def admin(message: Message):
    if not is_admin(message):
        return

    participants = db.execute(
        "SELECT COUNT(*) FROM users"
    ).fetchone()[0]

    senders = db.execute(
        "SELECT COUNT(DISTINCT sender) FROM gifts"
    ).fetchone()[0]

    await message.answer(
        "AVA DIGEST — ADMIN PANEL\n\n"
        f"Участников: {participants}\n"
        f"Участников, отправивших подарки: {senders}\n"
        f"Жеребьёвка: {'проведена' if setting('draw_done') == '1' else 'не проведена'}\n"
        f"Доставка: {'завершена' if setting('delivery_done') == '1' else 'ожидается'}\n\n"
        "Команды:\n"
        "/draw — провести жеребьёвку\n"
        "/admin — обновить статистику"
    )


# DELIVERY AT JANUARY 1, 00:00 MOSCOW TIME
async def deliver_gifts():
    if setting("delivery_done") == "1":
        return

    if setting("draw_done") != "1":
        log.warning("Draw not completed; gifts cannot be delivered.")
        return

    rows = db.execute("""
        SELECT gifts.id, gifts.sender, gifts.chat_id,
               gifts.message_id, users.recipient
        FROM gifts
        JOIN users ON users.id = gifts.sender
        WHERE gifts.delivered = 0
        ORDER BY gifts.id
    """).fetchall()

    failed = False
    notified = set()

    for gift_id, sender, chat_id, message_id, recipient in rows:
        try:
            if recipient not in notified:
                await bot.send_message(
                    recipient,
                    "С НОВЫМ ГОДОМ!\n\n"
                    "Твой Тайный Санта подготовил для тебя подарок!"
                )
                notified.add(recipient)

            await bot.copy_message(
                chat_id=recipient,
                from_chat_id=chat_id,
                message_id=message_id
            )

            db.execute(
                "UPDATE gifts SET delivered = 1 WHERE id = ?",
                (gift_id,)
            )
            db.commit()

        except Exception:
            failed = True
            log.exception("Gift delivery failed: %s", gift_id)

    if not failed:
        set_setting("delivery_done", "1")
        log.info("Gift delivery completed.")


# REVEAL ON JANUARY 2, 00:00 MOSCOW TIME
async def reveal_santas():
    if setting("reveal_done") == "1":
        return

    users = db.execute(
        "SELECT id, recipient FROM users WHERE recipient IS NOT NULL"
    ).fetchall()

    failed = False

    for sender, recipient in users:
        try:
            name = db.execute(
                "SELECT name FROM users WHERE id = ?", (sender,)
            ).fetchone()[0]

            await bot.send_message(
                recipient,
                f"ТВОЙ ТАЙНЫЙ САНТА — {name}!\n\n"
                "Надеемся, твой подарок сделал этот Новый год теплее!"
            )
        except Exception:
            failed = True
            log.exception("Reveal failed")

    if not failed:
        set_setting("reveal_done", "1")


# PERSISTENT SCHEDULER
async def scheduler():
    while True:
        now = datetime.now(TZ)

        if now >= DELIVERY_AT and setting("delivery_done") != "1":
            await deliver_gifts()

        if now >= REVEAL_AT and setting("reveal_done") != "1":
            await reveal_santas()

        await asyncio.sleep(30)


async def main():
    if not TOKEN:
        raise RuntimeError("BOT_TOKEN is missing")

    if not ADMIN_ID:
        raise RuntimeError("ADMIN_ID is missing")

    asyncio.create_task(scheduler())
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())

