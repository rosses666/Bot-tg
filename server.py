# server.py — FastAPI API + static index.html
# Python 3.10 | Deploy: Render (web service)
# Run: uvicorn server:app --host 0.0.0.0 --port $PORT

import os
import sys
import time
import hmac
import hashlib
import json
import logging
import sqlite3
from pathlib import Path
from urllib.parse import unquote, parse_qsl

from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

# ── Logging ───────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("api")

# ── Config ────────────────────────────────────────────────────────────────────
BOT_TOKEN = os.getenv("BOT_TOKEN", "8815330933:AAGS5_uX8_qrH3VQewremIv3JgGNGOGBJkk")

BASE_DIR = Path(__file__).parent
DATA_DIR = Path("/data") if (Path("/data").exists() and os.getenv("RENDER")) else BASE_DIR

try:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
except PermissionError:
    DATA_DIR = BASE_DIR

DB_NAME       = str(DATA_DIR / "shop.db")
INDEX_HTML    = BASE_DIR / "index.html"
CACHE_TTL_SEC = 10  # секунд

# ── Cache (in-memory, single-process) ────────────────────────────────────────
_catalog_cache: dict = {"data": None, "ts": 0.0}


def invalidate_cache() -> None:
    _catalog_cache["data"] = None
    _catalog_cache["ts"]   = 0.0


def get_cached_catalog() -> list[dict] | None:
    if _catalog_cache["data"] is not None:
        if time.monotonic() - _catalog_cache["ts"] < CACHE_TTL_SEC:
            return _catalog_cache["data"]
    return None


def set_cached_catalog(data: list[dict]) -> None:
    _catalog_cache["data"] = data
    _catalog_cache["ts"]   = time.monotonic()


# ── DB helpers ────────────────────────────────────────────────────────────────
def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_NAME, check_same_thread=False, timeout=20)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def db_get_user(user_id: int) -> sqlite3.Row | None:
    conn = get_conn()
    row  = conn.execute("SELECT user_id, balance FROM users WHERE user_id=?", (user_id,)).fetchone()
    conn.close()
    return row


def db_upsert_user(user_id: int, username: str, full_name: str) -> None:
    conn = get_conn()
    conn.execute("""
        INSERT INTO users (user_id, username, full_name)
        VALUES (?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            username  = excluded.username,
            full_name = excluded.full_name
    """, (user_id, username, full_name))
    conn.commit()
    conn.close()


def db_get_products() -> list[dict]:
    conn = get_conn()
    rows = conn.execute(
        "SELECT id, title, description, price FROM products WHERE is_sold=0 ORDER BY id DESC"
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def db_get_promo(code: str) -> sqlite3.Row | None:
    conn = get_conn()
    row  = conn.execute(
        "SELECT id, code, discount, uses_left FROM promocodes WHERE code=? AND uses_left > 0",
        (code.upper(),)
    ).fetchone()
    conn.close()
    return row


def db_buy(user_id: int, lot_id: int, promo_code: str | None) -> dict:
    """
    Атомарная покупка: проверяем баланс, списываем, отдаём данные.
    Возвращает dict с phone и two_fa или выбрасывает ValueError.
    """
    conn = get_conn()
    try:
        conn.execute("BEGIN EXCLUSIVE")

        # Получаем лот
        lot = conn.execute(
            "SELECT id, title, price, phone, two_fa, is_sold FROM products WHERE id=?",
            (lot_id,)
        ).fetchone()
        if not lot:
            raise ValueError("Лот не найден")
        if lot["is_sold"]:
            raise ValueError("Лот уже продан")

        price = float(lot["price"])

        # Применяем промокод
        discount_pct = 0.0
        promo_id     = None
        if promo_code:
            promo = conn.execute(
                "SELECT id, discount, uses_left FROM promocodes WHERE code=? AND uses_left > 0",
                (promo_code.upper(),)
            ).fetchone()
            if not promo:
                raise ValueError("Промокод недействителен или исчерпан")
            discount_pct = float(promo["discount"])
            promo_id     = promo["id"]

        final_price = price * (1 - discount_pct / 100)

        # Проверяем баланс
        user = conn.execute("SELECT balance FROM users WHERE user_id=?", (user_id,)).fetchone()
        if not user:
            raise ValueError("Пользователь не найден — сначала откройте магазин через бота")
        balance = float(user["balance"])
        if balance < final_price:
            raise ValueError(f"Недостаточно средств. Нужно {final_price:.2f} ₽, у вас {balance:.2f} ₽")

        # Списываем баланс
        conn.execute(
            "UPDATE users SET balance = balance - ? WHERE user_id=?",
            (final_price, user_id)
        )

        # Помечаем лот как проданный
        conn.execute(
            "UPDATE products SET is_sold=1, sold_to=? WHERE id=?",
            (user_id, lot_id)
        )

        # Уменьшаем uses_left промокода
        if promo_id is not None:
            conn.execute(
                "UPDATE promocodes SET uses_left = uses_left - 1 WHERE id=?",
                (promo_id,)
            )

        conn.execute("COMMIT")
        conn.close()

        invalidate_cache()

        return {
            "title":      lot["title"],
            "phone":      lot["phone"],
            "two_fa":     lot["two_fa"],
            "price_paid": round(final_price, 2),
            "discount":   discount_pct,
        }

    except Exception:
        conn.execute("ROLLBACK")
        conn.close()
        raise


# ── HMAC validation ───────────────────────────────────────────────────────────
def validate_init_data(init_data: str) -> dict:
    """
    Проверяем подпись initData от Telegram WebApp.
    https://core.telegram.org/bots/webapps#validating-data-received-via-the-mini-app
    """
    if not BOT_TOKEN:
        raise HTTPException(status_code=500, detail="BOT_TOKEN не настроен")

    params = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = params.pop("hash", "")

    # Строка для подписи
    data_check_string = "\n".join(
        f"{k}={v}" for k, v in sorted(params.items())
    )

    secret_key = hmac.new(
        b"WebAppData",
        BOT_TOKEN.encode(),
        hashlib.sha256
    ).digest()

    computed_hash = hmac.new(
        secret_key,
        data_check_string.encode(),
        hashlib.sha256
    ).hexdigest()

    if not hmac.compare_digest(computed_hash, received_hash):
        raise HTTPException(status_code=403, detail="Невалидная подпись initData")

    # Парсим user
    user_json = params.get("user", "{}")
    try:
        user = json.loads(unquote(user_json))
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Невалидный user JSON")

    return user


# ── FastAPI app ───────────────────────────────────────────────────────────────
app = FastAPI(title="TG Shop API", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# ── Pydantic models ───────────────────────────────────────────────────────────
class InitRequest(BaseModel):
    init_data: str = Field(..., min_length=10)


class BuyRequest(BaseModel):
    init_data:  str = Field(..., min_length=10)
    lot_id:     int
    promo_code: str | None = None


class PromoRequest(BaseModel):
    init_data:  str = Field(..., min_length=10)
    promo_code: str


# ── Routes ────────────────────────────────────────────────────────────────────
@app.get("/", response_class=HTMLResponse)
async def serve_index():
    if INDEX_HTML.exists():
        return HTMLResponse(INDEX_HTML.read_text(encoding="utf-8"))
    return HTMLResponse("<h1>index.html not found</h1>", status_code=404)


@app.get("/health")
async def health():
    return {"status": "ok", "db": DB_NAME}


@app.post("/api/init")
async def api_init(body: InitRequest):
    user = validate_init_data(body.init_data)
    user_id   = user.get("id")
    username  = user.get("username", "")
    full_name = f"{user.get('first_name', '')} {user.get('last_name', '')}".strip()

    if not user_id:
        raise HTTPException(status_code=400, detail="user_id не найден в initData")

    db_upsert_user(user_id, username, full_name)

    db_user = db_get_user(user_id)
    balance = float(db_user["balance"]) if db_user else 0.0

    # Кэш каталога
    catalog = get_cached_catalog()
    if catalog is None:
        catalog = db_get_products()
        set_cached_catalog(catalog)
        log.info("Catalog cache miss, loaded %d items", len(catalog))

    return {
        "user_id":   user_id,
        "username":  username,
        "full_name": full_name,
        "balance":   balance,
        "catalog":   catalog,
    }


@app.post("/api/buy")
async def api_buy(body: BuyRequest):
    user = validate_init_data(body.init_data)
    user_id = user.get("id")
    if not user_id:
        raise HTTPException(status_code=400, detail="user_id не найден")

    try:
        result = db_buy(user_id, body.lot_id, body.promo_code)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    return result


@app.post("/api/promo")
async def api_promo(body: PromoRequest):
    user = validate_init_data(body.init_data)
    if not user.get("id"):
        raise HTTPException(status_code=400, detail="user_id не найден")

    promo = db_get_promo(body.promo_code)
    if not promo:
        raise HTTPException(status_code=404, detail="Промокод не найден или исчерпан")

    return {
        "code":      promo["code"],
        "discount":  promo["discount"],
        "uses_left": promo["uses_left"],
    }


# ── Main ──────────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", "8000"))
    log.info("Starting API on port %d, DB: %s", port, DB_NAME)
    uvicorn.run("server:app", host="0.0.0.0", port=port, reload=False)
