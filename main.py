# main.py — Telegram Bot (aiogram 2.25.2)
# Python 3.10 | Deploy: Render (worker)
# Run: python main.py

import os
import sys
import logging
import sqlite3
import asyncio
from pathlib import Path

from aiogram import Bot, Dispatcher, types, executor
from aiogram.types import (
    ReplyKeyboardMarkup, KeyboardButton, WebAppInfo,
    InlineKeyboardMarkup, InlineKeyboardButton
)
from aiogram.dispatcher.filters import Text

# ── Logging ──────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("bot")

# ── Config ────────────────────────────────────────────────────────────────────
BOT_TOKEN = os.getenv("BOT_TOKEN", "8815330933:AAGS5_uX8_qrH3VQewremIv3JgGNGOGBJkk")
ADMIN_IDS = [int(x) for x in os.getenv("ADMIN_IDS", "5905797853").split(",") if x.strip()]
WEBAPP_URL  = os.getenv("WEBAPP_URL",  "https://your-frontend.vercel.app")

BASE_DIR = Path(__file__).parent
DATA_DIR = Path("/data") if (Path("/data").exists() and os.getenv("RENDER")) else BASE_DIR

try:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
except PermissionError:
    log.warning("Cannot create /data, falling back to BASE_DIR")
    DATA_DIR = BASE_DIR

DB_NAME = str(DATA_DIR / "shop.db")

# ── Database ──────────────────────────────────────────────────────────────────
def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_NAME, check_same_thread=False, timeout=20)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def init_db() -> None:
    conn = get_conn()
    cur = conn.cursor()

    cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id    INTEGER PRIMARY KEY,
            username   TEXT,
            full_name  TEXT,
            balance    REAL    NOT NULL DEFAULT 0.0,
            created_at TEXT    NOT NULL DEFAULT (datetime('now'))
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS products (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            title      TEXT    NOT NULL,
            description TEXT   NOT NULL DEFAULT '',
            price      REAL    NOT NULL,
            phone      TEXT    NOT NULL,
            two_fa     TEXT    NOT NULL DEFAULT '',
            is_sold    INTEGER NOT NULL DEFAULT 0,
            sold_to    INTEGER,
            created_at TEXT    NOT NULL DEFAULT (datetime('now'))
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS promocodes (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            code        TEXT    NOT NULL UNIQUE,
            discount    REAL    NOT NULL,
            uses_left   INTEGER NOT NULL DEFAULT 1,
            created_at  TEXT    NOT NULL DEFAULT (datetime('now'))
        )
    """)

    # Индексы
    cur.execute("CREATE INDEX IF NOT EXISTS idx_products_sold ON products(is_sold);")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_promo_code   ON promocodes(code);")

    # Миграция: добавляем недостающие колонки если БД старая
    existing_cols = {row[1] for row in cur.execute("PRAGMA table_info(products)")}
    if "description" not in existing_cols:
        cur.execute("ALTER TABLE products ADD COLUMN description TEXT NOT NULL DEFAULT ''")

    conn.commit()
    conn.close()
    log.info("DB initialized at %s", DB_NAME)


# ── Helpers ───────────────────────────────────────────────────────────────────
def user_exists(user_id: int) -> bool:
    conn = get_conn()
    row = conn.execute("SELECT 1 FROM users WHERE user_id=?", (user_id,)).fetchone()
    conn.close()
    return row is not None


def upsert_user(user: types.User) -> None:
    conn = get_conn()
    conn.execute("""
        INSERT INTO users (user_id, username, full_name)
        VALUES (?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            username  = excluded.username,
            full_name = excluded.full_name
    """, (user.id, user.username or "", user.full_name))
    conn.commit()
    conn.close()


def get_balance(user_id: int) -> float:
    conn = get_conn()
    row = conn.execute("SELECT balance FROM users WHERE user_id=?", (user_id,)).fetchone()
    conn.close()
    return float(row["balance"]) if row else 0.0


def add_balance(user_id: int, amount: float) -> float:
    conn = get_conn()
    conn.execute("UPDATE users SET balance = balance + ? WHERE user_id=?", (amount, user_id))
    conn.commit()
    row = conn.execute("SELECT balance FROM users WHERE user_id=?", (user_id,)).fetchone()
    conn.close()
    return float(row["balance"])


def add_product(title: str, description: str, price: float, phone: str, two_fa: str) -> int:
    conn = get_conn()
    cur = conn.execute(
        "INSERT INTO products (title, description, price, phone, two_fa) VALUES (?,?,?,?,?)",
        (title, description, price, phone, two_fa)
    )
    conn.commit()
    pid = cur.lastrowid
    conn.close()
    return pid


def add_promocode(code: str, discount: float, uses: int) -> None:
    conn = get_conn()
    conn.execute(
        "INSERT OR REPLACE INTO promocodes (code, discount, uses_left) VALUES (?,?,?)",
        (code.upper(), discount, uses)
    )
    conn.commit()
    conn.close()


def list_products(only_available: bool = False) -> list[sqlite3.Row]:
    conn = get_conn()
    if only_available:
        rows = conn.execute(
            "SELECT id, title, description, price, is_sold FROM products WHERE is_sold=0 ORDER BY id DESC"
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT id, title, description, price, is_sold FROM products ORDER BY id DESC"
        ).fetchall()
    conn.close()
    return rows


def list_promocodes() -> list[sqlite3.Row]:
    conn = get_conn()
    rows = conn.execute("SELECT code, discount, uses_left FROM promocodes ORDER BY id DESC").fetchall()
    conn.close()
    return rows


def list_users() -> list[sqlite3.Row]:
    conn = get_conn()
    rows = conn.execute("SELECT user_id, username, full_name, balance FROM users ORDER BY created_at DESC").fetchall()
    conn.close()
    return rows


# ── Bot & Dispatcher ──────────────────────────────────────────────────────────
bot = Bot(token=BOT_TOKEN, parse_mode=types.ParseMode.HTML)
dp  = Dispatcher(bot)

# Состояния (простой in-memory стейт без FSM-storage)
user_state: dict[int, dict] = {}


def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


def main_keyboard(user_id: int) -> ReplyKeyboardMarkup:
    kb = ReplyKeyboardMarkup(resize_keyboard=True)
    kb.add(KeyboardButton("🚀 Открыть магазин", web_app=WebAppInfo(url=WEBAPP_URL)))
    kb.add(KeyboardButton("💰 Баланс"), KeyboardButton("ℹ️ Помощь"))
    if is_admin(user_id):
        kb.add(KeyboardButton("🔧 Админ"))
    return kb


def admin_keyboard() -> ReplyKeyboardMarkup:
    kb = ReplyKeyboardMarkup(resize_keyboard=True)
    kb.row(KeyboardButton("➕ Лот"), KeyboardButton("🎟 Промокод"))
    kb.row(KeyboardButton("💵 Пополнить"), KeyboardButton("📋 Лоты"))
    kb.row(KeyboardButton("📋 Промокоды"), KeyboardButton("👥 Пользователи"))
    kb.add(KeyboardButton("🔙 Назад"))
    return kb


# ── Handlers: старт ───────────────────────────────────────────────────────────
@dp.message_handler(commands=["start"])
async def cmd_start(msg: types.Message):
    upsert_user(msg.from_user)
    await msg.answer(
        f"👋 Привет, <b>{msg.from_user.full_name}</b>!\n\n"
        "Добро пожаловать в магазин аккаунтов.\n"
        "Нажми кнопку ниже, чтобы открыть каталог.",
        reply_markup=main_keyboard(msg.from_user.id)
    )


@dp.message_handler(Text(equals="💰 Баланс"))
async def cmd_balance(msg: types.Message):
    upsert_user(msg.from_user)
    bal = get_balance(msg.from_user.id)
    await msg.answer(f"💰 Ваш баланс: <b>{bal:.2f} ₽</b>")


@dp.message_handler(Text(equals="ℹ️ Помощь"))
async def cmd_help(msg: types.Message):
    await msg.answer(
        "📌 <b>Как купить аккаунт:</b>\n"
        "1. Нажми «🚀 Открыть магазин»\n"
        "2. Выбери лот\n"
        "3. Используй промокод (если есть)\n"
        "4. Нажми «Купить»\n\n"
        "По вопросам: @support"
    )


# ── Handlers: админ ───────────────────────────────────────────────────────────
@dp.message_handler(Text(equals="🔧 Админ"))
async def cmd_admin(msg: types.Message):
    if not is_admin(msg.from_user.id):
        return
    await msg.answer("🔧 Панель администратора", reply_markup=admin_keyboard())


@dp.message_handler(Text(equals="🔙 Назад"))
async def cmd_back(msg: types.Message):
    user_state.pop(msg.from_user.id, None)
    await msg.answer("Главное меню", reply_markup=main_keyboard(msg.from_user.id))


# ── Добавить лот ──────────────────────────────────────────────────────────────
@dp.message_handler(Text(equals="➕ Лот"))
async def admin_add_lot_start(msg: types.Message):
    if not is_admin(msg.from_user.id):
        return
    user_state[msg.from_user.id] = {"action": "add_lot", "step": "title"}
    await msg.answer(
        "📦 <b>Добавление лота</b>\n\nВведи название лота:",
        reply_markup=types.ReplyKeyboardRemove()
    )


# ── Добавить промокод ─────────────────────────────────────────────────────────
@dp.message_handler(Text(equals="🎟 Промокод"))
async def admin_add_promo_start(msg: types.Message):
    if not is_admin(msg.from_user.id):
        return
    user_state[msg.from_user.id] = {"action": "add_promo", "step": "code"}
    await msg.answer(
        "🎟 <b>Добавление промокода</b>\n\nВведи код (латиница):",
        reply_markup=types.ReplyKeyboardRemove()
    )


# ── Пополнить баланс ──────────────────────────────────────────────────────────
@dp.message_handler(Text(equals="💵 Пополнить"))
async def admin_topup_start(msg: types.Message):
    if not is_admin(msg.from_user.id):
        return
    user_state[msg.from_user.id] = {"action": "topup", "step": "user_id"}
    await msg.answer(
        "💵 <b>Пополнение баланса</b>\n\nВведи user_id пользователя:",
        reply_markup=types.ReplyKeyboardRemove()
    )


# ── Список лотов ──────────────────────────────────────────────────────────────
@dp.message_handler(Text(equals="📋 Лоты"))
async def admin_list_lots(msg: types.Message):
    if not is_admin(msg.from_user.id):
        return
    rows = list_products()
    if not rows:
        await msg.answer("Лотов нет.", reply_markup=admin_keyboard())
        return
    lines = []
    for r in rows:
        status = "✅" if not r["is_sold"] else "❌"
        lines.append(f"{status} #{r['id']} <b>{r['title']}</b> — {r['price']:.2f} ₽")
    await msg.answer("\n".join(lines), reply_markup=admin_keyboard())


# ── Список промокодов ─────────────────────────────────────────────────────────
@dp.message_handler(Text(equals="📋 Промокоды"))
async def admin_list_promos(msg: types.Message):
    if not is_admin(msg.from_user.id):
        return
    rows = list_promocodes()
    if not rows:
        await msg.answer("Промокодов нет.", reply_markup=admin_keyboard())
        return
    lines = [f"<code>{r['code']}</code> — {r['discount']}% ({r['uses_left']} исп.)" for r in rows]
    await msg.answer("\n".join(lines), reply_markup=admin_keyboard())


# ── Список пользователей ──────────────────────────────────────────────────────
@dp.message_handler(Text(equals="👥 Пользователи"))
async def admin_list_users(msg: types.Message):
    if not is_admin(msg.from_user.id):
        return
    rows = list_users()
    if not rows:
        await msg.answer("Нет пользователей.", reply_markup=admin_keyboard())
        return
    lines = []
    for r in rows:
        name = f"@{r['username']}" if r["username"] else r["full_name"]
        lines.append(f"<code>{r['user_id']}</code> {name} — {r['balance']:.2f} ₽")
    # Телеграм режет сообщения >4096 символов
    text = "\n".join(lines)
    for chunk in [text[i:i+4000] for i in range(0, len(text), 4000)]:
        await msg.answer(chunk)
    await msg.answer("—", reply_markup=admin_keyboard())


# ── Универсальный обработчик шагов (стейт-машина) ────────────────────────────
@dp.message_handler(lambda msg: msg.from_user.id in user_state)
async def handle_state(msg: types.Message):
    uid   = msg.from_user.id
    state = user_state.get(uid, {})
    action = state.get("action")
    step   = state.get("step")
    text   = msg.text.strip()

    # ── add_lot ──
    if action == "add_lot":
        if step == "title":
            state["title"] = text
            state["step"]  = "description"
            user_state[uid] = state
            await msg.answer("Введи описание лота:")

        elif step == "description":
            state["description"] = text
            state["step"]        = "price"
            user_state[uid]      = state
            await msg.answer("Введи цену (число, рубли):")

        elif step == "price":
            try:
                state["price"] = float(text.replace(",", "."))
            except ValueError:
                await msg.answer("❌ Неверный формат цены. Введи число:")
                return
            state["step"] = "phone"
            user_state[uid] = state
            await msg.answer("Введи номер телефона аккаунта:")

        elif step == "phone":
            state["phone"] = text
            state["step"]  = "two_fa"
            user_state[uid] = state
            await msg.answer("Введи 2FA-пароль (или '-' если нет):")

        elif step == "two_fa":
            two_fa = "" if text == "-" else text
            pid = add_product(
                state["title"],
                state["description"],
                state["price"],
                state["phone"],
                two_fa,
            )
            user_state.pop(uid, None)
            await msg.answer(
                f"✅ Лот <b>#{pid}</b> добавлен!\n"
                f"<b>{state['title']}</b> — {state['price']:.2f} ₽",
                reply_markup=admin_keyboard()
            )

    # ── add_promo ──
    elif action == "add_promo":
        if step == "code":
            state["code"] = text.upper()
            state["step"] = "discount"
            user_state[uid] = state
            await msg.answer("Введи скидку в % (например 15):")

        elif step == "discount":
            try:
                discount = float(text.replace(",", "."))
                if not (0 < discount <= 100):
                    raise ValueError
            except ValueError:
                await msg.answer("❌ Введи число от 1 до 100:")
                return
            state["discount"] = discount
            state["step"]     = "uses"
            user_state[uid]   = state
            await msg.answer("Сколько раз можно использовать промокод?")

        elif step == "uses":
            try:
                uses = int(text)
                if uses < 1:
                    raise ValueError
            except ValueError:
                await msg.answer("❌ Введи целое число >= 1:")
                return
            add_promocode(state["code"], state["discount"], uses)
            user_state.pop(uid, None)
            await msg.answer(
                f"✅ Промокод <code>{state['code']}</code> создан!\n"
                f"Скидка: {state['discount']}% | Использований: {uses}",
                reply_markup=admin_keyboard()
            )

    # ── topup ──
    elif action == "topup":
        if step == "user_id":
            try:
                target_uid = int(text)
            except ValueError:
                await msg.answer("❌ Неверный user_id:")
                return
            state["target_uid"] = target_uid
            state["step"]       = "amount"
            user_state[uid]     = state
            await msg.answer("Введи сумму пополнения (рубли):")

        elif step == "amount":
            try:
                amount = float(text.replace(",", "."))
                if amount <= 0:
                    raise ValueError
            except ValueError:
                await msg.answer("❌ Введи положительное число:")
                return
            target_uid = state["target_uid"]
            if not user_exists(target_uid):
                user_state.pop(uid, None)
                await msg.answer("❌ Пользователь не найден.", reply_markup=admin_keyboard())
                return
            new_bal = add_balance(target_uid, amount)
            user_state.pop(uid, None)
            await msg.answer(
                f"✅ Баланс <code>{target_uid}</code> пополнен на {amount:.2f} ₽\n"
                f"Новый баланс: {new_bal:.2f} ₽",
                reply_markup=admin_keyboard()
            )
            try:
                await bot.send_message(
                    target_uid,
                    f"💰 Ваш баланс пополнен на <b>{amount:.2f} ₽</b>\n"
                    f"Текущий баланс: <b>{new_bal:.2f} ₽</b>"
                )
            except Exception:
                pass


# ── Fallback ──────────────────────────────────────────────────────────────────
@dp.message_handler()
async def fallback(msg: types.Message):
    upsert_user(msg.from_user)
    await msg.answer("Используй кнопки меню 👇", reply_markup=main_keyboard(msg.from_user.id))


# ── Entry point ───────────────────────────────────────────────────────────────
if __name__ == "__main__":
    if not BOT_TOKEN:
        sys.exit("BOT_TOKEN is not set.")
    
    # 1. Принудительно создаем папку для БД и инициализируем таблицы
    os.makedirs(os.path.dirname(DB_NAME), exist_ok=True)
    init_db()
    
    # 2. Создаем цикл событий для Amvera
    try:
        loop = asyncio.get_event_loop()
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        
    log.info("Бот запускается...")
    executor.start_polling(dp, skip_updates=True)