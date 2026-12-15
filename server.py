"""ERMAK — сервер: баланс в звёздах, пополнение (Stars / TON / подарки), кейсы на сервере.
Запуск: BOT_TOKEN=... WEBAPP_URL=https://... ADMIN_IDS=123,456 TON_ADDRESS=UQ... python server.py
Баланс хранится ТОЛЬКО здесь (SQLite). Клиент ничего не начисляет сам.
"""
import asyncio, hashlib, hmac, json, logging, os, secrets, sqlite3, time
from urllib.parse import parse_qsl, urlsplit
import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import (InlineKeyboardButton, InlineKeyboardMarkup, LabeledPrice,
                           MenuButtonWebApp, Message, PreCheckoutQuery, WebAppInfo)

TOKEN = os.environ["BOT_TOKEN"]; WEBAPP_URL = os.environ["WEBAPP_URL"]
_web_origin = urlsplit(WEBAPP_URL)
ALLOWED_ORIGIN = os.environ.get("WEBAPP_ORIGIN", f"{_web_origin.scheme}://{_web_origin.netloc}")
ADMINS = {int(x) for x in os.environ.get("ADMIN_IDS", "").split(",") if x}
TON_ADDRESS = os.environ.get("TON_ADDRESS", "")          # кошелёк проекта для приёма TON
STARS_PER_TON = float(os.environ.get("STARS_PER_TON", "0"))  # курс зачисления; 0 = TON-пополнение выключено
GIFT_RATE = float(os.environ.get("GIFT_RATE", "0.85"))    # подарок зачисляется по 85% от флора
CATALOG = json.load(open(os.path.join(os.path.dirname(__file__), "catalog.json"), encoding="utf8"))
ITEMS = {i["id"]: i for i in CATALOG["items"]}; CASES = {c["id"]: c for c in CATALOG["cases"]}
SELL = 0.9
bot, dp = Bot(TOKEN), Dispatcher()
db = sqlite3.connect("ermak.db", isolation_level=None, check_same_thread=False)
db.executescript("""
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, name TEXT, balance INTEGER NOT NULL DEFAULT 0 CHECK(balance>=0));
CREATE TABLE IF NOT EXISTS inv(uid INTEGER, item TEXT, n INTEGER NOT NULL CHECK(n>=0), PRIMARY KEY(uid,item));
CREATE TABLE IF NOT EXISTS ledger(id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER, uid INTEGER, delta INTEGER, kind TEXT, ref TEXT UNIQUE);
CREATE TABLE IF NOT EXISTS deposit_requests(
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 ts INTEGER NOT NULL,
 uid INTEGER NOT NULL,
 method TEXT NOT NULL CHECK(method IN ('gift','ton')),
 details TEXT NOT NULL,
 tx_ref TEXT UNIQUE,
 status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','approved','rejected')),
 credited_stars INTEGER NOT NULL DEFAULT 0,
 reviewed_by INTEGER,
 reviewed_at INTEGER,
 admin_note TEXT
);
""")

def ensure(uid, name=""): db.execute("INSERT OR IGNORE INTO users(id,name) VALUES(?,?)", (uid, name))
def balance(uid): ensure(uid); return db.execute("SELECT balance FROM users WHERE id=?", (uid,)).fetchone()[0]
def credit(uid, amount, kind, ref=None):
    """Атомарное изменение баланса. ref уникален: повторное начисление по тому же платежу невозможно."""
    ensure(uid)
    try:
        db.execute("BEGIN IMMEDIATE")
        db.execute("INSERT INTO ledger(ts,uid,delta,kind,ref) VALUES(?,?,?,?,?)", (int(time.time()), uid, amount, kind, ref))
        db.execute("UPDATE users SET balance=balance+? WHERE id=?", (amount, uid))
        db.execute("COMMIT"); return True
    except sqlite3.IntegrityError:
        db.execute("ROLLBACK"); return False

def check_init(init_data: str):
    d = dict(parse_qsl(init_data, keep_blank_values=True)); h = d.pop("hash", "")
    s = "\n".join(f"{k}={v}" for k, v in sorted(d.items()))
    key = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    if not hmac.compare_digest(hmac.new(key, s.encode(), hashlib.sha256).hexdigest(), h): return None
    if time.time() - int(d.get("auth_date", 0)) > 86400: return None
    return json.loads(d["user"])

async def user_of(req):
    body = await req.json() if req.can_read_body else {}
    u = check_init(body.get("initData", ""))
    if not u: raise web.HTTPUnauthorized()
    ensure(u["id"], u.get("username") or ""); return u, body



@web.middleware
async def cors_middleware(request, handler):
    if request.method == "OPTIONS":
        response = web.Response(status=204)
    else:
        response = await handler(request)
    origin = request.headers.get("Origin", "")
    if origin == ALLOWED_ORIGIN:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Vary"] = "Origin"
        response.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type"
    return response

# ---------- API ----------
async def api_me(req):
    u, _ = await user_of(req)
    inv = {r[0]: r[1] for r in db.execute("SELECT item,n FROM inv WHERE uid=? AND n>0", (u["id"],))}
    return web.json_response({"balance": balance(u["id"]), "inv": inv, "tonAddress": TON_ADDRESS})

async def api_invoice(req):
    u, b = await user_of(req); n = int(b.get("amount", 0))
    if not 50 <= n <= 100000: return web.json_response({"error": "сумма от 50 до 100 000 ★"}, status=400)
    link = await bot.create_invoice_link(title="Пополнение ERMAK", description=f"{n} ★ на игровой баланс", payload=f"dep:{u['id']}:{secrets.token_hex(4)}",
                                         currency="XTR", prices=[LabeledPrice(label="★", amount=n)])
    return web.json_response({"link": link})

async def api_deposit_request(req):
    """Создать заявку на ручное пополнение TON или Telegram Gift. Баланс здесь не меняется."""
    u, b = await user_of(req)
    method = str(b.get("method", "")).lower()
    details = str(b.get("details", "")).strip()
    tx_ref = str(b.get("txRef", "")).strip()
    if method not in ("gift", "ton"):
        return web.json_response({"error": "неизвестный способ пополнения"}, status=400)
    if len(details) < 8 or len(details) > 1200:
        return web.json_response({"error": "добавь подробности заявки (8–1200 символов)"}, status=400)
    if method == "ton":
        if len(tx_ref) < 16 or len(tx_ref) > 160:
            return web.json_response({"error": "укажи хеш транзакции TON"}, status=400)
        tx_ref = tx_ref.lower()
    else:
        tx_ref = None
    try:
        cur = db.execute(
            "INSERT INTO deposit_requests(ts,uid,method,details,tx_ref) VALUES(?,?,?,?,?)",
            (int(time.time()), u["id"], method, details, tx_ref)
        )
    except sqlite3.IntegrityError:
        return web.json_response({"error": "заявка с таким хешем TON уже отправлена"}, status=409)
    rid = cur.lastrowid
    for admin_id in ADMINS:
        try:
            await bot.send_message(admin_id, f"Новая заявка ERMAK #{rid} ({method.upper()}) от ID {u['id']}\n{details}\nПроверить: /deposits")
        except Exception:
            logging.warning("Could not notify admin %s about deposit request %s", admin_id, rid)
    return web.json_response({"ok": True, "requestId": rid, "status": "pending"})

def pick(case):
    """Шанс предмета внутри яруса ∝ 1/цена (как в cases.js). Криптостойкий RNG на сервере."""
    r = secrets.randbelow(10**9) / 10**9
    for p, ids in case["t"]:
        its = [ITEMS[i] for i in ids]; sw = sum(1 / x["v"] for x in its)
        for x in its:
            r -= p * (1 / x["v"]) / sw
            if r <= 0: return x
    return its[-1]

async def api_case(req):
    u, b = await user_of(req); c = CASES.get(b.get("case"))
    if not c or c["price"] <= 0: return web.json_response({"error": "нет такого кейса"}, status=400)
    if not credit(u["id"], -c["price"], "case", f"case:{u['id']}:{secrets.token_hex(8)}"):  # CHECK(balance>=0) не даст уйти в минус
        return web.json_response({"error": "не хватает ★"}, status=402)
    prize = pick(c)
    db.execute("INSERT INTO inv(uid,item,n) VALUES(?,?,1) ON CONFLICT(uid,item) DO UPDATE SET n=n+1", (u["id"], prize["id"]))
    return web.json_response({"prize": prize["id"], "balance": balance(u["id"])})

async def api_sell(req):
    u, b = await user_of(req); it = ITEMS.get(b.get("item"))
    if not it: return web.json_response({"error": "?"}, status=400)
    cur = db.execute("UPDATE inv SET n=n-1 WHERE uid=? AND item=? AND n>0", (u["id"], it["id"]))
    if cur.rowcount != 1: return web.json_response({"error": "нет предмета"}, status=409)
    credit(u["id"], int(it["v"] * SELL), "sell", f"sell:{u['id']}:{secrets.token_hex(8)}")
    return web.json_response({"balance": balance(u["id"])})

# ---------- Stars ----------
@dp.pre_checkout_query()
async def pre(q: PreCheckoutQuery):
    parts = q.invoice_payload.split(":")
    valid = len(parts) == 3 and parts[0] == "dep" and parts[1].isdigit() and int(parts[1]) == q.from_user.id and q.currency == "XTR"
    await q.answer(ok=valid, error_message=None if valid else "Счёт недействителен. Создайте новый счёт в ERMAK.")

@dp.message(F.successful_payment)
async def paid(m: Message):
    p = m.successful_payment
    parts = p.invoice_payload.split(":")
    if len(parts) != 3 or parts[0] != "dep" or not parts[1].isdigit() or int(parts[1]) != m.from_user.id or p.currency != "XTR":
        logging.warning("Rejected mismatched Stars payment payload from user %s", m.from_user.id)
        return
    if credit(m.from_user.id, p.total_amount, "deposit_stars", "xtr:" + p.telegram_payment_charge_id):
        await m.answer(f"✅ Зачислено {p.total_amount} ★. Баланс: {balance(m.from_user.id)} ★")
    else:
        await m.answer("Этот платёж уже обработан. Если баланс не обновился, напишите администратору.")

@dp.message(Command("paysupport"))
async def paysupport(m: Message): await m.answer("Проблема с оплатой? Напишите администратору и укажите ID платежа из чата с ботом.")

# ---------- Ручная проверка заявок TON и Telegram Gifts ----------
# Автоматического TON watcher нет: ни один TON-перевод не зачисляется без решения администратора.

def is_admin(m: Message) -> bool:
    return m.from_user.id in ADMINS

@dp.message(Command("deposits"))
async def deposits(m: Message):
    if not is_admin(m): return
    rows = db.execute(
        "SELECT id,uid,method,details,ts FROM deposit_requests WHERE status='pending' ORDER BY id ASC LIMIT 30"
    ).fetchall()
    if not rows: return await m.answer("Ожидающих заявок нет.")
    out = ["Ожидающие пополнения ERMAK:"]
    for rid, uid, method, details, ts in rows:
        out.append(f"\n#{rid} · {method.upper()} · user {uid} · {time.strftime('%d.%m %H:%M', time.localtime(ts))}\n{details}")
    out.append("\nПодтвердить: /approve ID STARS\nОтклонить: /reject ID причина")
    await m.answer("\n".join(out))

@dp.message(Command("approve"))
async def approve_deposit(m: Message):
    if not is_admin(m): return
    try:
        _, rid_s, stars_s = m.text.split()
        rid, stars = int(rid_s), int(stars_s)
        if not (1 <= stars <= 1000000): raise ValueError()
    except Exception:
        return await m.answer("Формат: /approve ID STARS")
    try:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT uid,status FROM deposit_requests WHERE id=?", (rid,)).fetchone()
        if not row or row[1] != "pending":
            db.execute("ROLLBACK")
            return await m.answer("Заявка не найдена или уже обработана.")
        uid = row[0]
        ensure(uid)
        db.execute("INSERT INTO ledger(ts,uid,delta,kind,ref) VALUES(?,?,?,?,?)",
                   (int(time.time()), uid, stars, "deposit_manual_" + db.execute("SELECT method FROM deposit_requests WHERE id=?", (rid,)).fetchone()[0], f"deposit_request:{rid}"))
        db.execute("UPDATE users SET balance=balance+? WHERE id=?", (stars, uid))
        db.execute("UPDATE deposit_requests SET status='approved',credited_stars=?,reviewed_by=?,reviewed_at=? WHERE id=? AND status='pending'",
                   (stars, m.from_user.id, int(time.time()), rid))
        db.execute("COMMIT")
    except sqlite3.IntegrityError:
        db.execute("ROLLBACK")
        return await m.answer("Эта заявка уже была зачислена.")
    except Exception:
        db.execute("ROLLBACK")
        logging.exception("approve request failed")
        return await m.answer("Не удалось подтвердить заявку.")
    await m.answer(f"Заявка #{rid} подтверждена: +{stars} ★ пользователю {uid}. Баланс: {balance(uid)} ★")
    try: await bot.send_message(uid, f"✅ Пополнение подтверждено. Начислено {stars} ★. Баланс: {balance(uid)} ★")
    except Exception: pass

@dp.message(Command("reject"))
async def reject_deposit(m: Message):
    if not is_admin(m): return
    try:
        parts = m.text.split(maxsplit=2); rid = int(parts[1]); note = parts[2] if len(parts) > 2 else "Не подтверждено"
    except Exception:
        return await m.answer("Формат: /reject ID причина")
    cur = db.execute("UPDATE deposit_requests SET status='rejected',reviewed_by=?,reviewed_at=?,admin_note=? WHERE id=? AND status='pending'",
                     (m.from_user.id, int(time.time()), note[:500], rid))
    if cur.rowcount != 1: return await m.answer("Заявка не найдена или уже обработана.")
    uidrow = db.execute("SELECT uid FROM deposit_requests WHERE id=?", (rid,)).fetchone()
    await m.answer(f"Заявка #{rid} отклонена.")
    try: await bot.send_message(uidrow[0], f"Заявка на пополнение #{rid} отклонена. Причина: {note[:300]}")
    except Exception: pass

@dp.message(Command("balance"))
async def admin_balance(m: Message):
    if not is_admin(m): return
    try: uid = int(m.text.split()[1])
    except Exception: return await m.answer("Формат: /balance TELEGRAM_ID")
    await m.answer(f"Баланс пользователя {uid}: {balance(uid)} ★")

@dp.message(Command("history"))
async def admin_history(m: Message):
    if not is_admin(m): return
    try: uid = int(m.text.split()[1])
    except Exception: return await m.answer("Формат: /history TELEGRAM_ID")
    rows = db.execute("SELECT ts,delta,kind,ref FROM ledger WHERE uid=? ORDER BY id DESC LIMIT 20", (uid,)).fetchall()
    if not rows: return await m.answer("Операций нет.")
    await m.answer("История пользователя " + str(uid) + ":\n" + "\n".join(
        f"{time.strftime('%d.%m %H:%M', time.localtime(ts))}: {delta:+} ★ · {kind} · {ref}" for ts,delta,kind,ref in rows
    ))

@dp.message(Command("addstars"))
async def admin_addstars(m: Message):
    if not is_admin(m):
        return
    try:
        _, uid_s, stars_s = m.text.split()
        uid, stars = int(uid_s), int(stars_s)
        if stars == 0 or not (-1000000 <= stars <= 1000000):
            raise ValueError()
    except Exception:
        return await m.answer("Формат: /addstars TELEGRAM_ID STARS")
    ref = f"manual_add:{m.from_user.id}:{uid}:{stars}:{secrets.token_hex(4)}"
    if not credit(uid, stars, "manual_admin", ref):
        return await m.answer("Не удалось изменить баланс.")
    await m.answer(f"Начислено {stars:+} ★ пользователю {uid}. Баланс: {balance(uid)} ★")
    try:
        await bot.send_message(uid, f"На ваш баланс зачислено {stars:+} ★. Текущий баланс: {balance(uid)} ★")
    except Exception:
        pass

@dp.message(CommandStart())
async def start(m: Message):
    await m.answer("<b>ERMAK</b> — кейсы, апгрейд и подарки за ★", parse_mode="HTML", reply_markup=InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🎁 Открыть", web_app=WebAppInfo(url=WEBAPP_URL))]]))

async def main():
    logging.basicConfig(level=logging.INFO)
    app = web.Application(middlewares=[cors_middleware])
    app.add_routes([
        web.post("/api/me", api_me),
        web.post("/api/invoice", api_invoice),
        web.post("/api/deposit_request", api_deposit_request),
        web.post("/api/case", api_case),
        web.post("/api/sell", api_sell)
    ])
    runner = web.AppRunner(app); await runner.setup(); await web.TCPSite(runner, "0.0.0.0", int(os.environ.get("PORT", 8080))).start()
    await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(text="ERMAK", web_app=WebAppInfo(url=WEBAPP_URL)))
    await dp.start_polling(bot)

if __name__ == "__main__": asyncio.run(main())
