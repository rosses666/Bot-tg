"""
create_session.py — интерактивный консольный скрипт для создания .session файлов.
Использует DEFAULT_API_ID / DEFAULT_API_HASH напрямую, без ручного ввода.
"""

import os
import re
import asyncio

from telethon import TelegramClient
from telethon.errors import (
    SessionPasswordNeededError,
    FloodWaitError,
)

# ─── Константы ────────────────────────────────────────────────────────────────
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

DEFAULT_API_ID   = 31966691
DEFAULT_API_HASH = "723a93dbd68e180319503f40d2ee191b"
CODES_DIR        = os.path.join(BASE_DIR, "codes")


# ─── Утилиты ──────────────────────────────────────────────────────────────────
def normalize_phone(phone: str) -> str:
    """
    Нормализует номер телефона:
    - убирает пробелы по краям
    - убирает суффикс .session если передан
    - если строка состоит только из цифр и не начинается с '+', добавляет '+'
    """
    phone = phone.strip()
    if phone.lower().endswith(".session"):
        phone = phone[: -len(".session")]
    phone = phone.strip()
    if phone and re.fullmatch(r"\d+", phone):
        phone = "+" + phone
    return phone


def sanitize_folder_name(folder: str) -> str:
    """
    Очищает имя папки:
    - убирает пробелы по краям
    - заменяет обратные слэши на прямые
    - удаляет '..'  и ведущие/замыкающие слэши
    """
    folder = folder.strip()
    folder = folder.replace("\\", "/")
    parts = [p for p in folder.split("/") if p and p != ".."]
    return "/".join(parts)


async def safe_disconnect(client: TelegramClient, label: str = "") -> None:
    """Безопасно отключает клиента, не роняя скрипт при ошибке."""
    try:
        await client.disconnect()
    except Exception as exc:
        print(f"[warn] safe_disconnect{' ' + label if label else ''}: {exc}")


# ─── Основная логика ──────────────────────────────────────────────────────────
async def main() -> None:
    os.makedirs(CODES_DIR, exist_ok=True)

    print("=" * 50)
    print("  Создание Telegram-сессии (.session файла)")
    print("=" * 50)

    # Шаг 1: папка
    raw_folder = input(
        "\nПапка внутри codes/ (например +46, +48, +1, +44, +63)\n> "
    ).strip()
    folder = sanitize_folder_name(raw_folder)
    if not folder:
        folder = ""

    if folder:
        target_dir = os.path.join(CODES_DIR, folder)
    else:
        target_dir = CODES_DIR

    os.makedirs(target_dir, exist_ok=True)
    print(f"[info] Целевая папка: {target_dir}")

    # Шаг 2: номер телефона
    raw_phone = input("\nНомер телефона (например +46701234567)\n> ")
    phone = normalize_phone(raw_phone)
    print(f"[info] Нормализованный номер: {phone}")

    # Путь к сессии (без .session — Telethon добавляет сам)
    session_file_base = os.path.join(target_dir, phone)
    session_file_full = session_file_base + ".session"

    client = TelegramClient(session_file_base, DEFAULT_API_ID, DEFAULT_API_HASH)

    try:
        await client.connect()
        print("[info] Подключение установлено.")

        # Отправка кода
        try:
            sent = await client.send_code_request(phone)
        except FloodWaitError as e:
            print(f"[error] FloodWait: нужно подождать {e.seconds} секунд.")
            return
        except Exception as e:
            print(f"[error] Ошибка отправки кода: {e}")
            return

        code_type = type(sent.type).__name__
        print(f"[info] Код отправлен. Тип доставки: {code_type}")

        # Ввод кода
        raw_code = input("\nВведите код из Telegram\n> ")
        code = re.sub(r"\D", "", raw_code)
        print(f"[info] Очищенный код: {code}")

        # Вход
        try:
            await client.sign_in(phone=phone, code=code)
        except SessionPasswordNeededError:
            print("[info] Аккаунт защищён двухфакторной аутентификацией.")
            password = input("Введите облачный пароль 2FA\n> ").strip()
            try:
                await client.sign_in(password=password)
            except Exception as e:
                print(f"[error] Ошибка входа с паролем 2FA: {e}")
                return
        except FloodWaitError as e:
            print(f"[error] FloodWait при sign_in: {e.seconds} секунд.")
            return
        except Exception as e:
            print(f"[error] Ошибка sign_in: {e}")
            return

        # Итог
        authorized = await client.is_user_authorized()
        file_exists = os.path.isfile(session_file_full)

        print("\n" + "=" * 50)
        print(f"  Статус авторизации : {'✅ авторизован' if authorized else '❌ не авторизован'}")
        print(f"  Путь к .session    : {session_file_full}")
        print(f"  Файл на диске      : {'✅ существует' if file_exists else '❌ не найден'}")
        print("=" * 50)

    except Exception as e:
        print(f"[error] Непредвиденная ошибка: {e}")
    finally:
        await safe_disconnect(client, label=phone)
        print("[info] Клиент отключён.")


if __name__ == "__main__":
    asyncio.run(main())
