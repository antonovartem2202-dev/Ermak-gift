"""ERMAK — Telegram-бот с открытием Mini App, ручным начислением звёзд и проверкой заявок на вывод.
Запуск: BOT_TOKEN=... WEBAPP_URL=https://ваш-сайт ADMIN_IDS=123456789 python bot.py
"""
import asyncio
import json
import logging
import os
import secrets
import sqlite3
import time
from datetime import datetime, timezone
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MenuButtonWebApp,
    Message,
    PreCheckoutQuery,
    WebAppInfo,
)

TOKEN = os.environ["BOT_TOKEN"]
WEBAPP_URL = os.environ["WEBAPP_URL"]
ADMINS = {int(x) for x in os.environ.get("ADMIN_IDS", "").split(",") if x.strip()}
DB_PATH = os.environ.get("DB_PATH", os.path.join(os.path.dirname(__file__), "ermak.db"))
WITHDRAWALS_FILE = os.environ.get(
    "WITHDRAWALS_FILE", os.path.join(os.path.dirname(__file__), "withdrawals.json")
)

bot, dp = Bot(TOKEN), Dispatcher()

db = sqlite3.connect(DB_PATH, isolation_level=None, check_same_thread=False)
db.executescript("""
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS users(
    id INTEGER PRIMARY KEY,
    name TEXT,
    balance INTEGER NOT NULL DEFAULT 0 CHECK(balance>=0)
);
CREATE TABLE IF NOT EXISTS ledger(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER,
    uid INTEGER,
    delta INTEGER,
    kind TEXT,
    ref TEXT UNIQUE
);
""")


def ensure_user(uid: int, name: str = ""):
    db.execute("INSERT OR IGNORE INTO users(id, name) VALUES(?, ?)", (uid, name))


def get_balance(uid: int) -> int:
    ensure_user(uid)
    return db.execute("SELECT balance FROM users WHERE id=?", (uid,)).fetchone()[0]


def credit_balance(uid: int, amount: int, kind: str, ref: str | None = None) -> bool:
    ensure_user(uid)
    try:
        db.execute("BEGIN IMMEDIATE")
        current = db.execute("SELECT balance FROM users WHERE id=?", (uid,)).fetchone()[0]
        if current + amount < 0:
            db.execute("ROLLBACK")
            return False
        db.execute(
            "INSERT INTO ledger(ts, uid, delta, kind, ref) VALUES(?, ?, ?, ?, ?)",
            (int(time.time()), uid, amount, kind, ref),
        )
        db.execute("UPDATE users SET balance = balance + ? WHERE id=?", (amount, uid))
        db.execute("COMMIT")
        return True
    except sqlite3.IntegrityError:
        db.execute("ROLLBACK")
        return False


def is_admin(m: Message) -> bool:
    return bool(m.from_user and m.from_user.id in ADMINS)


def open_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🎁 Открыть ERMAK", web_app=WebAppInfo(url=WEBAPP_URL))]
        ]
    )


def load_withdrawals() -> dict:
    if not os.path.exists(WITHDRAWALS_FILE):
        return {}
    try:
        with open(WITHDRAWALS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_withdrawals(data: dict) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(WITHDRAWALS_FILE)), exist_ok=True)
    with open(WITHDRAWALS_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def create_withdrawal_record(
    user_id: int, username: str, gift_name: str, gift_value: int, recipient: str
) -> dict:
    db_w = load_withdrawals()
    while True:
        code = "ERM-" + secrets.token_hex(3).upper()
        if code not in db_w:
            break

    record = {
        "code": code,
        "user_id": int(user_id),
        "username": username or f"ID {user_id}",
        "gift_name": gift_name,
        "gift_value": int(gift_value),
        "recipient": recipient,
        "status": "В обработке",
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
    }
    db_w[code] = record
    save_withdrawals(db_w)
    return record


async def notify_admins_withdrawal(record: dict):
    text = (
        f"🎁 <b>НОВАЯ ЗАЯВКА #{record['code']}</b>\n"
        f"👤 <b>Игрок:</b> {record['username']} (<code>{record['user_id']}</code>)\n"
        f"🎀 <b>Подарок:</b> {record['gift_name']} (★ {record['gift_value']})\n"
        f"📩 <b>Получатель:</b> {record['recipient']}\n"
        f"🕒 <b>Время:</b> {record['created_at']}\n"
        f"📌 <b>Статус:</b> {record['status']}\n"
        f"🔎 Проверка: <code>/check {record['code']}</code>"
    )
    for admin_id in ADMINS:
        try:
            await bot.send_message(admin_id, text, parse_mode="HTML")
        except Exception:
            pass


@dp.message(CommandStart())
async def start(m: Message):
    if m.from_user:
        ensure_user(m.from_user.id, m.from_user.username or "")
    await m.answer(
        "<b>ERMAK</b> — кейсы, апгрейд и подарки Telegram за звёзды ★\n\nЖми кнопку, чтобы играть.",
        reply_markup=open_kb(),
        parse_mode="HTML",
    )


@dp.message(Command("help"))
async def help_(m: Message):
    await m.answer(
        "Вопросы по выводу и пополнению: напиши администратору.",
        reply_markup=open_kb(),
    )


# ---------- Проверка и управление заявками на вывод ----------
@dp.message(Command("check"))
async def cmd_check(m: Message):
    if not is_admin(m):
        return

    parts = (m.text or "").strip().split(maxsplit=1)
    raw_code = parts[1] if len(parts) > 1 else ""
    code = raw_code.strip().upper().lstrip("#")
    if not code:
        await m.answer("Укажи код заявки. Пример: <code>/check ERM-1A2B3C</code>", parse_mode="HTML")
        return

    rec = load_withdrawals().get(code)
    if not rec:
        await m.answer(
            f"❌ Заявка <code>#{code}</code> не найдена (возможно, текст написан от руки).",
            parse_mode="HTML",
        )
        return

    await m.answer(
        f"✅ <b>ЗАЯВКА ПОДТВЕРЖДЕНА · #{rec['code']}</b>\n"
        f"👤 <b>Игрок:</b> {rec['username']} (<code>{rec['user_id']}</code>)\n"
        f"🎀 <b>Подарок:</b> {rec['gift_name']} (★ {rec['gift_value']})\n"
        f"📩 <b>Получатель:</b> {rec['recipient']}\n"
        f"🕒 <b>Создана:</b> {rec['created_at']}\n"
        f"📌 <b>Статус:</b> {rec['status']}",
        parse_mode="HTML",
    )


@dp.message(Command("withdraws"))
async def cmd_withdraws(m: Message):
    if not is_admin(m):
        return

    db_w = load_withdrawals()
    if not db_w:
        await m.answer("Заявок пока нет.")
        return

    items = list(db_w.values())[-10:]
    lines = ["📋 <b>Последние заявки:</b>"]
    for r in reversed(items):
        lines.append(
            f"• <code>#{r['code']}</code> — {r['gift_name']} → {r['recipient']} [{r['status']}]"
        )
    await m.answer("\n".join(lines), parse_mode="HTML")


@dp.message(Command("done"))
async def cmd_done(m: Message):
    if not is_admin(m):
        return

    parts = (m.text or "").strip().split(maxsplit=1)
    raw_code = parts[1] if len(parts) > 1 else ""
    code = raw_code.strip().upper().lstrip("#")
    if not code:
        await m.answer("Укажи код заявки. Пример: <code>/done ERM-1A2B3C</code>", parse_mode="HTML")
        return

    db_w = load_withdrawals()
    rec = db_w.get(code)
    if not rec:
        await m.answer(f"❌ Заявка <code>#{code}</code> не найдена.", parse_mode="HTML")
        return

    rec["status"] = "Выполнено"
    save_withdrawals(db_w)
    await m.answer(
        f"✅ Заявка <code>#{code}</code> отмечена как <b>Выполнено</b>.",
        parse_mode="HTML",
    )


# ---------- Ручное пополнение по команде админа ----------
# Пример: /addstars 123456789 500
@dp.message(Command("addstars"))
async def cmd_addstars(m: Message):
    if not is_admin(m):
        return

    parts = (m.text or "").strip().split()
    if len(parts) != 3:
        await m.answer("Формат: <code>/addstars TELEGRAM_ID СУММА</code>", parse_mode="HTML")
        return

    try:
        target_uid = int(parts[1])
        stars = int(parts[2])
    except ValueError:
        await m.answer("TELEGRAM_ID и СУММА должны быть целыми числами.")
        return

    if stars == 0 or not (-1_000_000 <= stars <= 1_000_000):
        await m.answer("Сумма должна быть от -1 000 000 до 1 000 000 и не равна 0.")
        return

    ref = f"admin_add:{m.from_user.id}:{target_uid}:{secrets.token_hex(6)}"
    if not credit_balance(target_uid, stars, "deposit_admin", ref):
        await m.answer("Не удалось изменить баланс (проверьте, не уходит ли баланс в минус).")
        return

    new_bal = get_balance(target_uid)
    await m.answer(
        f"✅ Пользователю <code>{target_uid}</code> начислено <b>{stars}</b> ★.\n"
        f"Текущий баланс: <b>{new_bal}</b> ★",
        parse_mode="HTML",
    )
    try:
        await bot.send_message(
            target_uid,
            f"Ваш баланс пополнен на <b>{stars}</b> ★. Текущий баланс: <b>{new_bal}</b> ★",
            parse_mode="HTML",
        )
    except Exception:
        pass


# ---------- Пополнение звёздами Telegram (XTR) ----------
@dp.pre_checkout_query()
async def pre(q: PreCheckoutQuery):
    parts = (q.invoice_payload or "").split(":")
    valid = (
        len(parts) == 3
        and parts[0] == "dep"
        and parts[1].isdigit()
        and int(parts[1]) == q.from_user.id
        and q.currency == "XTR"
    )
    await q.answer(
        ok=valid,
        error_message=None if valid else "Счёт недействителен. Создайте новый счёт в ERMAK.",
    )


@dp.message(F.successful_payment)
async def paid(m: Message):
    p = m.successful_payment
    if not p or not m.from_user:
        return
    parts = (p.invoice_payload or "").split(":")
    if (
        len(parts) != 3
        or parts[0] != "dep"
        or not parts[1].isdigit()
        or int(parts[1]) != m.from_user.id
        or p.currency != "XTR"
    ):
        return

    if credit_balance(m.from_user.id, p.total_amount, "deposit_stars", "xtr:" + p.telegram_payment_charge_id):
        await m.answer(
            f"✅ Зачислено {p.total_amount} ★. Баланс: {get_balance(m.from_user.id)} ★"
        )
    else:
        await m.answer("Этот платёж уже обработан.")


async def main():
    logging.basicConfig(level=logging.INFO)
    await bot.set_chat_menu_button(
        menu_button=MenuButtonWebApp(text="ERMAK", web_app=WebAppInfo(url=WEBAPP_URL))
    )
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
