"""
main.py — Telegram-бот для продажи аккаунтов.
Stack: aiogram 2.x, Telethon, sqlite3 (встроенный).
Python 3.10+
"""

import asyncio
import glob
import logging
import os
import re
import sqlite3

from aiogram import Bot, Dispatcher, types
from aiogram.contrib.fsm_storage.memory import MemoryStorage
from aiogram.dispatcher import FSMContext
from aiogram.dispatcher.filters.state import State, StatesGroup
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ParseMode,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    KeyboardButton,
)
from aiogram.utils import executor

from telethon import TelegramClient, events
from telethon.errors import (
    FloodWaitError,
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    SessionPasswordNeededError,
)

# ─── Логирование ──────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("shop_bot")

# ─── Константы ────────────────────────────────────────────────────────────────
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

API_TOKEN            = "9097972958:AAFdLEIiKGOYi9F7Oh7lqj53sYl0ESflquk"
ADMIN_ID             = 5905797853
GIFT_TARGET_USERNAME = "@mnyadoxer"
REVIEWS_USERNAME     = "revmnyadoxer"
DEFAULT_API_ID       = 31966691
DEFAULT_API_HASH     = "723a93dbd68e180319503f40d2ee191b"
CODES_DIR            = os.path.join(BASE_DIR, "codes")
DB_NAME              = os.path.join(BASE_DIR, "shop.db")
GIFT_SESSION_NAME    = os.path.join(BASE_DIR, "userbot")
GIFT_REWARD_STARS    = 100

SEP = "──────────────────────"

# Aiogram
bot     = Bot(token=API_TOKEN, parse_mode=ParseMode.HTML)
storage = MemoryStorage()
dp      = Dispatcher(bot, storage=storage)

# Юзербот
userbot_client = TelegramClient(GIFT_SESSION_NAME, DEFAULT_API_ID, DEFAULT_API_HASH)

# Активные Telethon-клиенты во время логина в FSM (admin_id -> TelegramClient)
login_clients: dict[int, TelegramClient] = {}


# ═══════════════════════════════════════════════════════════════════════════════
# FSM состояния
# ═══════════════════════════════════════════════════════════════════════════════
class DepositStates(StatesGroup):
    waiting_for_amount = State()


class AdminAddExisting(StatesGroup):
    name       = State()
    price      = State()
    folder     = State()
    phone      = State()
    two_fa     = State()


class AdminAddNoSession(StatesGroup):
    name       = State()
    price      = State()
    folder     = State()
    phone      = State()
    code       = State()
    two_fa     = State()


class AdminRename(StatesGroup):
    new_name = State()


# ─── Новые FSM для промокодов ─────────────────────────────────────────────────
class BuyStates(StatesGroup):
    waiting_for_promo = State()


class AdminPromo(StatesGroup):
    code           = State()
    discount_type  = State()
    discount_value = State()
    max_uses       = State()


class AdminPromoDelete(StatesGroup):
    waiting_for_code = State()


# ═══════════════════════════════════════════════════════════════════════════════
# Утилиты: нормализация и поиск сессий
# ═══════════════════════════════════════════════════════════════════════════════
def normalize_phone(phone: str) -> str:
    phone = phone.strip()
    if phone.lower().endswith(".session"):
        phone = phone[: -len(".session")]
    phone = phone.strip()
    if phone and re.fullmatch(r"\d+", phone):
        phone = "+" + phone
    return phone


def sanitize_folder_name(folder: str) -> str:
    folder = folder.strip().replace("\\", "/")
    parts = [p for p in folder.split("/") if p and p != ".."]
    return "/".join(parts)


def guess_country_prefix(phone: str) -> str:
    """Определяет двузначный/однозначный префикс страны по началу номера."""
    digits = phone.lstrip("+")
    for prefix in ("1", "44", "48", "63", "7", "49", "33", "34", "39", "46"):
        if digits.startswith(prefix):
            return "+" + prefix
    return ""


def resolve_existing_session_path(phone: str, country_folder: str) -> str | None:
    """
    Ищет .session файл по нескольким путям:
    1) В указанной country_folder
    2) В папке по угаданному префиксу страны
    3) Напрямую в CODES_DIR
    4) Рекурсивный glob по CODES_DIR
    Возвращает полный путь к .session файлу или None.
    """
    phone_norm  = normalize_phone(phone)
    base_name   = phone_norm + ".session"

    candidates: list[str] = []

    # 1) Указанная папка
    if country_folder:
        candidates.append(os.path.join(CODES_DIR, country_folder, base_name))

    # 2) Угаданный префикс (с + и без)
    prefix = guess_country_prefix(phone_norm)
    if prefix:
        candidates.append(os.path.join(CODES_DIR, prefix, base_name))
        candidates.append(os.path.join(CODES_DIR, prefix.lstrip("+"), base_name))

    # 3) Корень CODES_DIR
    candidates.append(os.path.join(CODES_DIR, base_name))

    for path in candidates:
        if os.path.isfile(path):
            return path

    # 4) Рекурсивный поиск
    pattern = os.path.join(CODES_DIR, "**", base_name)
    found   = glob.glob(pattern, recursive=True)
    if found:
        return found[0]

    return None


def build_new_session_path(phone: str, folder: str) -> str:
    """
    Строит путь к новому .session файлу (без расширения — Telethon добавит сам).
    Если папки нет — создаёт.
    """
    phone_norm = normalize_phone(phone)
    if folder:
        target_dir = os.path.join(CODES_DIR, folder)
    else:
        prefix = guess_country_prefix(phone_norm)
        target_dir = os.path.join(CODES_DIR, prefix) if prefix else CODES_DIR
    os.makedirs(target_dir, exist_ok=True)
    return os.path.join(target_dir, phone_norm)


# ═══════════════════════════════════════════════════════════════════════════════
# База данных
# ═══════════════════════════════════════════════════════════════════════════════
def get_connection() -> sqlite3.Connection:
    return sqlite3.connect(DB_NAME)


def init_db() -> None:
    os.makedirs(CODES_DIR, exist_ok=True)
    for sub in ("+1", "+44", "+48", "+63"):
        os.makedirs(os.path.join(CODES_DIR, sub), exist_ok=True)

    with get_connection() as conn:
        c = conn.cursor()

        c.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                balance INTEGER DEFAULT 0
            )
        """)

        c.execute("""
            CREATE TABLE IF NOT EXISTS products (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                country      TEXT    NOT NULL,
                name         TEXT    NOT NULL,
                price        INTEGER NOT NULL,
                phone        TEXT    NOT NULL,
                session_path TEXT    NOT NULL DEFAULT '',
                two_fa       TEXT    DEFAULT '',
                is_sold      INTEGER DEFAULT 0
            )
        """)

        # Безопасное добавление отсутствующих столбцов
        c.execute("PRAGMA table_info(products)")
        existing_cols = {row[1] for row in c.fetchall()}
        migrations = {
            "session_path": "TEXT NOT NULL DEFAULT ''",
            "two_fa":       "TEXT DEFAULT ''",
            "is_sold":      "INTEGER DEFAULT 0",
            "country":      "TEXT NOT NULL DEFAULT ''",
        }
        for col, definition in migrations.items():
            if col not in existing_cols:
                c.execute(f"ALTER TABLE products ADD COLUMN {col} {definition}")

        # ─── НОВОЕ: таблицы промокодов ────────────────────────────────────────
        c.execute("""
            CREATE TABLE IF NOT EXISTS promocodes (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                code           TEXT    NOT NULL UNIQUE,
                discount_type  TEXT    NOT NULL,
                discount_value INTEGER NOT NULL,
                max_uses       INTEGER NOT NULL DEFAULT 1,
                used_count     INTEGER NOT NULL DEFAULT 0,
                is_active      INTEGER NOT NULL DEFAULT 1
            )
        """)

        c.execute("""
            CREATE TABLE IF NOT EXISTS promo_uses (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                code       TEXT    NOT NULL,
                user_id    INTEGER NOT NULL,
                lot_id     INTEGER NOT NULL,
                amount     INTEGER NOT NULL,
                used_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_promo_uses ON promo_uses(code, user_id)"
        )

        conn.commit()


def get_user(user_id: int) -> dict:
    with get_connection() as conn:
        c = conn.cursor()
        c.execute("SELECT user_id, balance FROM users WHERE user_id = ?", (user_id,))
        row = c.fetchone()
        if row is None:
            c.execute("INSERT INTO users (user_id, balance) VALUES (?, 0)", (user_id,))
            conn.commit()
            return {"user_id": user_id, "balance": 0}
        return {"user_id": row[0], "balance": row[1]}


def update_balance(user_id: int, amount: int) -> int:
    """Прибавляет amount к балансу (может быть отрицательным). Возвращает новый баланс."""
    with get_connection() as conn:
        c = conn.cursor()
        c.execute(
            "UPDATE users SET balance = balance + ? WHERE user_id = ?",
            (amount, user_id),
        )
        conn.commit()
        c.execute("SELECT balance FROM users WHERE user_id = ?", (user_id,))
        row = c.fetchone()
        return row[0] if row else 0


# ═══════════════════════════════════════════════════════════════════════════════
# НОВОЕ: хелперы для промокодов
# ═══════════════════════════════════════════════════════════════════════════════
def get_promo(code: str) -> dict | None:
    code = code.strip().upper()
    with get_connection() as conn:
        c = conn.cursor()
        c.execute(
            "SELECT id, code, discount_type, discount_value, max_uses, used_count, is_active "
            "FROM promocodes WHERE code = ?",
            (code,),
        )
        row = c.fetchone()
        if not row:
            return None
        return {
            "id": row[0],
            "code": row[1],
            "discount_type": row[2],
            "discount_value": row[3],
            "max_uses": row[4],
            "used_count": row[5],
            "is_active": row[6],
        }


def validate_promo(code: str, user_id: int) -> tuple[dict | None, str]:
    """Возвращает (promo, error). Если promo=None — error содержит причину."""
    code = code.strip().upper()
    promo = get_promo(code)
    if not promo:
        return None, "Промокод не найден."
    if not promo["is_active"]:
        return None, "Промокод отключён."
    if promo["used_count"] >= promo["max_uses"]:
        return None, "Лимит использований промокода исчерпан."
    with get_connection() as conn:
        c = conn.cursor()
        c.execute(
            "SELECT 1 FROM promo_uses WHERE code = ? AND user_id = ?",
            (code, user_id),
        )
        if c.fetchone():
            return None, "Вы уже использовали этот промокод."
    return promo, ""


def apply_discount(promo: dict, price: int) -> int:
    if promo["discount_type"] == "percent":
        new_price = price - price * promo["discount_value"] // 100
    else:
        new_price = price - promo["discount_value"]
    return max(0, new_price)


def consume_promo(code: str, user_id: int, lot_id: int, amount: int) -> bool:
    """
    Атомарно увеличивает used_count (только если есть свободные использования)
    и записывает лог использования. Возвращает True при успехе.
    """
    code = code.strip().upper()
    with get_connection() as conn:
        c = conn.cursor()
        c.execute(
            "UPDATE promocodes SET used_count = used_count + 1 "
            "WHERE code = ? AND is_active = 1 AND used_count < max_uses",
            (code,),
        )
        if c.rowcount == 0:
            conn.rollback()
            return False
        c.execute(
            "INSERT INTO promo_uses (code, user_id, lot_id, amount) VALUES (?, ?, ?, ?)",
            (code, user_id, lot_id, amount),
        )
        conn.commit()
    return True


# ═══════════════════════════════════════════════════════════════════════════════
# Вспомогательные функции
# ═══════════════════════════════════════════════════════════════════════════════
def main_menu_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardMarkup(row_width=2)
    kb.add(
        InlineKeyboardButton("🛍 Каталог",         callback_data="catalog"),
        InlineKeyboardButton("👤 Профиль",          callback_data="profile"),
    )
    kb.add(
        InlineKeyboardButton("⭐ Пополнить баланс", callback_data="deposit"),
        InlineKeyboardButton("💬 Отзывы",           url=f"https://t.me/{REVIEWS_USERNAME}"),
    )
    return kb


def back_btn(label: str = "⬅️ Назад", cb: str = "main_menu") -> InlineKeyboardMarkup:
    kb = InlineKeyboardMarkup()
    kb.add(InlineKeyboardButton(label, callback_data=cb))
    return kb


def cancel_kb() -> ReplyKeyboardMarkup:
    kb = ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    kb.add(KeyboardButton("✖ Отмена"))
    return kb


async def cleanup_login_client(admin_id: int) -> None:
    client = login_clients.pop(admin_id, None)
    if client:
        try:
            await client.disconnect()
        except Exception:
            pass


async def safe_disconnect(client: TelegramClient, label: str = "") -> None:
    try:
        await client.disconnect()
    except Exception as exc:
        log.warning(f"safe_disconnect {label}: {exc}")


# ═══════════════════════════════════════════════════════════════════════════════
# Автовыдача кодов от 777000
# ═══════════════════════════════════════════════════════════════════════════════
async def watch_session_for_code(
    session_path_no_ext: str,
    phone: str,
    buyer_id: int,
    timeout: int = 180,
) -> None:
    """
    Запускает временный TelegramClient для отслеживания входящего кода от 777000.
    """
    code_received = asyncio.Event()
    temp_client   = TelegramClient(session_path_no_ext, DEFAULT_API_ID, DEFAULT_API_HASH)

    @temp_client.on(events.NewMessage(incoming=True))
    async def handler(event):
        log.info(f"[CODE_WATCH] sender={event.sender_id} text={event.raw_text!r}")
        if event.sender_id == 777000:
            match = re.search(r"\b(\d{5})\b", event.raw_text or "")
            code  = match.group(1) if match else (event.raw_text or "").strip()
            await bot.send_message(
                buyer_id,
                f"{SEP}\n"
                f"📲 <b>Получен код авторизации</b>\n"
                f"📞 Номер: <code>{phone}</code>\n"
                f"🔑 Код: <b>{code}</b>\n"
                f"💬 Оригинал: <code>{event.raw_text}</code>\n"
                f"{SEP}",
            )
            code_received.set()

    try:
        await temp_client.connect()

        if not await temp_client.is_user_authorized():
            await bot.send_message(
                buyer_id,
                f"⚠️ Сессия для <code>{phone}</code> не авторизована. "
                f"Обратитесь к администратору.",
            )
            return

        await bot.send_message(
            buyer_id,
            f"✅ Сессия подключена. Ожидаю код от Telegram (до {timeout} сек)…",
        )

        try:
            await asyncio.wait_for(code_received.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            await bot.send_message(
                buyer_id,
                f"⏱ Время ожидания кода истекло ({timeout} сек). "
                f"Попросите код у администратора.",
            )
    except Exception as exc:
        log.error(f"watch_session_for_code error: {exc}")
    finally:
        await safe_disconnect(temp_client, label=phone)


# ═══════════════════════════════════════════════════════════════════════════════
# /start
# ═══════════════════════════════════════════════════════════════════════════════
@dp.message_handler(commands=["start"], state="*")
async def cmd_start(message: types.Message, state: FSMContext):
    await cleanup_login_client(message.from_user.id)
    await state.finish()
    get_user(message.from_user.id)
    await message.answer(
        f"👋 Привет, <b>{message.from_user.first_name}</b>!\n\n"
        f"Добро пожаловать в магазин аккаунтов.\n"
        f"Выбери раздел ниже:",
        reply_markup=main_menu_kb(),
    )


# ═══════════════════════════════════════════════════════════════════════════════
# Главное меню (callback)
# ═══════════════════════════════════════════════════════════════════════════════
@dp.callback_query_handler(lambda c: c.data == "main_menu", state="*")
async def cb_main_menu(call: types.CallbackQuery, state: FSMContext):
    await cleanup_login_client(call.from_user.id)
    await state.finish()
    await call.message.edit_text(
        "🏠 <b>Главное меню</b>\n\nВыбери раздел:",
        reply_markup=main_menu_kb(),
    )
    await call.answer()


# ═══════════════════════════════════════════════════════════════════════════════
# Профиль
# ═══════════════════════════════════════════════════════════════════════════════
@dp.callback_query_handler(lambda c: c.data == "profile")
async def cb_profile(call: types.CallbackQuery):
    user = get_user(call.from_user.id)
    kb = InlineKeyboardMarkup(row_width=1)
    kb.add(
        InlineKeyboardButton("⭐ Пополнить баланс", callback_data="deposit"),
        InlineKeyboardButton("⬅️ Назад",             callback_data="main_menu"),
    )
    await call.message.edit_text(
        f"{SEP}\n"
        f"👤 <b>Профиль</b>\n"
        f"{SEP}\n"
        f"🆔 ID: <code>{call.from_user.id}</code>\n"
        f"💰 Баланс: <b>{user['balance']} ⭐</b>\n"
        f"{SEP}",
        reply_markup=kb,
    )
    await call.answer()


# ═══════════════════════════════════════════════════════════════════════════════
# Пополнение баланса
# ═══════════════════════════════════════════════════════════════════════════════
@dp.callback_query_handler(lambda c: c.data == "deposit")
async def cb_deposit(call: types.CallbackQuery, state: FSMContext):
    await DepositStates.waiting_for_amount.set()
    await call.message.edit_text(
        f"{SEP}\n"
        f"⭐ <b>Пополнение баланса</b>\n"
        f"{SEP}\n"
        f"Введи количество звёзд (целое число > 0):",
    )
    await call.message.answer(
        "Введи сумму или нажми Отмена:",
        reply_markup=cancel_kb(),
    )
    await call.answer()


@dp.message_handler(
    lambda m: m.text == "✖ Отмена",
    state=DepositStates.waiting_for_amount,
)
async def deposit_cancel(message: types.Message, state: FSMContext):
    await state.finish()
    await message.answer("Пополнение отменено.", reply_markup=ReplyKeyboardRemove())
    await message.answer("🏠 Главное меню:", reply_markup=main_menu_kb())


@dp.message_handler(state=DepositStates.waiting_for_amount)
async def deposit_amount(message: types.Message, state: FSMContext):
    await message.answer("Принято, формирую реквизиты...", reply_markup=ReplyKeyboardRemove())
    text = message.text.strip()
    if not text.isdigit() or int(text) <= 0:
        await message.answer(
            "⚠️ Введи целое число больше 0.",
            reply_markup=cancel_kb(),
        )
        return

    amount  = int(text)
    user_id = message.from_user.id
    await state.finish()

    kb = InlineKeyboardMarkup(row_width=2)
    kb.add(
        InlineKeyboardButton("👤 Профиль",  callback_data="profile"),
        InlineKeyboardButton("🏠 Меню",     callback_data="main_menu"),
    )
    await message.answer(
        f"{SEP}\n"
        f"⭐ <b>Инструкция по пополнению</b>\n"
        f"{SEP}\n"
        f"1. Перейди в профиль {GIFT_TARGET_USERNAME}\n"
        f"2. Отправь подарок на <b>{amount} звёзд</b>\n"
        f"3. В комментарии к подарку напиши:\n\n"
        f"<code>Привет {GIFT_TARGET_USERNAME} хочу пополнить баланс на {amount} "
        f"звёзд, ID {user_id}</code>\n\n"
        f"После проверки администратор зачислит звёзды вручную.\n"
        f"{SEP}",
        reply_markup=kb,
    )


# ═══════════════════════════════════════════════════════════════════════════════
# Каталог
# ═══════════════════════════════════════════════════════════════════════════════
@dp.callback_query_handler(lambda c: c.data == "catalog")
async def cb_catalog(call: types.CallbackQuery):
    with get_connection() as conn:
        c = conn.cursor()
        c.execute(
            "SELECT id, name, price FROM products WHERE is_sold = 0 ORDER BY id DESC"
        )
        rows = c.fetchall()

    if not rows:
        await call.message.edit_text(
            f"{SEP}\n🛍 <b>Каталог</b>\n{SEP}\n\nКаталог пуст.",
            reply_markup=back_btn(),
        )
        await call.answer()
        return

    kb = InlineKeyboardMarkup(row_width=1)
    for lot_id, name, price in rows:
        kb.add(
            InlineKeyboardButton(
                f"{name} — {price} ⭐",
                callback_data=f"buy_{lot_id}",
            )
        )
    kb.add(InlineKeyboardButton("⬅️ Назад", callback_data="main_menu"))

    await call.message.edit_text(
        f"{SEP}\n🛍 <b>Каталог лотов</b>\n{SEP}\n\nВыбери лот для покупки:",
        reply_markup=kb,
    )
    await call.answer()


# ═══════════════════════════════════════════════════════════════════════════════
# Покупка лота — теперь с шагом ввода промокода
# ═══════════════════════════════════════════════════════════════════════════════
@dp.callback_query_handler(lambda c: c.data.startswith("buy_"), state="*")
async def cb_buy(call: types.CallbackQuery, state: FSMContext):
    lot_id  = int(call.data.split("_", 1)[1])
    user_id = call.from_user.id

    with get_connection() as conn:
        c = conn.cursor()
        c.execute(
            "SELECT id, name, price, is_sold FROM products WHERE id = ?",
            (lot_id,),
        )
        lot = c.fetchone()

    if not lot:
        await call.answer("Лот не найден.", show_alert=True)
        return
    lot_id_, name, price, is_sold = lot
    if is_sold:
        await call.answer("Этот лот уже продан.", show_alert=True)
        return

    await state.update_data(buy_lot_id=lot_id)
    await BuyStates.waiting_for_promo.set()

    kb = InlineKeyboardMarkup(row_width=1)
    kb.add(
        InlineKeyboardButton("✅ Без промокода", callback_data=f"nopromo_{lot_id}"),
        InlineKeyboardButton("⬅️ Отмена",        callback_data="catalog"),
    )
    await call.message.edit_text(
        f"{SEP}\n"
        f"📦 Лот: <b>{name}</b>\n"
        f"💰 Цена: <b>{price} ⭐</b>\n"
        f"{SEP}\n"
        f"Введи промокод сообщением или нажми «Без промокода»:",
        reply_markup=kb,
    )
    await call.answer()


@dp.callback_query_handler(lambda c: c.data.startswith("nopromo_"), state=BuyStates.waiting_for_promo)
async def cb_no_promo(call: types.CallbackQuery, state: FSMContext):
    lot_id = int(call.data.split("_", 1)[1])
    data   = await state.get_data()
    if data.get("buy_lot_id") != lot_id:
        await call.answer("Сессия покупки истекла.", show_alert=True)
        return

    with get_connection() as conn:
        c = conn.cursor()
        c.execute("SELECT price FROM products WHERE id = ?", (lot_id,))
        row = c.fetchone()
    if not row:
        await call.answer("Лот не найден.", show_alert=True)
        await state.finish()
        return

    await state.finish()
    await _finish_purchase(call.from_user.id, lot_id, row[0], None)
    await call.answer()


@dp.message_handler(state=BuyStates.waiting_for_promo)
async def process_promo_code(message: types.Message, state: FSMContext):
    data   = await state.get_data()
    lot_id = data.get("buy_lot_id")
    code   = message.text.strip().upper()

    promo, err = validate_promo(code, message.from_user.id)
    if err:
        await message.answer(
            f"⚠️ {err}\n\nВведи другой промокод или нажми «Без промокода» в сообщении выше:",
            reply_markup=cancel_kb(),
        )
        return

    with get_connection() as conn:
        c = conn.cursor()
        c.execute("SELECT price FROM products WHERE id = ?", (lot_id,))
        row = c.fetchone()
    if not row:
        await state.finish()
        await message.answer("Лот не найден.", reply_markup=ReplyKeyboardRemove())
        return

    base_price  = row[0]
    final_price = apply_discount(promo, base_price)
    await state.finish()

    await message.answer(
        f"🎁 Промокод <b>{code}</b> применён!\n"
        f"Было: {base_price} ⭐ → Стало: <b>{final_price} ⭐</b>",
        reply_markup=ReplyKeyboardRemove(),
    )
    await _finish_purchase(message.from_user.id, lot_id, final_price, promo)


@dp.message_handler(lambda m: m.text == "✖ Отмена", state=BuyStates.waiting_for_promo)
async def buy_promo_cancel(message: types.Message, state: FSMContext):
    await state.finish()
    await message.answer("Покупка отменена.", reply_markup=ReplyKeyboardRemove())
    await message.answer("🏠 Главное меню:", reply_markup=main_menu_kb())


async def _finish_purchase(
    user_id: int,
    lot_id: int,
    final_price: int,
    promo: dict | None,
) -> None:
    """Общая логика завершения покупки: списание, выдача, watch_session."""
    with get_connection() as conn:
        c = conn.cursor()
        c.execute(
            "SELECT id, name, price, phone, session_path, two_fa, is_sold, country "
            "FROM products WHERE id = ?",
            (lot_id,),
        )
        lot = c.fetchone()

    if not lot or lot[6]:
        await bot.send_message(user_id, "⚠️ Лот недоступен.")
        return

    lot_id_, name, base_price, phone, session_path, two_fa, _, country = lot

    user = get_user(user_id)
    if user["balance"] < final_price:
        await bot.send_message(
            user_id,
            f"⚠️ Недостаточно звёзд: нужно {final_price}, у вас {user['balance']}.",
        )
        return

    # Списать баланс и пометить лот проданным
    with get_connection() as conn:
        c = conn.cursor()
        c.execute(
            "UPDATE users SET balance = balance - ? WHERE user_id = ?",
            (final_price, user_id),
        )
        c.execute("UPDATE products SET is_sold = 1 WHERE id = ?", (lot_id,))
        conn.commit()

    # Зафиксировать использование промокода
    if promo:
        ok = consume_promo(promo["code"], user_id, lot_id, final_price)
        if not ok:
            log.warning(
                f"Промокод {promo['code']} не удалось зафиксировать (гонка/лимит)."
            )

    two_fa_display = two_fa if two_fa and two_fa != "-" else "нет"

    promo_line = ""
    if promo:
        disc = (
            f"{promo['discount_value']}%"
            if promo["discount_type"] == "percent"
            else f"{promo['discount_value']} ⭐"
        )
        promo_line = f"🎁 Промокод: <b>{promo['code']}</b> ({disc})\n"

    kb = InlineKeyboardMarkup()
    kb.add(InlineKeyboardButton("🛍 В каталог", callback_data="catalog"))

    await bot.send_message(
        user_id,
        f"{SEP}\n"
        f"✅ <b>Покупка успешна!</b>\n"
        f"{SEP}\n"
        f"📦 Лот: <b>{name}</b>\n"
        f"📞 Номер: <code>{phone}</code>\n"
        f"🔐 Пароль 2FA: <code>{two_fa_display}</code>\n"
        f"{promo_line}"
        f"💰 Списано: <b>{final_price} ⭐</b>\n"
        f"{SEP}",
        reply_markup=kb,
    )

    # Поиск и запуск мониторинга сессии
    actual_session = None
    if session_path and os.path.isfile(session_path):
        actual_session = session_path
    else:
        found = resolve_existing_session_path(phone, country)
        if found:
            actual_session = found

    if actual_session:
        client_path = actual_session
        if client_path.lower().endswith(".session"):
            client_path = client_path[:-8]
        asyncio.create_task(
            watch_session_for_code(client_path, phone, user_id)
        )
    else:
        await bot.send_message(
            user_id,
            "⚠️ Файл сессии не найден на сервере. "
            "Обратитесь к администратору для получения кода вручную.",
        )


# ═══════════════════════════════════════════════════════════════════════════════
# /add_balance — команда для администратора
# ═══════════════════════════════════════════════════════════════════════════════
@dp.message_handler(commands=["add_balance"])
async def cmd_add_balance(message: types.Message):
    if message.from_user.id != ADMIN_ID:
        return

    args = message.text.split()
    if len(args) != 3 or not args[1].lstrip("-").isdigit() or not args[2].lstrip("-").isdigit():
        await message.answer("Использование: /add_balance <user_id> <количество>")
        return

    target_id = int(args[1])
    amount    = int(args[2])

    get_user(target_id)
    new_balance = update_balance(target_id, amount)

    await message.answer(
        f"✅ Баланс пользователя <code>{target_id}</code> изменён на <b>{amount} ⭐</b>.\n"
        f"Новый баланс: <b>{new_balance} ⭐</b>."
    )

    try:
        await bot.send_message(
            target_id,
            f"✨ Ваш баланс пополнен на <b>{amount} ⭐</b>!",
        )
    except Exception:
        pass


# ═══════════════════════════════════════════════════════════════════════════════
# Админ-панель /admin
# ═══════════════════════════════════════════════════════════════════════════════
def admin_menu_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardMarkup(row_width=1)
    kb.add(
        InlineKeyboardButton("➕ Добавить лот (готовая сессия)", callback_data="admin_add_existing"),
        InlineKeyboardButton("➕ Добавить лот (без сессии)",      callback_data="admin_add_no_session"),
        InlineKeyboardButton("✏️ Изменить название",              callback_data="admin_rename_menu"),
        InlineKeyboardButton("📋 Список лотов",                   callback_data="admin_list_lots"),
        InlineKeyboardButton("🗑 Удалить лот",                    callback_data="admin_delete_menu"),
        InlineKeyboardButton("🎁 Промокоды",                      callback_data="admin_promo_menu"),
    )
    return kb


def back_to_admin_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardMarkup()
    kb.add(InlineKeyboardButton("⬅️ Назад в админку", callback_data="admin_back"))
    return kb


@dp.message_handler(commands=["admin"])
async def cmd_admin(message: types.Message):
    if message.from_user.id != ADMIN_ID:
        return
    await message.answer(
        f"{SEP}\n🛠 <b>Панель администратора</b>\n{SEP}",
        reply_markup=admin_menu_kb(),
    )


@dp.callback_query_handler(lambda c: c.data == "admin_back", state="*")
async def cb_admin_back(call: types.CallbackQuery, state: FSMContext):
    if call.from_user.id != ADMIN_ID:
        await call.answer()
        return
    await cleanup_login_client(call.from_user.id)
    await state.finish()
    await call.message.edit_text(
        f"{SEP}\n🛠 <b>Панель администратора</b>\n{SEP}",
        reply_markup=admin_menu_kb(),
    )
    await call.answer()


# ─── Список лотов ─────────────────────────────────────────────────────────────
@dp.callback_query_handler(lambda c: c.data == "admin_list_lots")
async def cb_admin_list_lots(call: types.CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        await call.answer()
        return

    with get_connection() as conn:
        c = conn.cursor()
        c.execute(
            "SELECT id, name, price, phone, is_sold FROM products ORDER BY id DESC LIMIT 20"
        )
        rows = c.fetchall()

    if not rows:
        await call.message.edit_text(
            "Лотов пока нет.",
            reply_markup=back_to_admin_kb(),
        )
        await call.answer()
        return

    lines = [f"{SEP}\n📋 <b>Последние 20 лотов</b>\n{SEP}"]
    for lot_id, name, price, phone, is_sold in rows:
        status = "🔴 продан" if is_sold else "🟢 активен"
        lines.append(f"<b>#{lot_id}</b> {name} | {price} ⭐ | <code>{phone}</code> | {status}")

    await call.message.edit_text(
        "\n".join(lines),
        reply_markup=back_to_admin_kb(),
    )
    await call.answer()


# ─── Удаление лота ────────────────────────────────────────────────────────────
@dp.callback_query_handler(lambda c: c.data == "admin_delete_menu")
async def cb_admin_delete_menu(call: types.CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        await call.answer()
        return

    with get_connection() as conn:
        c = conn.cursor()
        c.execute(
            "SELECT id, name, price FROM products WHERE is_sold = 0 ORDER BY id DESC"
        )
        rows = c.fetchall()

    if not rows:
        await call.message.edit_text(
            "Нет активных лотов для удаления.",
            reply_markup=back_to_admin_kb(),
        )
        await call.answer()
        return

    kb = InlineKeyboardMarkup(row_width=1)
    for lot_id, name, price in rows:
        kb.add(
            InlineKeyboardButton(
                f"🗑 #{lot_id} {name} — {price} ⭐",
                callback_data=f"del_lot_{lot_id}",
            )
        )
    kb.add(InlineKeyboardButton("⬅️ Назад в админку", callback_data="admin_back"))

    await call.message.edit_text(
        f"{SEP}\n🗑 <b>Удаление лотов</b>\n{SEP}\n\nВыбери лот для удаления:",
        reply_markup=kb,
    )
    await call.answer()


@dp.callback_query_handler(lambda c: c.data.startswith("del_lot_"))
async def cb_del_lot(call: types.CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        await call.answer()
        return

    lot_id = int(call.data.split("_", 2)[2])
    with get_connection() as conn:
        c = conn.cursor()
        c.execute("DELETE FROM products WHERE id = ?", (lot_id,))
        conn.commit()

    await call.answer(f"Лот #{lot_id} удалён.", show_alert=True)

    # Обновляем список
    with get_connection() as conn:
        c = conn.cursor()
        c.execute(
            "SELECT id, name, price FROM products WHERE is_sold = 0 ORDER BY id DESC"
        )
        rows = c.fetchall()

    if not rows:
        await call.message.edit_text(
            "Нет активных лотов.",
            reply_markup=back_to_admin_kb(),
        )
        return

    kb = InlineKeyboardMarkup(row_width=1)
    for lid, name, price in rows:
        kb.add(
            InlineKeyboardButton(
                f"🗑 #{lid} {name} — {price} ⭐",
                callback_data=f"del_lot_{lid}",
            )
        )
    kb.add(InlineKeyboardButton("⬅️ Назад в админку", callback_data="admin_back"))
    await call.message.edit_text(
        f"{SEP}\n🗑 <b>Удаление лотов</b>\n{SEP}\n\nВыбери лот:",
        reply_markup=kb,
    )


# ─── Переименование лота ──────────────────────────────────────────────────────
@dp.callback_query_handler(lambda c: c.data == "admin_rename_menu")
async def cb_admin_rename_menu(call: types.CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        await call.answer()
        return

    with get_connection() as conn:
        c = conn.cursor()
        c.execute(
            "SELECT id, name, is_sold FROM products ORDER BY id DESC LIMIT 20"
        )
        rows = c.fetchall()

    if not rows:
        await call.message.edit_text("Лотов нет.", reply_markup=back_to_admin_kb())
        await call.answer()
        return

    kb = InlineKeyboardMarkup(row_width=1)
    for lot_id, name, is_sold in rows:
        label = f"{'[продан] ' if is_sold else ''}#{lot_id} {name}"
        kb.add(InlineKeyboardButton(label, callback_data=f"rename_lot_{lot_id}"))
    kb.add(InlineKeyboardButton("⬅️ Назад в админку", callback_data="admin_back"))

    await call.message.edit_text(
        f"{SEP}\n✏️ <b>Изменить название лота</b>\n{SEP}\n\nВыбери лот:",
        reply_markup=kb,
    )
    await call.answer()


@dp.callback_query_handler(lambda c: c.data.startswith("rename_lot_"))
async def cb_rename_lot_select(call: types.CallbackQuery, state: FSMContext):
    if call.from_user.id != ADMIN_ID:
        await call.answer()
        return

    lot_id = int(call.data.split("_", 2)[2])
    await state.update_data(rename_lot_id=lot_id)
    await AdminRename.new_name.set()
    await call.message.edit_text(f"Введи новое название для лота <b>#{lot_id}</b>:")
    await call.message.answer("Новое название или Отмена:", reply_markup=cancel_kb())
    await call.answer()


@dp.message_handler(lambda m: m.text == "✖ Отмена", state=AdminRename.new_name)
async def rename_cancel(message: types.Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    await state.finish()
    await message.answer("Отменено.", reply_markup=ReplyKeyboardRemove())
    await message.answer(
        f"{SEP}\n🛠 <b>Панель администратора</b>\n{SEP}",
        reply_markup=admin_menu_kb(),
    )


@dp.message_handler(state=AdminRename.new_name)
async def rename_lot_save(message: types.Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return

    await message.answer("Ок.", reply_markup=ReplyKeyboardRemove())
    data   = await state.get_data()
    lot_id = data.get("rename_lot_id")
    new_name = message.text.strip()

    if not new_name:
        await message.answer("Название не может быть пустым.", reply_markup=cancel_kb())
        return

    with get_connection() as conn:
        c = conn.cursor()
        c.execute("UPDATE products SET name = ? WHERE id = ?", (new_name, lot_id))
        conn.commit()

    await state.finish()
    await message.answer(
        f"✅ Название лота <b>#{lot_id}</b> изменено на: <b>{new_name}</b>",
        reply_markup=admin_menu_kb(),
    )


# ═══════════════════════════════════════════════════════════════════════════════
# НОВОЕ: Промокоды — админ-меню
# ═══════════════════════════════════════════════════════════════════════════════
def promo_menu_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardMarkup(row_width=1)
    kb.add(
        InlineKeyboardButton("➕ Создать промокод",   callback_data="admin_promo_add"),
        InlineKeyboardButton("📋 Список промокодов",  callback_data="admin_promo_list"),
        InlineKeyboardButton("🗑 Удалить промокод",   callback_data="admin_promo_delete"),
        InlineKeyboardButton("⬅️ Назад в админку",    callback_data="admin_back"),
    )
    return kb


@dp.callback_query_handler(lambda c: c.data == "admin_promo_menu", state="*")
async def cb_admin_promo_menu(call: types.CallbackQuery, state: FSMContext):
    if call.from_user.id != ADMIN_ID:
        await call.answer()
        return
    await state.finish()
    await call.message.edit_text(
        f"{SEP}\n🎁 <b>Промокоды</b>\n{SEP}",
        reply_markup=promo_menu_kb(),
    )
    await call.answer()


@dp.callback_query_handler(lambda c: c.data == "admin_promo_list")
async def cb_admin_promo_list(call: types.CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        await call.answer()
        return

    with get_connection() as conn:
        c = conn.cursor()
        c.execute(
            "SELECT code, discount_type, discount_value, max_uses, used_count, is_active "
            "FROM promocodes ORDER BY id DESC"
        )
        rows = c.fetchall()

    if not rows:
        await call.message.edit_text(
            "Промокодов пока нет.",
            reply_markup=promo_menu_kb(),
        )
        await call.answer()
        return

    lines = [f"{SEP}\n📋 <b>Промокоды</b>\n{SEP}"]
    for code, dt, dv, mu, uc, act in rows:
        disc = f"{dv}%" if dt == "percent" else f"{dv} ⭐"
        status = "🟢" if act else "🔴"
        lines.append(
            f"{status} <b>{code}</b> — {disc} | использований: {uc}/{mu}"
        )
    await call.message.edit_text("\n".join(lines), reply_markup=promo_menu_kb())
    await call.answer()


# ─── Создание промокода ───────────────────────────────────────────────────────
@dp.callback_query_handler(lambda c: c.data == "admin_promo_add", state="*")
async def cb_admin_promo_add(call: types.CallbackQuery, state: FSMContext):
    if call.from_user.id != ADMIN_ID:
        await call.answer()
        return
    await state.finish()
    await AdminPromo.code.set()
    await call.message.edit_text(
        f"{SEP}\n➕ <b>Создать промокод</b>\n{SEP}\n\n"
        f"Шаг 1/4: Введи название/код промокода (например, SALE10):"
    )
    await call.message.answer("Код или Отмена:", reply_markup=cancel_kb())
    await call.answer()


@dp.message_handler(lambda m: m.text == "✖ Отмена", state=AdminPromo)
async def promo_cancel(message: types.Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    await state.finish()
    await message.answer("Отменено.", reply_markup=ReplyKeyboardRemove())
    await message.answer(
        f"{SEP}\n🎁 <b>Промокоды</b>\n{SEP}",
        reply_markup=promo_menu_kb(),
    )


@dp.message_handler(state=AdminPromo.code)
async def promo_code_input(message: types.Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    code = message.text.strip().upper()
    if not re.fullmatch(r"[A-Z0-9_\-]{2,32}", code):
        await message.answer(
            "⚠️ Код: 2–32 символа, только буквы/цифры/_/-.",
            reply_markup=cancel_kb(),
        )
        return
    if get_promo(code):
        await message.answer("⚠️ Такой код уже существует.", reply_markup=cancel_kb())
        return

    await state.update_data(promo_code=code)
    await AdminPromo.discount_type.set()

    kb = InlineKeyboardMarkup(row_width=2)
    kb.add(
        InlineKeyboardButton("Процент %",     callback_data="ptype_percent"),
        InlineKeyboardButton("Фикс. сумма ⭐", callback_data="ptype_fixed"),
    )
    await message.answer(
        "Шаг 2/4: Выбери тип скидки:",
        reply_markup=kb,
    )


@dp.callback_query_handler(lambda c: c.data.startswith("ptype_"), state=AdminPromo.discount_type)
async def promo_type(call: types.CallbackQuery, state: FSMContext):
    if call.from_user.id != ADMIN_ID:
        await call.answer()
        return
    dtype = "percent" if call.data == "ptype_percent" else "fixed"
    await state.update_data(promo_type=dtype)
    await AdminPromo.discount_value.set()
    label = "процент (1–100)" if dtype == "percent" else "сумму в звёздах"
    await call.message.edit_text(
        f"Шаг 3/4: Введи {label}:"
    )
    await call.message.answer("Значение или Отмена:", reply_markup=cancel_kb())
    await call.answer()


@dp.message_handler(state=AdminPromo.discount_value)
async def promo_value(message: types.Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    text = message.text.strip()
    if not text.isdigit():
        await message.answer("Введи целое число.", reply_markup=cancel_kb())
        return
    val  = int(text)
    data = await state.get_data()
    if data["promo_type"] == "percent" and not (1 <= val <= 100):
        await message.answer("Процент должен быть 1–100.", reply_markup=cancel_kb())
        return
    if data["promo_type"] == "fixed" and val <= 0:
        await message.answer("Сумма должна быть > 0.", reply_markup=cancel_kb())
        return

    await state.update_data(promo_value=val)
    await AdminPromo.max_uses.set()
    await message.answer(
        "Шаг 4/4: Сколько раз можно использовать? (целое ≥ 1):",
        reply_markup=cancel_kb(),
    )


@dp.message_handler(state=AdminPromo.max_uses)
async def promo_max_uses(message: types.Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    text = message.text.strip()
    if not text.isdigit() or int(text) < 1:
        await message.answer("Введи целое ≥ 1.", reply_markup=cancel_kb())
        return
    max_uses = int(text)
    data     = await state.get_data()

    with get_connection() as conn:
        c = conn.cursor()
        c.execute(
            "INSERT INTO promocodes (code, discount_type, discount_value, max_uses) "
            "VALUES (?, ?, ?, ?)",
            (data["promo_code"], data["promo_type"], data["promo_value"], max_uses),
        )
        conn.commit()

    disc = (
        f"{data['promo_value']}%"
        if data["promo_type"] == "percent"
        else f"{data['promo_value']} ⭐"
    )
    await state.finish()
    await message.answer(
        f"{SEP}\n✅ <b>Промокод создан!</b>\n{SEP}\n"
        f"🎁 Код: <b>{data['promo_code']}</b>\n"
        f"💸 Скидка: <b>{disc}</b>\n"
        f"🔢 Использований: <b>{max_uses}</b>\n"
        f"{SEP}",
        reply_markup=promo_menu_kb(),
    )


# ─── Удаление промокода ───────────────────────────────────────────────────────
@dp.callback_query_handler(lambda c: c.data == "admin_promo_delete", state="*")
async def cb_admin_promo_delete(call: types.CallbackQuery, state: FSMContext):
    if call.from_user.id != ADMIN_ID:
        await call.answer()
        return

    with get_connection() as conn:
        c = conn.cursor()
        c.execute("SELECT code FROM promocodes ORDER BY id DESC")
        rows = c.fetchall()

    if not rows:
        await call.message.edit_text(
            "Промокодов нет.",
            reply_markup=promo_menu_kb(),
        )
        await call.answer()
        return

    kb = InlineKeyboardMarkup(row_width=1)
    for (code,) in rows:
        kb.add(
            InlineKeyboardButton(
                f"🗑 {code}",
                callback_data=f"delpromo_{code}",
            )
        )
    kb.add(InlineKeyboardButton("⬅️ Назад", callback_data="admin_promo_menu"))

    await call.message.edit_text(
        f"{SEP}\n🗑 <b>Удаление промокодов</b>\n{SEP}\n\nВыбери промокод:",
        reply_markup=kb,
    )
    await call.answer()


@dp.callback_query_handler(lambda c: c.data.startswith("delpromo_"))
async def cb_delpromo(call: types.CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        await call.answer()
        return

    code = call.data.split("_", 1)[1]
    with get_connection() as conn:
        c = conn.cursor()
        c.execute("DELETE FROM promocodes WHERE code = ?", (code,))
        conn.commit()

    await call.answer(f"Промокод {code} удалён.", show_alert=True)

    # Обновляем список
    with get_connection() as conn:
        c = conn.cursor()
        c.execute("SELECT code FROM promocodes ORDER BY id DESC")
        rows = c.fetchall()

    if not rows:
        await call.message.edit_text(
            "Промокодов нет.",
            reply_markup=promo_menu_kb(),
        )
        return

    kb = InlineKeyboardMarkup(row_width=1)
    for (code_,) in rows:
        kb.add(
            InlineKeyboardButton(
                f"🗑 {code_}",
                callback_data=f"delpromo_{code_}",
            )
        )
    kb.add(InlineKeyboardButton("⬅️ Назад", callback_data="admin_promo_menu"))
    await call.message.edit_text(
        f"{SEP}\n🗑 <b>Удаление промокодов</b>\n{SEP}\n\nВыбери промокод:",
        reply_markup=kb,
    )


# ═══════════════════════════════════════════════════════════════════════════════
# Добавить лот (готовая сессия) — FSM
# ═══════════════════════════════════════════════════════════════════════════════
@dp.callback_query_handler(lambda c: c.data == "admin_add_existing")
async def cb_admin_add_existing(call: types.CallbackQuery, state: FSMContext):
    if call.from_user.id != ADMIN_ID:
        await call.answer()
        return
    await AdminAddExisting.name.set()
    await call.message.edit_text(
        f"{SEP}\n➕ <b>Добавить лот (готовая сессия)</b>\n{SEP}\n\n"
        f"Шаг 1/5: Введи название лота:"
    )
    await call.message.answer("Название или Отмена:", reply_markup=cancel_kb())
    await call.answer()


async def _existing_cancel(message: types.Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    await state.finish()
    await message.answer("Отменено.", reply_markup=ReplyKeyboardRemove())
    await message.answer(
        f"{SEP}\n🛠 <b>Панель администратора</b>\n{SEP}",
        reply_markup=admin_menu_kb(),
    )


@dp.message_handler(lambda m: m.text == "✖ Отмена", state=AdminAddExisting)
async def existing_cancel_any(message: types.Message, state: FSMContext):
    await _existing_cancel(message, state)


@dp.message_handler(state=AdminAddExisting.name)
async def existing_name(message: types.Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    await message.answer("Ок.", reply_markup=ReplyKeyboardRemove())
    name = message.text.strip()
    if not name:
        await message.answer("Имя не может быть пустым.", reply_markup=cancel_kb())
        return
    await state.update_data(lot_name=name)
    await AdminAddExisting.price.set()
    await message.answer(
        "Шаг 2/5: Введи цену в звёздах (целое число ≥ 0):",
        reply_markup=cancel_kb(),
    )


@dp.message_handler(state=AdminAddExisting.price)
async def existing_price(message: types.Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    text = message.text.strip()
    if not text.isdigit():
        await message.answer("Введи целое число ≥ 0.", reply_markup=cancel_kb())
        return
    await state.update_data(lot_price=int(text))
    await AdminAddExisting.folder.set()
    await message.answer(
        "Шаг 3/5: Введи папку в codes/ (например +46, +48, +1, +44, +63).\n"
        "Если папки нет — создам автоматически.",
        reply_markup=cancel_kb(),
    )


@dp.message_handler(state=AdminAddExisting.folder)
async def existing_folder(message: types.Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    folder = sanitize_folder_name(message.text)
    if folder:
        os.makedirs(os.path.join(CODES_DIR, folder), exist_ok=True)
    await state.update_data(lot_folder=folder)
    await AdminAddExisting.phone.set()
    await message.answer(
        "Шаг 4/5: Введи номер телефона (например +46701234567):",
        reply_markup=cancel_kb(),
    )


@dp.message_handler(state=AdminAddExisting.phone)
async def existing_phone(message: types.Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    phone  = normalize_phone(message.text)
    data   = await state.get_data()
    folder = data.get("lot_folder", "")
    found  = resolve_existing_session_path(phone, folder)

    if not found:
        await message.answer(
            f"⚠️ Файл сессии для <code>{phone}</code> не найден в папке <code>{folder or 'codes/'}</code>.\n"
            f"Проверь номер или создай сессию через create_session.py.\n\n"
            f"Введи другой номер или нажми Отмена:",
            reply_markup=cancel_kb(),
        )
        return

    await state.update_data(lot_phone=phone, session_path=found)
    await AdminAddExisting.two_fa.set()
    await message.answer(
        f"✅ Сессия найдена: <code>{found}</code>\n\n"
        f"Шаг 5/5: Введи пароль 2FA (или <code>-</code> если нет):",
        reply_markup=cancel_kb(),
    )


@dp.message_handler(state=AdminAddExisting.two_fa)
async def existing_two_fa(message: types.Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    await message.answer("Ок.", reply_markup=ReplyKeyboardRemove())
    two_fa = message.text.strip()
    data   = await state.get_data()

    country = data.get("lot_folder", "")
    with get_connection() as conn:
        c = conn.cursor()
        c.execute(
            "INSERT INTO products (country, name, price, phone, session_path, two_fa) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                country,
                data["lot_name"],
                data["lot_price"],
                data["lot_phone"],
                data["session_path"],
                two_fa,
            ),
        )
        lot_id = c.lastrowid
        conn.commit()

    await state.finish()
    await message.answer(
        f"{SEP}\n✅ <b>Лот добавлен!</b>\n{SEP}\n"
        f"🆔 ID лота: <b>#{lot_id}</b>\n"
        f"📦 Название: <b>{data['lot_name']}</b>\n"
        f"💰 Цена: <b>{data['lot_price']} ⭐</b>\n"
        f"📞 Номер: <code>{data['lot_phone']}</code>\n"
        f"💾 Сессия: <code>{data['session_path']}</code>\n"
        f"{SEP}",
        reply_markup=admin_menu_kb(),
    )


# ═══════════════════════════════════════════════════════════════════════════════
# Добавить лот (без сессии — логин через Telethon в FSM) ───────────────────────
# ═══════════════════════════════════════════════════════════════════════════════
@dp.callback_query_handler(lambda c: c.data == "admin_add_no_session")
async def cb_admin_add_no_session(call: types.CallbackQuery, state: FSMContext):
    if call.from_user.id != ADMIN_ID:
        await call.answer()
        return
    await AdminAddNoSession.name.set()
    await call.message.edit_text(
        f"{SEP}\n➕ <b>Добавить лот (без сессии)</b>\n{SEP}\n\n"
        f"Шаг 1/6: Введи название лота:"
    )
    await call.message.answer("Название или Отмена:", reply_markup=cancel_kb())
    await call.answer()


async def _no_session_cancel(message: types.Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    await cleanup_login_client(message.from_user.id)
    await state.finish()
    await message.answer("Отменено.", reply_markup=ReplyKeyboardRemove())
    await message.answer(
        f"{SEP}\n🛠 <b>Панель администратора</b>\n{SEP}",
        reply_markup=admin_menu_kb(),
    )


@dp.message_handler(lambda m: m.text == "✖ Отмена", state=AdminAddNoSession)
async def no_session_cancel_any(message: types.Message, state: FSMContext):
    await _no_session_cancel(message, state)


@dp.message_handler(state=AdminAddNoSession.name)
async def no_session_name(message: types.Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    await message.answer("Ок.", reply_markup=ReplyKeyboardRemove())
    name = message.text.strip()
    if not name:
        await message.answer("Имя не может быть пустым.", reply_markup=cancel_kb())
        return
    await state.update_data(lot_name=name)
    await AdminAddNoSession.price.set()
    await message.answer(
        "Шаг 2/6: Введи цену в звёздах (целое число ≥ 0):",
        reply_markup=cancel_kb(),
    )


@dp.message_handler(state=AdminAddNoSession.price)
async def no_session_price(message: types.Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    text = message.text.strip()
    if not text.isdigit():
        await message.answer("Введи целое число ≥ 0.", reply_markup=cancel_kb())
        return
    await state.update_data(lot_price=int(text))
    await AdminAddNoSession.folder.set()
    await message.answer(
        "Шаг 3/6: Введи папку в codes/ (например +46, +48, +1, +44, +63):",
        reply_markup=cancel_kb(),
    )


@dp.message_handler(state=AdminAddNoSession.folder)
async def no_session_folder(message: types.Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    folder = sanitize_folder_name(message.text)
    await state.update_data(lot_folder=folder)
    await AdminAddNoSession.phone.set()
    await message.answer(
        "Шаг 4/6: Введи номер телефона (например +46701234567).\n"
        "Отправлю код авторизации в Telegram:",
        reply_markup=cancel_kb(),
    )


@dp.message_handler(state=AdminAddNoSession.phone)
async def no_session_phone(message: types.Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    await message.answer("Ок.", reply_markup=ReplyKeyboardRemove())
    phone      = normalize_phone(message.text)
    data       = await state.get_data()
    folder     = data.get("lot_folder", "")
    admin_id   = message.from_user.id

    session_base = build_new_session_path(phone, folder)
    client       = TelegramClient(session_base, DEFAULT_API_ID, DEFAULT_API_HASH)
    login_clients[admin_id] = client

    try:
        await client.connect()
        sent = await client.send_code_request(phone)
        code_type = type(sent.type).__name__

        await state.update_data(
            lot_phone=phone,
            session_base=session_base,
            phone_code_hash=sent.phone_code_hash,
        )
        await AdminAddNoSession.code.set()
        await message.answer(
            f"✅ Код отправлен на <code>{phone}</code>.\n"
            f"Тип доставки: <b>{code_type}</b>\n\n"
            f"Шаг 5/6: Введи код из Telegram:",
            reply_markup=cancel_kb(),
        )
    except FloodWaitError as e:
        await cleanup_login_client(admin_id)
        await message.answer(
            f"⚠️ FloodWait: подожди {e.seconds} секунд и попробуй снова.",
            reply_markup=cancel_kb(),
        )
    except Exception as e:
        await cleanup_login_client(admin_id)
        await message.answer(
            f"❌ Ошибка: {e}\n\nВведи другой номер или нажми Отмена:",
            reply_markup=cancel_kb(),
        )


@dp.message_handler(state=AdminAddNoSession.code)
async def no_session_code(message: types.Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return

    admin_id = message.from_user.id
    raw_code = re.sub(r"\D", "", message.text)
    data     = await state.get_data()
    phone    = data["lot_phone"]
    pch      = data["phone_code_hash"]
    client   = login_clients.get(admin_id)

    if not client:
        await message.answer("Сессия логина потеряна. Начни заново.", reply_markup=admin_menu_kb())
        await state.finish()
        return

    try:
        await client.sign_in(phone=phone, code=raw_code, phone_code_hash=pch)

        if await client.is_user_authorized():
            await safe_disconnect(client, label=phone)
            login_clients.pop(admin_id, None)
            await AdminAddNoSession.two_fa.set()
            await message.answer(
                "✅ Авторизация успешна!\n\n"
                "Шаг 6/6: Введи пароль 2FA (или <code>-</code> если нет):",
                reply_markup=cancel_kb(),
            )
        else:
            await AdminAddNoSession.two_fa.set()
            await message.answer(
                "⚠️ Код принят. Возможно, нужен пароль 2FA.\n"
                "Шаг 6/6: Введи пароль 2FA (или <code>-</code>):",
                reply_markup=cancel_kb(),
            )
    except SessionPasswordNeededError:
        await AdminAddNoSession.two_fa.set()
        await message.answer(
            "🔐 Аккаунт защищён двухфакторной аутентификацией.\n"
            "Шаг 6/6: Введи облачный пароль:",
            reply_markup=cancel_kb(),
        )
    except PhoneCodeInvalidError:
        await message.answer(
            "❌ Неверный код. Попробуй ещё раз:",
            reply_markup=cancel_kb(),
        )
    except PhoneCodeExpiredError:
        await cleanup_login_client(admin_id)
        await AdminAddNoSession.phone.set()
        await message.answer(
            "⏱ Код истёк. Введи номер ещё раз для повторной отправки:",
            reply_markup=cancel_kb(),
        )
    except Exception as e:
        await cleanup_login_client(admin_id)
        await state.finish()
        await message.answer(
            f"❌ Ошибка входа: {e}",
            reply_markup=admin_menu_kb(),
        )


@dp.message_handler(state=AdminAddNoSession.two_fa)
async def no_session_two_fa(message: types.Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return

    admin_id = message.from_user.id
    two_fa   = message.text.strip()
    data     = await state.get_data()
    client   = login_clients.get(admin_id)

    # Если пароль задан — выполняем sign_in с паролем
    if two_fa and two_fa != "-" and client:
        try:
            await client.sign_in(password=two_fa)
            authorized = await client.is_user_authorized()
            if not authorized:
                await message.answer(
                    "❌ Не удалось авторизоваться с паролем 2FA. Попробуй ещё:",
                    reply_markup=cancel_kb(),
                )
                return
        except Exception as e:
            await cleanup_login_client(admin_id)
            await state.finish()
            await message.answer(
                f"❌ Ошибка 2FA: {e}",
                reply_markup=admin_menu_kb(),
            )
            return
        finally:
            await cleanup_login_client(admin_id)
    else:
        await cleanup_login_client(admin_id)

    await message.answer("Ок.", reply_markup=ReplyKeyboardRemove())

    session_base = data.get("session_base", "")
    session_path = session_base + ".session"
    country      = data.get("lot_folder", "")

    with get_connection() as conn:
        c = conn.cursor()
        c.execute(
            "INSERT INTO products (country, name, price, phone, session_path, two_fa) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                country,
                data["lot_name"],
                data["lot_price"],
                data["lot_phone"],
                session_path,
                two_fa,
            ),
        )
        lot_id = c.lastrowid
        conn.commit()

    file_ok = os.path.isfile(session_path)
    await state.finish()
    await message.answer(
        f"{SEP}\n✅ <b>Лот добавлен!</b>\n{SEP}\n"
        f"🆔 ID лота: <b>#{lot_id}</b>\n"
        f"📦 Название: <b>{data['lot_name']}</b>\n"
        f"💰 Цена: <b>{data['lot_price']} ⭐</b>\n"
        f"📞 Номер: <code>{data['lot_phone']}</code>\n"
        f"💾 Сессия: <code>{session_path}</code>\n"
        f"📁 Файл существует: {'✅ да' if file_ok else '❌ нет'}\n"
        f"{SEP}",
        reply_markup=admin_menu_kb(),
    )


# ═══════════════════════════════════════════════════════════════════════════════
# Юзербот: мониторинг входящих подарков (только логирование)
# ═══════════════════════════════════════════════════════════════════════════════
@userbot_client.on(events.NewMessage(incoming=True))
async def on_incoming_gift(event):
    try:
        sender = await event.get_sender()
        sender_id = getattr(sender, "id", None)
        action    = type(event.action).__name__ if hasattr(event, "action") else "None"
        media     = type(event.media).__name__  if event.media else "None"
        text      = event.raw_text or ""
        log.info(
            f"[GIFT_CHECK] sender={sender_id} action={action} media={media} text={text!r}"
        )
    except Exception as exc:
        log.warning(f"[GIFT_CHECK] Ошибка обработки события: {exc}")


# ═══════════════════════════════════════════════════════════════════════════════
# Запуск
# ═══════════════════════════════════════════════════════════════════════════════
async def main():
    init_db()
    log.info("БД инициализирована.")

    tasks: list = [dp.start_polling()]

    gift_session_file = f"{GIFT_SESSION_NAME}.session"
    if os.path.isfile(gift_session_file):
        try:
            await userbot_client.connect()
            if await userbot_client.is_user_authorized():
                log.info("Юзербот авторизован. Запускаю мониторинг.")
                tasks.append(userbot_client.run_until_disconnected())
            else:
                log.warning("Юзербот: файл сессии есть, но авторизация не пройдена.")
        except Exception as e:
            log.warning(f"Юзербот: ошибка подключения: {e}")
    else:
        log.warning(
            f"Юзербот: файл {gift_session_file} не найден. "
            f"Мониторинг подарков отключён."
        )

    await asyncio.gather(*tasks)


if __name__ == "__main__":
    asyncio.run(main())
