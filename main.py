import os
import asyncio
import sqlite3
import random
import re
import unicodedata
import logging
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import Message, ReplyKeyboardMarkup, KeyboardButton, FSInputFile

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
CREATE TABLE IF NOT EXISTS notes (sender INTEGER PRIMARY KEY, note TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS note_delivery (sender INTEGER PRIMARY KEY, delivered INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS blocked_words (word TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS daily_messages (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 sender_id INTEGER NOT NULL,
 recipient_id INTEGER NOT NULL,
 direction TEXT NOT NULL,
 sent_date TEXT NOT NULL,
 message_text TEXT NOT NULL,
 UNIQUE(sender_id, direction, sent_date)
);
CREATE TABLE IF NOT EXISTS fortune_history (
 user_id INTEGER NOT NULL, fortune_index INTEGER NOT NULL,
 used_at TEXT NOT NULL, PRIMARY KEY(user_id, fortune_index)
);
CREATE TABLE IF NOT EXISTS cozy_history (
 user_id INTEGER NOT NULL, task_index INTEGER NOT NULL,
 used_date TEXT NOT NULL, PRIMARY KEY(user_id, task_index)
);
CREATE TABLE IF NOT EXISTS snowballs (
 id INTEGER PRIMARY KEY AUTOINCREMENT, sender_id INTEGER NOT NULL,
 recipient_id INTEGER NOT NULL, sent_date TEXT NOT NULL, message_text TEXT NOT NULL,
 UNIQUE(sender_id, sent_date)
);
CREATE TABLE IF NOT EXISTS compliment_assignments (
 sender_id INTEGER NOT NULL, target_id INTEGER NOT NULL,
 assigned_date TEXT NOT NULL, sent INTEGER DEFAULT 0,
 message_text TEXT, PRIMARY KEY(sender_id, assigned_date)
);
CREATE TABLE IF NOT EXISTS compliment_target_history (
 sender_id INTEGER NOT NULL, target_id INTEGER NOT NULL,
 PRIMARY KEY(sender_id, target_id)
);
CREATE TABLE IF NOT EXISTS elf_history (
 day TEXT PRIMARY KEY, user_id INTEGER NOT NULL, source TEXT NOT NULL DEFAULT 'rotation'
);
CREATE TABLE IF NOT EXISTS elf_rotation (
 user_id INTEGER PRIMARY KEY, selected_at TEXT NOT NULL
);
""")
db.commit()

BACKUP_DIR = Path(db_path).parent / "backups"
BACKUP_DIR.mkdir(parents=True, exist_ok=True)
BACKUP_RETENTION_DAYS = 14


def setting(key):
    row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def set_setting(key, value):
    db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", (key, str(value)))
    db.commit()


def create_database_backup(label="manual"):
    """Create a consistent SQLite snapshot on the persistent Railway volume."""
    db.commit()
    stamp = datetime.now(TZ).strftime("%Y%m%d_%H%M%S")
    safe_label = re.sub(r"[^a-zA-Z0-9_-]", "_", label)[:30]
    final_path = BACKUP_DIR / f"santa_{stamp}_{safe_label}.db"
    temp_path = BACKUP_DIR / (final_path.name + ".tmp")
    try:
        backup_db = sqlite3.connect(str(temp_path), timeout=30)
        try:
            db.backup(backup_db)
            check = backup_db.execute("PRAGMA integrity_check").fetchone()
            if not check or check[0] != "ok":
                raise RuntimeError(f"Backup integrity check failed: {check}")
        finally:
            backup_db.close()
        os.replace(temp_path, final_path)
        # Keep only the newest configured number of backup files.
        backups = sorted(
            BACKUP_DIR.glob("santa_*.db"),
            key=lambda item: item.stat().st_mtime,
            reverse=True,
        )
        for old_backup in backups[BACKUP_RETENTION_DAYS:]:
            try:
                old_backup.unlink()
            except OSError:
                log.exception("Could not remove old backup %s", old_backup)
        set_setting("last_backup", final_path.name)
        set_setting("last_backup_at", datetime.now(TZ).isoformat())
        log.info("Database backup created: %s", final_path)
        return final_path
    finally:
        if temp_path.exists():
            try:
                temp_path.unlink()
            except OSError:
                log.exception("Could not remove temporary backup %s", temp_path)


# On upgrade, keep registration open unless a previous manual setting exists.
for key, value in (("registration_open", "1"), ("draw_done", "0"),
                   ("delivery_done", "0"), ("reveal_done", "0")):
    if setting(key) is None:
        set_setting(key, value)

bot = Bot(token=TOKEN)
dp = Dispatcher()

MAIN_MENU = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="🎄 Мой статус"), KeyboardButton(text="🎁 Мой получатель")],
        [KeyboardButton(text="💌 Мой вишлист"), KeyboardButton(text="📦 Отправить подарок")],
        [KeyboardButton(text="✉️ Тайная записка"), KeyboardButton(text="🗓 Новогодний календарь")],
        [KeyboardButton(text="💬 Написать своему Санте"), KeyboardButton(text="💬 Написать получателю")],
        [KeyboardButton(text="🔮 Предсказание"), KeyboardButton(text="📜 Правила"), KeyboardButton(text="❓ Помощь")],
        [KeyboardButton(text="❄️ Уют дня"), KeyboardButton(text="🧝 Эльф дня")],
    ],
    resize_keyboard=True,
    input_field_placeholder="Выбери действие…",
)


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


def word_tokens(value):
    return re.findall(r"\w+", unicodedata.normalize("NFKC", value).casefold(), flags=re.UNICODE)


def find_blocked_term(text):
    text_tokens = word_tokens(text)
    if not text_tokens:
        return None
    terms = {row[0] for row in db.execute("SELECT word FROM blocked_words").fetchall()}
    # Имена и Telegram-ники участников добавляются в фильтр автоматически.
    for name, username in db.execute("SELECT name, username FROM users").fetchall():
        if name:
            terms.add(name)
            terms.update(token for token in word_tokens(name) if len(token) >= 3)
        if username:
            terms.add(username.lstrip("@"))
    for term in terms:
        tokens = word_tokens(term)
        if not tokens:
            continue
        size = len(tokens)
        for i in range(len(text_tokens) - size + 1):
            if text_tokens[i:i + size] == tokens:
                return term
    return None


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
        await message.answer("Ты уже зарегистрирован в AVA DIGEST SECRET SANTA!\nВыбирай действие в меню ниже.", reply_markup=MAIN_MENU)
        return
    if setting("draw_done") == "1":
        await message.answer("Регистрация завершена: жеребьёвка уже проведена.", reply_markup=MAIN_MENU)
        return
    if setting("registration_open") != "1":
        await message.answer("Регистрация сейчас закрыта.", reply_markup=MAIN_MENU)
        return
    n = count_users()
    if n >= MAX_PARTICIPANTS:
        await message.answer(f"Все {MAX_PARTICIPANTS} мест уже заняты!", reply_markup=MAIN_MENU)
        return
    db.execute("INSERT INTO users (id,name,username) VALUES (?,?,?)",
               (u.id, u.full_name, u.username))
    db.commit()
    await message.answer(
        "Добро пожаловать в AVA DIGEST SECRET SANTA!\n"
        f"Ты зарегистрирован. Участников: {n+1}/{MAX_PARTICIPANTS}.", reply_markup=MAIN_MENU
    )


@dp.message(Command("open"))
async def open_reg(message: Message):
    if not await admin_check(message):
        return
    if setting("draw_done") == "1":
        await message.answer("Жеребьёвка уже проведена. Повторный запуск заблокирован, чтобы сохранить существующие пары.")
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
        await message.answer(f"Регистрация {reg}. Участников: {n}/{MAX_PARTICIPANTS}.", reply_markup=MAIN_MENU)


@dp.message(Command("help"))
async def help_cmd(message: Message):
    s = (
        "AVA DIGEST SECRET SANTA\n\n"
        "УЧАСТНИКАМ:\n"
        "/start — регистрация\n"
        "/myrecipient — узнать своего получателя\n"
        "/wishlist — добавить или посмотреть свой вишлист\n"
        "/recipientwish — посмотреть пожелания получателя\n"
        "/gift — отправить подарок\n"
        "/finishgift — закончить отправку подарка\n"
        "/stopgift — выключить режим отправки подарка\n"
        "/giftstatus — проверить статус подарка\n"
        "/mygifts — статистика отправленных подарков\n"
        "/note текст — отправить тайную записку\n"
        "/tosanta текст — написать своему Тайному Санте (1 раз в сутки)\n"
        "/torecipient текст — написать своему получателю (1 раз в сутки)\n"
        "/snowball @username текст — анонимно отправить снежок участнику (1 раз в сутки)\n"
        "/cozy — получить уютное задание дня\n"
        "/secretcompliment — получить задание написать тайный комплимент\n"
        "/sendcompliment текст — отправить назначенному участнику анонимный комплимент\n"
        "/elf — узнать, кто сегодня Эльф дня\n"
        "/calendar — новогодний обратный отсчёт\n"
        "/fortune — получить новогоднее предсказание\n"
        "/rules — правила Тайного Санты\n"
        "/help — показать список команд\n\n"
    )
    if is_admin(message):
        s += (
            "АДМИНИСТРАТОРУ:\n"
            "/open — открыть регистрацию\n"
            "/close — закрыть регистрацию\n"
            "/status — статус игры\n"
            "/draw — провести настоящую жеребьёвку (не использовать после её проведения)\n"
            "/testdraw /testredraw — тестовые жеребьёвки\n"
            "/pairs — посмотреть все пары\n"
            "/participants — список участников\n"
            "/readiness — готовность к подаркам\n"
            "/remove ID — удалить участника\n"
            "/admin /stats — административная статистика\n"
            "/announce ТЕКСТ — рассылка участникам\n"
            "/backup — создать резервную копию базы\n"
            "/exportdb — отправить резервную копию базы в личный чат\n"
            "/emergency — экстренная проверка состояния\n"
            "/blockword СЛОВО — добавить запрещённое слово\n"
            "/unblockword СЛОВО — убрать запрещённое слово\n"
            "/blockwords — список запрещённых слов\n"
            "/setelf @username или ID — назначить Эльфа дня вручную\n"
            "/elfhistory — история Эльфов дня\n"
            "/reveal — раскрытие Тайных Сант после установленной даты\n"
        )
    await message.answer(s, reply_markup=MAIN_MENU)


@dp.message(Command("rules"))
async def rules(message: Message):
    await message.answer(
        "ПРАВИЛА\n1. Зарегистрируйся через /start.\n"
        "2. Дождись закрытия регистрации и жеребьёвки.\n"
        "3. Узнай получателя через /myrecipient.\n"
        "4. Отправь подарок через /gift и закончи /finishgift.\n"
        "5. Подарки доставляются 1 января 2027 года в 00:00 по Москве.\n"
        "6. Тайные Санты раскрываются 2 января 2027 года в 00:00 по Москве.\n"
        "Не раскрывай получателя заранее!", reply_markup=MAIN_MENU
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
    try:
        backup_file = create_database_backup("before_draw")
    except Exception:
        log.exception("Pre-draw backup failed")
        await message.answer("Не удалось создать резервную копию. Жеребьёвка НЕ проведена. Проверь Railway logs и попробуй снова.")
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
    await message.answer(f"Жеребьёвка завершена. Участников: {len(ids)}.\nРезервная копия: {backup_file.name}")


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
    await message.answer(f"ТВОЙ ПОЛУЧАТЕЛЬ:\n\n{name[0]}\n\nСохраняй тайну!", reply_markup=MAIN_MENU)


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
        "Отдельное поздравление можно добавить через /note текст.\n"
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


# EXTRA PARTICIPANT FEATURES
@dp.message(Command("calendar"))
async def calendar(message: Message):
    now = datetime.now(TZ)
    delivery_delta = DELIVERY_AT - now
    reveal_delta = REVEAL_AT - now
    def remaining(delta):
        if delta.total_seconds() <= 0:
            return "уже наступило"
        days = delta.days
        hours = delta.seconds // 3600
        return f"{days} дн. {hours} ч."
    await message.answer(
        "НОВОГОДНИЙ КАЛЕНДАРЬ\n\n"
        f"До доставки подарков: {remaining(delivery_delta)}\n"
        "1 января 2027, 00:00 по Москве\n\n"
        f"До раскрытия Тайных Сант: {remaining(reveal_delta)}\n"
        "2 января 2027, 00:00 по Москве",
        reply_markup=MAIN_MENU,
    )


@dp.message(Command("note"))
async def secret_note(message: Message):
    uid = message.from_user.id
    row = db.execute("SELECT recipient FROM users WHERE id=?", (uid,)).fetchone()
    if not row or not row[0] or setting("draw_done") != "1":
        await message.answer("Эта функция станет доступна после жеребьёвки.")
        return
    note = arg(message)
    if not note:
        current = db.execute("SELECT note FROM notes WHERE sender=?", (uid,)).fetchone()
        await message.answer(
            ("Твоя тайная записка:\n" + current[0] if current else "Записки пока нет.")
            + "\n\nДобавить или заменить: /note текст поздравления"
        )
        return
    if datetime.now(TZ) >= DELIVERY_AT:
        await message.answer("Приём записок завершён.")
        return
    db.execute("INSERT OR REPLACE INTO notes (sender,note) VALUES (?,?)", (uid, note[:1000]))
    db.commit()
    await message.answer("Тайная записка сохранена. Она будет доставлена анонимно вместе с подарком.", reply_markup=MAIN_MENU)


async def send_anonymous_daily_message(message: Message, direction: str):
    uid = message.from_user.id
    if not registered(uid):
        await message.answer("Сначала зарегистрируйся через /start.")
        return
    if setting("draw_done") != "1":
        await message.answer("Анонимные сообщения станут доступны после настоящей жеребьёвки.")
        return
    if datetime.now(TZ) >= DELIVERY_AT:
        await message.answer("Обмен анонимными сообщениями завершён.")
        return

    if direction == "to_santa":
        target = db.execute("SELECT id FROM users WHERE recipient=?", (uid,)).fetchone()
        direction_label = "своему Тайному Санте"
    else:
        target = db.execute("SELECT recipient FROM users WHERE id=?", (uid,)).fetchone()
        direction_label = "своему получателю"
    if not target or not target[0]:
        await message.answer("Не удалось определить адресата. Напиши организаторам.")
        return

    text = arg(message)
    if not text:
        command = "/tosanta" if direction == "to_santa" else "/torecipient"
        await message.answer(
            f"Напиши сообщение командой:\n{command} текст сообщения\n\n"
            "Одно сообщение в сутки в каждую сторону. Сообщение придёт анонимно."
        )
        return
    if len(text) > 500:
        await message.answer("Сообщение слишком длинное. Максимум — 500 символов.")
        return

    blocked = find_blocked_term(text)
    if blocked:
        await message.answer(
            "Сообщение не отправлено: обнаружено запрещённое имя или ник. "
            "Переформулируй текст — дневной лимит не потрачен."
        )
        return

    today = datetime.now(TZ).date().isoformat()
    try:
        cur = db.execute(
            """INSERT OR IGNORE INTO daily_messages
               (sender_id, recipient_id, direction, sent_date, message_text)
               VALUES (?, ?, ?, ?, ?)""",
            (uid, target[0], direction, today, text),
        )
        if cur.rowcount == 0:
            db.rollback()
            await message.answer(
                f"Сегодня ты уже отправлял сообщение {direction_label}. "
                "Следующее можно отправить после 00:00 по московскому времени."
            )
            return
        # users.recipient maps giver -> receiver. Sender is the receiver's
        # actual Secret Santa exactly when sender's row points to receiver.
        is_actual_santa = db.execute(
            "SELECT 1 FROM users WHERE id=? AND recipient=?",
            (uid, target[0]),
        ).fetchone() is not None
        origin = ("от твоего Тайного Санты" if is_actual_santa
                  else "от одного из участников Тайного Санты")
        await bot.send_message(
            target[0],
            f"💌 ТЕБЕ ПРИШЛО АНОНИМНОЕ СООБЩЕНИЕ {origin.upper()}:\n\n" + text
        )
        db.commit()
    except Exception:
        db.rollback()
        log.exception("Anonymous daily message failed: sender=%s direction=%s", uid, direction)
        await message.answer("Не получилось отправить сообщение. Попробуй ещё раз позже.")
        return

    await message.answer(
        f"Твоё анонимное сообщение отправлено {direction_label}! "
        "Следующее в этом направлении можно будет отправить завтра после 00:00 МСК."
    )


@dp.message(Command("tosanta"))
async def message_to_santa(message: Message):
    await send_anonymous_daily_message(message, "to_santa")


@dp.message(Command("torecipient"))
async def message_to_recipient(message: Message):
    await send_anonymous_daily_message(message, "to_recipient")


@dp.message(Command("blockword"))
async def add_blocked_word(message: Message):
    if not await admin_check(message):
        return
    raw_words = arg(message).strip()
    if not raw_words:
        await message.answer("Использование: /blockword Ник1, Ник2, Имя Фамилия")
        return
    words = [item.strip() for item in re.split(r"[,;]", raw_words) if item.strip()]
    if not words or any(len(word) > 80 for word in words):
        await message.answer("Каждое слово или имя должно быть не длиннее 80 символов.")
        return
    db.executemany("INSERT OR IGNORE INTO blocked_words(word) VALUES (?)", [(word,) for word in words])
    db.commit()
    await message.answer("Добавлено в список запретов:\\n" + "\\n".join(words))


@dp.message(Command("unblockword"))
async def remove_blocked_word(message: Message):
    if not await admin_check(message):
        return
    word = arg(message).strip()
    if not word:
        await message.answer("Использование: /unblockword игровой_ник_или_имя")
        return
    db.execute("DELETE FROM blocked_words WHERE word=?", (word,))
    db.commit()
    await message.answer(f"Удалено из ручного списка запретов: {word}")


@dp.message(Command("blockwords"))
async def list_blocked_words(message: Message):
    if not await admin_check(message):
        return
    words = [r[0] for r in db.execute("SELECT word FROM blocked_words ORDER BY word").fetchall()]
    lines = ["РУЧНЫЕ ЗАПРЕЩЁННЫЕ СЛОВА:", *(words or ["Пока список пуст."]),
             "", "Имена и Telegram-ники зарегистрированных участников проверяются автоматически."]
    await send_long(message.chat.id, "\n".join(lines))


@dp.message(F.text == "🎄 Мой статус")
async def menu_status(message: Message):
    uid = message.from_user.id
    user = db.execute("SELECT gift_mode FROM users WHERE id=?", (uid,)).fetchone()
    if not user:
        await message.answer("Ты ещё не зарегистрирован. Нажми /start.", reply_markup=MAIN_MENU)
        return
    total, delivered = db.execute(
        "SELECT COUNT(*), COALESCE(SUM(delivered),0) FROM gifts WHERE sender=?", (uid,)
    ).fetchone()
    wish = db.execute("SELECT 1 FROM wishlists WHERE user_id=?", (uid,)).fetchone()
    reg = "открыта" if setting("registration_open") == "1" else "закрыта"
    draw = "проведена" if setting("draw_done") == "1" else "ожидается"
    await message.answer(
        f"ТВОЙ СТАТУС\nРегистрация: {reg}\nЖеребьёвка: {draw}\n"
        f"Вишлист: {'заполнен' if wish else 'не заполнен'}\n"
        f"Режим отправки: {'включён' if user[0] else 'выключен'}\n"
        f"Сообщений в подарке: {total}\nДоставлено: {delivered}",
        reply_markup=MAIN_MENU,
    )


@dp.message(F.text == "🎁 Мой получатель")
async def menu_recipient(message: Message):
    await myrecipient(message)


@dp.message(F.text == "💌 Мой вишлист")
async def menu_wishlist(message: Message):
    # A reply-keyboard button is not a /wishlist command.
    # Never pass its label through wishlist(), because arg(message)
    # would interpret "Мой вишлист" as new wishlist text and overwrite it.
    uid = message.from_user.id
    if not registered(uid):
        await message.answer("Сначала зарегистрируйся через /start.", reply_markup=MAIN_MENU)
        return
    row = db.execute("SELECT wish FROM wishlists WHERE user_id=?", (uid,)).fetchone()
    if row and row[0].strip():
        await message.answer(f"Твои пожелания:\n{row[0]}", reply_markup=MAIN_MENU)
    else:
        await message.answer(
            "Пожеланий пока нет. Добавь их командой:\n/wishlist текст твоих пожеланий",
            reply_markup=MAIN_MENU,
        )


@dp.message(F.text == "📦 Отправить подарок")
async def menu_gift(message: Message):
    await gift(message)


@dp.message(F.text == "✉️ Тайная записка")
async def menu_note(message: Message):
    await secret_note(message)


@dp.message(F.text == "🗓 Новогодний календарь")
async def menu_calendar(message: Message):
    await calendar(message)


@dp.message(F.text == "🔮 Предсказание")
async def menu_fortune(message: Message):
    await fortune(message)


@dp.message(F.text == "📜 Правила")
async def menu_rules(message: Message):
    await rules(message)


@dp.message(F.text == "❓ Помощь")
async def menu_help(message: Message):
    await help_cmd(message)


@dp.message(F.text == "💬 Написать своему Санте")
async def menu_message_santa(message: Message):
    await message.answer("Чтобы написать своему Тайному Санте, отправь:\n/tosanta текст сообщения")


@dp.message(F.text == "💬 Написать получателю")
async def menu_message_recipient(message: Message):
    await message.answer("Чтобы написать своему получателю, отправь:\n/torecipient текст сообщения")


@dp.message(F.text == "❄️ Уют дня")
async def menu_cozy(message: Message):
    await cozy(message)

@dp.message(F.text == "🧝 Эльф дня")
async def menu_elf(message: Message):
    day=datetime.now(TZ).date().isoformat()
    row=db.execute("SELECT user_id FROM elf_history WHERE day=?",(day,)).fetchone()
    if not row: await message.answer("Эльф дня ещё не выбран."); return
    person=db.execute("SELECT name,username FROM users WHERE id=?",(row[0],)).fetchone()
    label='@'+person[1] if person and person[1] else (person[0] if person else 'участник')
    await message.answer("Сегодняшний эльф: "+label)

# RESET DRAW — preserve participants, block if gifts exist
@dp.message(Command("redraw", "resetdraw"))
async def redraw(message: Message):
    if not await admin_check(message):
        return
    await message.answer("Сброс жеребьёвки отключён для сохранения уже назначенных пар. Изменения возможны только вручную после отдельного резервного копирования.")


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


@dp.message(Command("readiness"))
async def readiness(message: Message):
    if not await admin_check(message):
        return
    rows = db.execute("""
        SELECT u.id,u.name,u.username,
               CASE WHEN w.user_id IS NULL THEN 0 ELSE 1 END,
               COUNT(g.id), COALESCE(SUM(g.delivered),0)
        FROM users u
        LEFT JOIN wishlists w ON w.user_id=u.id
        LEFT JOIN gifts g ON g.sender=u.id
        GROUP BY u.id ORDER BY u.name
    """).fetchall()
    if not rows:
        await message.answer("Участников пока нет.")
        return
    lines = [f"ГОТОВНОСТЬ УЧАСТНИКОВ ({len(rows)}/{MAX_PARTICIPANTS})", ""]
    for uid,name,username,has_wish,gifts_count,delivered in rows:
        lines.append(
            f"{name} (ID {uid})\n"
            f"Вишлист: {'есть' if has_wish else 'нет'} | Подарок: {'отправлен' if delivered else ('подготовлен' if gifts_count else 'не отправлен')}"
        )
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
    wishes = db.execute("SELECT COUNT(*) FROM wishlists").fetchone()[0]
    ready = db.execute("SELECT COUNT(DISTINCT sender) FROM gifts").fetchone()[0]
    await message.answer(
        f"ADMIN PANEL\nУчастники: {count_users()}/{MAX_PARTICIPANTS}\n"
        f"Регистрация: {'открыта' if setting('registration_open')=='1' else 'закрыта'}\n"
        f"Жеребьёвка: {'проведена' if setting('draw_done')=='1' else 'не проведена'}\n"
        f"Заполнено вишлистов: {wishes}/{count_users()}\n"
        f"Отправителей подарков: {ready}/{count_users()}\nСообщений-подарков: {gifts}\n"
        "Подробно: /readiness"
    )


@dp.message(Command("stats"))
async def stats(message: Message):
    await admin(message)


@dp.message(Command("exportdb"))
async def export_database_command(message: Message):
    """Send the admin a consistent SQLite snapshot without changing draw data."""
    if not await admin_check(message):
        return

    export_path = Path("/tmp") / f"santa_export_{datetime.now(TZ).strftime('%Y%m%d_%H%M%S')}.db"
    export_db = None
    try:
        # Use SQLite's backup API so WAL data is included in a consistent snapshot.
        db.commit()
        export_db = sqlite3.connect(str(export_path), timeout=30)
        db.backup(export_db)
        check = export_db.execute("PRAGMA integrity_check").fetchone()
        export_db.close()
        export_db = None

        if not check or check[0] != "ok":
            raise RuntimeError(f"Export integrity check failed: {check}")

        size_kb = export_path.stat().st_size / 1024
        await message.answer_document(
            FSInputFile(str(export_path), filename="santa_database_backup.db"),
            caption=(
                "Резервная копия базы данных Тайного Санты.\n"
                f"Проверка SQLite: {check[0]}. Размер: {size_kb:.1f} KB.\n"
                "Пары и записи в рабочей базе не изменялись."
            ),
        )
        log.info("Database snapshot exported to admin %s (%s KB)", ADMIN_ID, size_kb)
    except Exception:
        log.exception("Database export failed")
        await message.answer("Не удалось отправить копию базы. Рабочая база не удалялась и жеребьёвка не запускалась.")
    finally:
        if export_db is not None:
            export_db.close()
        try:
            if export_path.exists():
                export_path.unlink()
        except OSError:
            log.exception("Could not remove temporary database export %s", export_path)


@dp.message(Command("backup"))
async def backup_command(message: Message):
    if not await admin_check(message):
        return
    try:
        backup_file = create_database_backup("admin")
        size_kb = backup_file.stat().st_size / 1024
        await message.answer(
            f"Резервная копия создана.\nФайл: {backup_file.name}\nРазмер: {size_kb:.1f} KB"
        )
    except Exception:
        log.exception("Manual backup failed")
        await message.answer("Не удалось создать резервную копию. Проверь Railway logs.")


@dp.message(Command("emergency"))
async def emergency(message: Message):
    if not await admin_check(message):
        return
    users = count_users()
    wishlists = db.execute("SELECT COUNT(*) FROM wishlists").fetchone()[0]
    senders = db.execute("SELECT COUNT(DISTINCT sender) FROM gifts").fetchone()[0]
    gift_messages = db.execute("SELECT COUNT(*) FROM gifts").fetchone()[0]
    pending = db.execute("SELECT COUNT(*) FROM gifts WHERE delivered=0").fetchone()[0]
    notes = db.execute("SELECT COUNT(*) FROM notes").fetchone()[0]
    notes_pending = db.execute("""
        SELECT COUNT(*) FROM notes n
        LEFT JOIN note_delivery d ON d.sender=n.sender
        WHERE COALESCE(d.delivered,0)=0
    """).fetchone()[0]
    db_size = Path(db_path).stat().st_size if Path(db_path).exists() else 0
    last_backup = setting("last_backup_at") or "ещё не создавалась"
    await message.answer(
        "ЭКСТРЕННАЯ ПРОВЕРКА\n\n"
        f"База данных: {'найдена' if Path(db_path).exists() else 'НЕ НАЙДЕНА'} ({db_size / 1024:.1f} KB)\n"
        f"Участники: {users}/{MAX_PARTICIPANTS}\n"
        f"Регистрация: {'открыта' if setting('registration_open') == '1' else 'закрыта'}\n"
        f"Жеребьёвка: {'проведена' if setting('draw_done') == '1' else 'не проведена'}\n"
        f"Вишлисты: {wishlists}/{users}\n"
        f"Отправители подарков: {senders}/{users}\n"
        f"Сообщения-подарки: {gift_messages} (ожидают доставки: {pending})\n"
        f"Записки: {notes} (ожидают доставки: {notes_pending})\n"
        f"Доставка завершена: {setting('delivery_done') == '1'}\n"
        f"Раскрытие завершено: {setting('reveal_done') == '1'}\n"
        f"Последняя резервная копия: {last_backup}"
    )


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


# DAILY COMMUNITY FEATURES. All dates use Europe/Moscow.
COZY_TASKS = [
"Сделай себе любимый горячий напиток и выпей его без спешки.","Включи песню, которая мгновенно поднимает настроение.","Напиши человеку, по которому соскучился.","Устрой себе 15 минут без телефона.","Посмотри на небо и найди в нём что-нибудь красивое.",
"Зажги гирлянду или свечу и побудь в уютной атмосфере.","Приготовь маленький вкусный перекус.","Пересмотри фото, которое вызывает приятные воспоминания.","Сделай небольшую уборку одного уютного уголка.","Надень самую комфортную домашнюю одежду.",
"Поставь любимый зимний трек и потанцуй под него.","Похвали себя за одну вещь, которую сделал сегодня.","Почитай несколько страниц книги или комикса.","Завернись в плед и устрой короткий отдых.","Отправь кому-нибудь доброе сообщение.",
"Попробуй новый вкус чая или какао.","Сделай растяжку в течение пяти минут.","Послушай звуки дождя, снега или спокойную музыку.","Приготовь или закажи блюдо, которое давно хотелось.","Составь короткий список приятных ожиданий.",
"Найди смешной мем и поделись им.","Проветри комнату и поменяй атмосферу вокруг себя.","Нарисуй что-нибудь, даже если это будут каракули.","Сделай комплимент самому себе.","Устрой мини-киновечер с любимым фильмом.",
"Напиши три вещи, за которые благодарен этому дню.","Сделай паузу и подыши спокойно одну минуту.","Выбери фото и поставь его на заставку.","Позаботься о растении или домашнем питомце.","Попробуй лечь спать чуть раньше.",
"Вспомни смешной момент этого года.","Сделай кому-нибудь небольшой сюрприз.","Посмотри короткое видео, которое давно откладывал.","Разбери одну маленькую стопку вещей.","Устрой себе прогулку хотя бы на десять минут.",
"Собери плейлист для хорошего настроения.","Напиши себе доброе пожелание на завтра.","Попробуй новый рецепт или необычное сочетание продуктов.","Сделай несколько фотографий красивых мелочей вокруг.","Проведи вечер с приглушённым светом.",
"Поблагодари человека, который недавно тебе помог.","Выбери одну задачу и спокойно заверши её.","Проведи пять минут в тишине.","Посмотри любимую серию любимого сериала.","Сделай себе маленький подарок без повода.",
"Поменяй порядок мелочей на рабочем столе.","Напиши список мест, куда хочется съездить.","Отправь близкому человеку голосовое с хорошими новостями.","Устрой цифровую паузу на полчаса.","Выбери одну вещь, которая сделает завтрашнее утро приятнее.",
"Вспомни свою маленькую победу и отметь её.","Проведи время за творчеством ради удовольствия.","Послушай целый альбом, не переключая треки.","Сделай доброе дело анонимно.","Позволь себе сегодня ничего не успеть сверх необходимого."
]

@dp.message(Command("cozy"))
async def cozy(message: Message):
    uid = message.from_user.id
    today = datetime.now(TZ).date().isoformat()
    row = db.execute("SELECT task_index FROM cozy_history WHERE user_id=? AND used_date=?", (uid, today)).fetchone()
    if row:
        await message.answer("ТВОЁ УЮТНОЕ ЗАДАНИЕ НА СЕГОДНЯ:\n\n" + COZY_TASKS[row[0]])
        return
    used = {r[0] for r in db.execute("SELECT task_index FROM cozy_history WHERE user_id=?", (uid,)).fetchall()}
    available = [i for i in range(len(COZY_TASKS)) if i not in used]
    if not available:
        db.execute("DELETE FROM cozy_history WHERE user_id=?", (uid,))
        db.commit()
        available = list(range(len(COZY_TASKS)))
    idx = random.choice(available)
    db.execute("INSERT INTO cozy_history(user_id,task_index,used_date) VALUES(?,?,?)", (uid, idx, today)); db.commit()
    await message.answer("ТВОЁ УЮТНОЕ ЗАДАНИЕ НА СЕГОДНЯ:\n\n" + COZY_TASKS[idx])

@dp.message(Command("snowball"))
async def snowball(message: Message):
    uid = message.from_user.id
    if not registered(uid):
        await message.answer("Сначала зарегистрируйся через /start."); return
    parts = (message.text or "").split(maxsplit=2)
    if len(parts) < 3:
        await message.answer("Формат: /snowball @username текст сообщения\nМожно также указать Telegram ID."); return
    target_arg, text = parts[1], parts[2].strip()
    if len(text) > 300:
        await message.answer("Максимум 300 символов."); return
    if target_arg.startswith('@'):
        row = db.execute("SELECT id FROM users WHERE lower(username)=lower(?)", (target_arg[1:],)).fetchone()
    elif target_arg.isdigit():
        row = db.execute("SELECT id FROM users WHERE id=?", (int(target_arg),)).fetchone()
    else:
        row = None
    if not row:
        await message.answer("Не нашёл зарегистрированного участника. Он должен хотя бы один раз запустить бота через /start."); return
    target = row[0]
    if target == uid:
        await message.answer("Нельзя отправить снежок самому себе."); return
    today = datetime.now(TZ).date().isoformat()
    if db.execute("SELECT 1 FROM snowballs WHERE sender_id=? AND sent_date=?", (uid,today)).fetchone():
        await message.answer("Сегодня ты уже отправлял снежок. Следующий будет доступен после 00:00 МСК."); return
    try:
        await bot.send_message(target, "❄️ ТЕБЕ ПРИЛЕТЕЛ АНОНИМНЫЙ СНЕЖОК:\n\n" + text)
        db.execute("INSERT INTO snowballs(sender_id,recipient_id,sent_date,message_text) VALUES(?,?,?,?)", (uid,target,today,text)); db.commit()
    except Exception:
        db.rollback(); await message.answer("Не удалось доставить снежок. Возможно, участник ещё не открыл личный чат с ботом."); return
    await message.answer("Снежок отправлен анонимно!")

@dp.message(Command("secretcompliment"))
async def secret_compliment(message: Message):
    uid = message.from_user.id
    if not registered(uid):
        await message.answer("Сначала зарегистрируйся через /start."); return
    today = datetime.now(TZ).date().isoformat()
    existing = db.execute("SELECT target_id,sent FROM compliment_assignments WHERE sender_id=? AND assigned_date=?", (uid,today)).fetchone()
    if existing:
        target, sent = existing
        if sent:
            await message.answer("Сегодня ты уже отправил тайный комплимент. Новое задание будет завтра.")
        else:
            await message.answer(f"ТВОЁ ТАЙНОЕ ЗАДАНИЕ: напиши комплимент участнику @{(db.execute('SELECT username FROM users WHERE id=?',(target,)).fetchone() or ('участнику',))[0] or 'участнику'}.\nОтправь его командой /sendcompliment текст")
        return
    all_targets = [r[0] for r in db.execute("SELECT id FROM users WHERE id<>?", (uid,)).fetchall()]
    used = {r[0] for r in db.execute("SELECT target_id FROM compliment_target_history WHERE sender_id=?", (uid,)).fetchall()}
    choices = [x for x in all_targets if x not in used]
    if not choices:
        db.execute("DELETE FROM compliment_target_history WHERE sender_id=?", (uid,)); db.commit(); choices = all_targets
    random.shuffle(choices)
    for target in choices:
        try:
            await bot.get_chat(target)
            db.execute("INSERT INTO compliment_assignments(sender_id,target_id,assigned_date,sent) VALUES(?,?,?,0)", (uid,target,today))
            db.execute("INSERT OR IGNORE INTO compliment_target_history(sender_id,target_id) VALUES(?,?)", (uid,target)); db.commit()
            user = db.execute("SELECT username,name FROM users WHERE id=?", (target,)).fetchone()
            label = '@'+user[0] if user and user[0] else (user[1] if user else 'участнику')
            await message.answer(f"ТВОЁ ТАЙНОЕ ЗАДАНИЕ: напиши искренний комплимент участнику {label}.\n\nОтправь его командой:\n/sendcompliment текст")
            return
        except Exception:
            continue
    await message.answer("Не удалось найти участника, которому бот может доставить сообщение. Попробуй завтра.")

@dp.message(Command("sendcompliment"))
async def send_compliment(message: Message):
    uid = message.from_user.id; today = datetime.now(TZ).date().isoformat(); text = arg(message)
    if not text:
        await message.answer("Формат: /sendcompliment твой комплимент"); return
    if len(text) > 500:
        await message.answer("Максимум 500 символов."); return
    assignment = db.execute("SELECT target_id,sent FROM compliment_assignments WHERE sender_id=? AND assigned_date=?", (uid,today)).fetchone()
    if not assignment or assignment[1]:
        await message.answer("У тебя нет активного задания на комплимент. Используй /secretcompliment."); return
    lowered = text.casefold()
    if any(w in lowered for w in ["идиот", "тварь", "урод", "ненавижу", "убью", "шлюха", "сука"]):
        await message.answer("Такой текст не подходит для тайного комплимента. Напиши доброжелательное сообщение."); return
    try:
        await bot.send_message(assignment[0], "💌 ТЕБЕ ПРИШЁЛ АНОНИМНЫЙ КОМПЛИМЕНТ:\n\n" + text)
        db.execute("UPDATE compliment_assignments SET sent=1,message_text=? WHERE sender_id=? AND assigned_date=?", (text,uid,today)); db.commit()
    except Exception:
        await message.answer("Не удалось доставить комплимент. Твоё задание сохранено, попробуй позже."); return
    await message.answer("Твой тайный комплимент доставлен!")

async def run_daily_elf(day):
    if db.execute("SELECT 1 FROM elf_history WHERE day=?", (day,)).fetchone(): return
    ids = [r[0] for r in db.execute("SELECT id FROM users ORDER BY id").fetchall()]
    if not ids: return
    used = {r[0] for r in db.execute("SELECT user_id FROM elf_rotation").fetchall()}
    available = [uid for uid in ids if uid not in used]
    if not available:
        db.execute("DELETE FROM elf_rotation"); db.commit(); available = ids[:]
    chosen = random.choice(available)
    db.execute("INSERT INTO elf_history(day,user_id,source) VALUES(?,?,?)", (day,chosen,'rotation'))
    db.execute("INSERT OR REPLACE INTO elf_rotation(user_id,selected_at) VALUES(?,?)", (chosen,day)); db.commit()
    await announce_elf(day, chosen)

async def announce_elf(day, chosen):
    name = db.execute("SELECT name,username FROM users WHERE id=?", (chosen,)).fetchone()
    display = ('@'+name[1]) if name and name[1] else (name[0] if name else 'участник')
    for (uid,) in db.execute("SELECT id FROM users").fetchall():
        try: await bot.send_message(uid, f"🧝 ЭЛЬФ ДНЯ — {display}!\nСегодня именно он/она отвечает за маленькое новогоднее волшебство.")
        except Exception: log.warning("Elf announcement could not reach %s", uid)
    try: await bot.send_message(chosen, "🧝 Сегодня ты ЭЛЬФ ДНЯ! Придумай маленькое доброе действие для сообщества.")
    except Exception: log.warning("Elf direct notification failed for %s", chosen)

@dp.message(Command("elf"))
async def elf_today(message: Message):
    day = datetime.now(TZ).date().isoformat()
    row = db.execute("SELECT user_id FROM elf_history WHERE day=?", (day,)).fetchone()
    if not row:
        await message.answer("Эльф дня ещё не выбран. Обычно он определяется автоматически в 00:00 по Москве.")
        return
    person = db.execute("SELECT name,username FROM users WHERE id=?", (row[0],)).fetchone()
    label = '@' + person[1] if person and person[1] else (person[0] if person else 'участник')
    await message.answer("Сегодняшний эльф дня: " + label)

@dp.message(Command("setelf"))
async def set_elf(message: Message):
    if not await admin_check(message): return
    target_arg = arg(message).split()[0] if arg(message) else ""
    if target_arg.startswith('@'):
        row = db.execute("SELECT id FROM users WHERE lower(username)=lower(?)", (target_arg[1:],)).fetchone()
    elif target_arg.isdigit(): row = db.execute("SELECT id FROM users WHERE id=?", (int(target_arg),)).fetchone()
    else: row = None
    if not row:
        await message.answer("Формат: /setelf @username или /setelf Telegram_ID (только зарегистрированные участники)."); return
    today = datetime.now(TZ).date().isoformat(); chosen = row[0]
    db.execute("INSERT OR REPLACE INTO elf_history(day,user_id,source) VALUES(?,?,?)", (today,chosen,'admin'))
    db.execute("INSERT OR REPLACE INTO elf_rotation(user_id,selected_at) VALUES(?,?)", (chosen,today)); db.commit()
    await announce_elf(today,chosen)
    await message.answer("Эльф дня назначен, личные уведомления отправлены участникам.")

@dp.message(Command("elfhistory"))
async def elf_history(message: Message):
    rows = db.execute("SELECT day,user_id,source FROM elf_history ORDER BY day DESC LIMIT 30").fetchall()
    if not rows: await message.answer("История эльфов пока пуста."); return
    lines=[]
    for day,uid,source in rows:
        row=db.execute("SELECT name,username FROM users WHERE id=?",(uid,)).fetchone()
        label='@'+row[1] if row and row[1] else (row[0] if row else str(uid))
        lines.append(f"{day}: {label}" + (" (назначен администратором)" if source=='admin' else ''))
    await send_long(message.chat.id,"ИСТОРИЯ ЭЛЬФОВ ДНЯ:\\n"+"\\n".join(lines))

# FUN AND REVEAL
FORTUNES = ['В новом году тебя ждёт приятный сюрприз.', 'Скоро исполнится маленькое желание, которое ты давно откладывал.', 'Тебя ждёт знакомство, которое подарит много поводов улыбаться.', 'В новом году смелая идея приведёт к удачному результату.', 'Самый тёплый момент года может начаться с обычного сообщения.', 'Ты обнаружишь талант, который раньше недооценивал.', 'Одна случайная встреча окажется совсем не случайной.', 'Тебе удастся красиво завершить то, что давно висело незакрытым.', 'Впереди день, который захочется сохранить в памяти.', 'Кто-то заметит усилия, о которых ты никому не рассказывал.', 'Небольшая перемена сделает привычные дни приятнее.', 'Твоя смелость откроет дверь, возле которой ты давно стоишь.', 'В этом году у тебя появится повод собой гордиться.', 'Хорошая новость придёт в самый подходящий момент.', 'Ты найдёшь людей, рядом с которыми можно быть собой.', 'Скоро случайная идея превратится в отличный план.', 'Тебя ждёт разговор, после которого станет легче.', 'Один из твоих планов наконец сдвинется с места.', 'Ты получишь поддержку именно тогда, когда она понадобится.', 'В новом году будет больше поводов говорить себе «я смог». ', 'Твоё терпение принесёт результат.', 'Ты неожиданно окажешься в нужном месте в нужное время.', 'Впереди маленькое приключение с большой историей.', 'Кто-то приготовил для тебя добрые слова.', 'Ты научишься отпускать то, что давно перестало радовать.', 'Новый опыт подарит тебе уверенность.', 'В твоей жизни станет больше уютных вечеров.', 'Тебя ждёт возможность начать с чистого листа.', 'Одна давняя мечта станет гораздо ближе.', 'Ты встретишь человека, который вдохновит тебя.', 'В этом году ты чаще будешь выбирать себя без чувства вины.', 'Скоро появится причина широко улыбнуться.', 'Твоя доброта вернётся к тебе неожиданным способом.', 'Ты найдёшь решение там, где раньше видел тупик.', 'Впереди приятная поездка или новое место.', 'Тебя ждёт день, когда всё сложится удивительно легко.', 'Один комплимент запомнится надолго.', 'Ты сможешь превратить ошибку в полезный опыт.', 'В новом году станет больше ясности и меньше сомнений.', 'Тебе выпадет шанс попробовать то, на что раньше не решался.', 'Кто-то будет рад услышать именно твой голос.', 'Ты создашь что-то, чем захочется поделиться.', 'Впереди неожиданно тёплый жест от другого человека.', 'Твоё чувство юмора спасёт не один непростой день.', 'Ты найдёшь баланс между делами и отдыхом.', 'Одна дверь закроется, чтобы освободить место для лучшей.', 'Ты заметишь, как далеко уже продвинулся.', 'Вас с кем-то объединит общая маленькая радость.', 'Скоро появится повод устроить праздник без повода.', 'Тебя ждёт приятное совпадение.', 'В новом году ты позволишь себе больше спонтанности.', 'Ты услышишь слова, которые давно хотел услышать.', 'Твой следующий шаг окажется правильнее, чем кажется сейчас.', 'Впереди много маленьких побед.', 'Ты найдёшь вдохновение в самом обычном дне.', 'Кто-то оценит твою искренность.', 'В новом году у тебя будет больше историй, которыми хочется делиться.', 'Ты сможешь сказать «нет» лишнему и «да» важному.', 'Один уютный вечер станет началом хорошей традиции.', 'Тебя ждёт возможность удивить самого себя.', 'Всё хорошее, что ты вкладываешь в людей, не пропадает зря.']

@dp.message(Command("fortune"))
async def fortune(message: Message):
    uid = message.from_user.id
    used = {row[0] for row in db.execute("SELECT fortune_index FROM fortune_history WHERE user_id=?", (uid,)).fetchall()}
    available = [i for i in range(len(FORTUNES)) if i not in used]
    if not available:
        db.execute("DELETE FROM fortune_history WHERE user_id=?", (uid,))
        db.commit()
        available = list(range(len(FORTUNES)))
    chosen = random.choice(available)
    db.execute("INSERT INTO fortune_history(user_id,fortune_index,used_at) VALUES(?,?,?)", (uid, chosen, datetime.now(TZ).isoformat()))
    db.commit()
    await message.answer("ТВОЁ НОВОГОДНЕЕ ПРЕДСКАЗАНИЕ:\n\n" + FORTUNES[chosen])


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
    already_saved = db.execute(
        "SELECT 1 FROM gifts WHERE sender=? AND chat_id=? AND message_id=?",
        (message.from_user.id, message.chat.id, message.message_id),
    ).fetchone()
    if already_saved:
        await message.answer("Это сообщение уже сохранено в твоём подарке.")
        return
    db.execute(
        "INSERT INTO gifts (sender,chat_id,message_id,delivered) VALUES (?,?,?,0)",
        (message.from_user.id, message.chat.id, message.message_id)
    )
    db.commit()
    await message.answer("Сохранено! Можешь отправить следующее сообщение или /finishgift.")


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
    # Deliver each anonymous note after the corresponding gift messages.
    note_rows = db.execute("""
        SELECT n.sender,n.note,u.recipient
        FROM notes n JOIN users u ON u.id=n.sender
        LEFT JOIN note_delivery nd ON nd.sender=n.sender
        WHERE COALESCE(nd.delivered,0)=0
    """).fetchall()
    for sender, note, receiver in note_rows:
        try:
            await bot.send_message(receiver, "ТАЙНАЯ ЗАПИСКА ОТ ТВОЕГО САНТЫ:\n\n" + note)
            db.execute("INSERT OR REPLACE INTO note_delivery (sender,delivered) VALUES (?,1)", (sender,))
            db.commit()
        except Exception:
            failed = True
            log.exception("Secret note delivery failed for %s", sender)
    if not failed:
        set_setting("delivery_done", "1")
        log.info("Gift delivery completed")


async def send_gift_reminder(day_key, text):
    if setting("reminder_" + day_key) == "1" or setting("draw_done") != "1":
        return
    senders = {r[0] for r in db.execute("SELECT DISTINCT sender FROM gifts").fetchall()}
    ids = [r[0] for r in db.execute("SELECT id FROM users").fetchall()]
    for uid in ids:
        if uid in senders:
            continue
        try:
            await bot.send_message(uid, text, reply_markup=MAIN_MENU)
        except Exception:
            log.exception("Reminder failed for %s", uid)
    set_setting("reminder_" + day_key, "1")


async def scheduler():
    while True:
        try:
            now = datetime.now(TZ)
            if not db.execute("SELECT 1 FROM elf_history WHERE day=?", (now.date().isoformat(),)).fetchone():
                await run_daily_elf(now.date().isoformat())
            if now.hour >= 3:
                backup_day = now.strftime("%Y%m%d")
                if setting("daily_backup_" + backup_day) != "1":
                    try:
                        create_database_backup("daily")
                        set_setting("daily_backup_" + backup_day, "1")
                    except Exception:
                        log.exception("Daily database backup failed")
            if now >= datetime(2026, 12, 29, 12, 0, tzinfo=TZ):
                await send_gift_reminder("3days", "Напоминание: до отправки подарков осталось 3 дня. Если ещё не подготовил подарок, самое время!")
            if now >= datetime(2026, 12, 31, 12, 0, tzinfo=TZ):
                await send_gift_reminder("1day", "Напоминание: подарки будут доставлены уже завтра, 1 января в 00:00 по Москве. Не забудь отправить свой подарок!")
            if now >= datetime(2026, 12, 31, 20, 0, tzinfo=TZ) and now < DELIVERY_AT:
                await send_gift_reminder("today", "До доставки подарков осталось 4 часа! Проверь, что ты отправил всё необходимое.")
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
