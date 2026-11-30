
import os
import sqlite3
import random
import asyncio
import logging

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import Message

TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))

logging.basicConfig(level=logging.INFO)

db = sqlite3.connect("santa.db")
db.execute("""
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    name TEXT,
    username TEXT,
    recipient INTEGER,
    gift_mode INTEGER DEFAULT 0
)
""")
db.commit()

bot = Bot(token=TOKEN)
dp = Dispatcher()


def is_admin(message):
    return message.from_user.id == ADMIN_ID


@dp.message(Command("start"))
async def start(message: Message):
    user = message.from_user
    db.execute(
        "INSERT OR IGNORE INTO users (id, name, username) VALUES (?, ?, ?)",
        (user.id, user.full_name, user.username)
    )
    db.commit()

    await message.answer(
        "Добро пожаловать в AVA DIGEST SECRET SANTA!\n\n"
        "Ты зарегистрирован в нашей новогодней игре.\n\n"
        "Команды:\n"
        "/myrecipient — узнать получателя\n"
        "/gift — отправить подарок\n"
        "/stopgift — отменить отправку"
    )


@dp.message(Command("id"))
async def get_id(message: Message):
    await message.answer(f"Твой Telegram ID: {message.from_user.id}")


@dp.message(Command("myrecipient"))
async def my_recipient(message: Message):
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
        f"Твой получатель: {recipient[0]}\n\n"
        "Сохраняй тайну!"
    )


@dp.message(Command("gift"))
async def gift(message: Message):
    row = db.execute(
        "SELECT recipient FROM users WHERE id = ?",
        (message.from_user.id,)
    ).fetchone()

    if not row or not row[0]:
        await message.answer("Сначала дождись жеребьёвки.")
        return

    db.execute(
        "UPDATE users SET gift_mode = 1 WHERE id = ?",
        (message.from_user.id,)
    )
    db.commit()

    await message.answer(
        "Отправь следующим сообщением свой подарок.\n"
        "Можно прислать фото, видео, документ или текст.\n\n"
        "Для отмены используй /stopgift."
    )


@dp.message(Command("stopgift"))
async def stop_gift(message: Message):
    db.execute(
        "UPDATE users SET gift_mode = 0 WHERE id = ?",
        (message.from_user.id,)
    )
    db.commit()
    await message.answer("Отправка подарка отменена.")


@dp.message(Command("admin"))
async def admin(message: Message):
    if not is_admin(message):
        await message.answer("Нет доступа.")
        return

    count = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]

    await message.answer(
        f"ПАНЕЛЬ АДМИНИСТРАТОРА\n\n"
        f"Участников: {count}\n\n"
        "/participants — список участников\n"
        "/draw — провести жеребьёвку\n"
        "/reveal — раскрыть Санту"
    )


@dp.message(Command("participants"))
async def participants(message: Message):
    if not is_admin(message):
        return

    users = db.execute(
        "SELECT id, name, username FROM users"
    ).fetchall()

    text = "УЧАСТНИКИ:\n\n"
    for user in users:
        text += f"{user[1]} | @{user[2] or 'нет username'} | {user[0]}\n"

    await message.answer(text[:4000] or "Участников пока нет.")


@dp.message(Command("draw"))
async def draw(message: Message):
    if not is_admin(message):
        return

    users = db.execute("SELECT id FROM users").fetchall()
    ids = [u[0] for u in users]

    if len(ids) < 2:
        await message.answer("Нужно минимум два участника.")
        return

    random.shuffle(ids)

    for i, user_id in enumerate(ids):
        recipient = ids[(i + 1) % len(ids)]
        db.execute(
            "UPDATE users SET recipient = ?, gift_mode = 0 WHERE id = ?",
            (recipient, user_id)
        )

    db.commit()

    for user_id in ids:
        try:
            await bot.send_message(
                user_id,
                "Жеребьёвка завершена!\n"
                "Используй /myrecipient, чтобы узнать своего получателя.\n"
                "Сохраняй тайну!"
            )
        except Exception:
            logging.exception("Не удалось уведомить %s", user_id)

    await message.answer("Жеребьёвка проведена!")


@dp.message(Command("reveal"))
async def reveal(message: Message):
    if not is_admin(message):
        return

    users = db.execute(
        "SELECT id, recipient FROM users WHERE recipient IS NOT NULL"
    ).fetchall()

    for sender, recipient in users:
        try:
            sender_name = db.execute(
                "SELECT name FROM users WHERE id = ?", (sender,)
            ).fetchone()[0]

            await bot.send_message(
                recipient,
                f"Твой Тайный Санта был: {sender_name}!"
            )
        except Exception:
            logging.exception("Ошибка раскрытия")

    await message.answer("Раскрытие завершено!")


@dp.message(F.text | F.photo | F.video | F.document | F.animation)
async def receive_gift(message: Message):
    user_id = message.from_user.id

    row = db.execute(
        "SELECT recipient, gift_mode FROM users WHERE id = ?",
        (user_id,)
    ).fetchone()

    if not row or not row[0] or not row[1]:
        return

    recipient = row[0]

    try:
        await bot.copy_message(
            chat_id=recipient,
            from_chat_id=message.chat.id,
            message_id=message.message_id
        )

        await message.answer(
            "Твой подарок успешно доставлен анонимно!"
        )

        db.execute(
            "UPDATE users SET gift_mode = 0 WHERE id = ?",
            (user_id,)
        )
        db.commit()

    except Exception:
        logging.exception("Ошибка доставки подарка")
        await message.answer(
            "Не удалось доставить подарок. Попробуй ещё раз."
        )


async def main():
    if not TOKEN:
        raise RuntimeError("BOT_TOKEN не задан в переменных окружения")

    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
