"""ERMAK — сервер: баланс в звёздах, пополнение (Stars / TON / подарки), кейсы и вывод подарков.
Запуск: BOT_TOKEN=... WEBAPP_URL=https://... ADMIN_IDS=123,456 TON_ADDRESS=UQ... python server.py
Баланс хранится ТОЛЬКО здесь (SQLite). Клиент ничего не начисляет сам.
"""
import asyncio, hashlib, hmac, json, logging, os, secrets, sqlite3, time
from datetime import datetime, timezone
from urllib.parse import parse_qsl, urlsplit
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import (InlineKeyboardButton, InlineKeyboardMarkup, LabeledPrice,
                           MenuButtonWebApp, Message, PreCheckoutQuery, WebAppInfo)

TOKEN = os.environ["BOT_TOKEN"]
WEBAPP_URL = os.environ["WEBAPP_URL"]
_web_origin = urlsplit(WEBAPP_URL)
# Разрешённые origin для CORS: WEBAPP_ORIGIN может содержать несколько адресов через запятую.
ALLOWED_ORIGINS = {
    o.strip().rstrip("/")
    for o in os.environ.get("WEBAPP_ORIGIN", f"{_web_origin.scheme}://{_web_origin.netloc}").split(",")
    if o.strip()
}
ADMINS = {int(x) for x in os.environ.get("ADMIN_IDS", "").split(",") if x}
TON_ADDRESS = os.environ.get("TON_ADDRESS", "")
STARS_PER_TON = float(os.environ.get("STARS_PER_TON", "0"))
GIFT_RATE = float(os.environ.get("GIFT_RATE", "0.85"))
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("DB_PATH", os.path.join(BASE_DIR, "ermak.db"))
WITHDRAWALS_FILE = os.environ.get("WITHDRAWALS_FILE", os.path.join(BASE_DIR, "withdrawals.json"))

CATALOG = json.load(open(os.path.join(BASE_DIR, "catalog.json"), encoding="utf8"))
ITEMS = {i["id"]: i for i in CATALOG["items"]}
CASES = {c["id"]: c for c in CATALOG["cases"]}
SELL = 0.9

bot, dp = Bot(TOKEN), Dispatcher()
db = sqlite3.connect(DB_PATH, isolation_level=None, check_same_thread=False)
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
CREATE TABLE IF NOT EXISTS gift_withdrawals(
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 code TEXT UNIQUE NOT NULL,
 client_id TEXT UNIQUE,
 ts INTEGER NOT NULL,
 uid INTEGER NOT NULL,
 username TEXT NOT NULL,
 item_id TEXT NOT NULL,
 gift_name TEXT NOT NULL,
 gift_value INTEGER NOT NULL DEFAULT 0,
 recipient TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'В обработке'
);
""")


def ensure(uid, name=""):
    db.execute("INSERT OR IGNORE INTO users(id,name) VALUES(?,?)", (uid, name))


def balance(uid):
    ensure(uid)
    return db.execute("SELECT balance FROM users WHERE id=?", (uid,)).fetchone()[0]


def credit(uid, amount, kind, ref=None):
    """Атомарное изменение баланса. ref уникален: повторное начисление по тому же платежу невозможно."""
    ensure(uid)
    try:
        db.execute("BEGIN IMMEDIATE")
        db.execute("INSERT INTO ledger(ts,uid,delta,kind,ref) VALUES(?,?,?,?,?)", (int(time.time()), uid, amount, kind, ref))
        db.execute("UPDATE users SET balance=balance+? WHERE id=?", (amount, uid))
        db.execute("COMMIT")
        return True
    except sqlite3.IntegrityError:
        db.execute("ROLLBACK")
        return False


def check_init(init_data: str):
    if not init_data:
        return None
    d = dict(parse_qsl(init_data, keep_blank_values=True))
    h = d.pop("hash", "")
    if not h or "user" not in d:
        return None
    s = "\n".join(f"{k}={v}" for k, v in sorted(d.items()))
    key = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    if not hmac.compare_digest(hmac.new(key, s.encode(), hashlib.sha256).hexdigest(), h):
        return None
    if time.time() - int(d.get("auth_date", 0)) > 86400:
        return None
    try:
        return json.loads(d["user"])
    except Exception:
        return None


async def user_of(req):
    body = await req.json() if req.can_read_body else {}
    u = check_init(body.get("initData", ""))
    if not u:
        raise web.HTTPUnauthorized()
    ensure(u["id"], u.get("username") or "")
    return u, body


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
    parent = os.path.dirname(os.path.abspath(WITHDRAWALS_FILE))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(WITHDRAWALS_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def sync_withdrawal_to_json(record: dict) -> None:
    store = load_withdrawals()
    store[record["code"]] = record
    save_withdrawals(store)


def get_withdrawal_record(code: str) -> dict | None:
    clean = (code or "").strip().upper().lstrip("#")
    if not clean:
        return None
    store = load_withdrawals()
    if clean in store:
        return store[clean]
    row = db.execute(
        "SELECT code,uid,username,item_id,gift_name,gift_value,recipient,status,ts FROM gift_withdrawals WHERE code=?",
        (clean,),
    ).fetchone()
    if not row:
        return None
    rec = {
        "code": row[0],
        "user_id": row[1],
        "username": row[2],
        "item_id": row[3],
        "gift_name": row[4],
        "gift_value": row[5],
        "recipient": row[6],
        "status": row[7],
        "created_at": datetime.fromtimestamp(row[8], tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
    }
    store[clean] = rec
    save_withdrawals(store)
    return rec


def set_withdrawal_status(code: str, new_status: str) -> dict | None:
    clean = (code or "").strip().upper().lstrip("#")
    rec = get_withdrawal_record(clean)
    if not rec:
        return None
    rec["status"] = new_status
    db.execute("UPDATE gift_withdrawals SET status=? WHERE code=?", (new_status, clean))
    sync_withdrawal_to_json(rec)
    return rec


def create_or_get_withdrawal(
    uid: int,
    username: str,
    item_id: str,
    gift_name: str,
    gift_value: int,
    recipient: str,
    client_id: str | None = None,
) -> tuple[dict, bool]:
    clean_client_id = (client_id or "").strip()[:120] or None
    if clean_client_id:
        existing_row = db.execute(
            "SELECT code,uid,username,item_id,gift_name,gift_value,recipient,status,ts FROM gift_withdrawals WHERE client_id=?",
            (clean_client_id,),
        ).fetchone()
        if existing_row:
            rec = {
                "code": existing_row[0],
                "user_id": existing_row[1],
                "username": existing_row[2],
                "item_id": existing_row[3],
                "gift_name": existing_row[4],
                "gift_value": existing_row[5],
                "recipient": existing_row[6],
                "status": existing_row[7],
                "created_at": datetime.fromtimestamp(existing_row[8], tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
            }
            sync_withdrawal_to_json(rec)
            return rec, False

    ts_now = int(time.time())
    created_at = datetime.fromtimestamp(ts_now, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    while True:
        code = "EW-" + secrets.token_hex(4).upper()
        exists = db.execute("SELECT 1 FROM gift_withdrawals WHERE code=?", (code,)).fetchone()
        if not exists:
            break

    db.execute(
        """INSERT INTO gift_withdrawals(code,client_id,ts,uid,username,item_id,gift_name,gift_value,recipient,status)
           VALUES(?,?,?,?,?,?,?,?,?,?)""",
        (code, clean_client_id, ts_now, uid, username, item_id, gift_name, gift_value, recipient, "В обработке"),
    )
    rec = {
        "code": code,
        "user_id": int(uid),
        "username": username or f"ID {uid}",
        "item_id": item_id,
        "gift_name": gift_name,
        "gift_value": int(gift_value),
        "recipient": recipient,
        "status": "В обработке",
        "created_at": created_at,
    }
    sync_withdrawal_to_json(rec)
    return rec, True


@web.middleware
async def cors_middleware(request, handler):
    if request.method == "OPTIONS":
        response = web.Response(status=204)
    else:
        response = await handler(request)
    origin = request.headers.get("Origin", "")
    if origin in ALLOWED_ORIGINS:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Vary"] = "Origin"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type"
    return response


# ---------- API ----------
async def api_health(req):
    return web.json_response({"ok": True})


async def api_me(req):
    u, _ = await user_of(req)
    inv = {r[0]: r[1] for r in db.execute("SELECT item,n FROM inv WHERE uid=? AND n>0", (u["id"],))}
    return web.json_response({"balance": balance(u["id"]), "inv": inv, "tonAddress": TON_ADDRESS})


async def api_invoice(req):
    u, b = await user_of(req)
    n = int(b.get("amount", 0))
    if not 50 <= n <= 100000:
        return web.json_response({"error": "сумма от 50 до 100 000 ★"}, status=400)
    link = await bot.create_invoice_link(
        title="Пополнение ERMAK",
        description=f"{n} ★ на игровой баланс",
        payload=f"dep:{u['id']}:{secrets.token_hex(4)}",
        currency="XTR",
        prices=[LabeledPrice(label="★", amount=n)],
    )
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
            (int(time.time()), u["id"], method, details, tx_ref),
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


async def api_withdraw_gift(req):
    """Принять заявку на вывод подарка из Mini App, выдать код EW-... и уведомить админов."""
    u, b = await user_of(req)
    item_id = str(b.get("itemId") or b.get("item") or b.get("giftId") or "").strip()
    gift_name = str(b.get("giftName") or b.get("name") or b.get("title") or "").strip()
    recipient = str(b.get("recipient") or b.get("username") or "").strip()
    client_id = str(b.get("clientId") or "").strip() or None

    raw_val = b.get("giftValue", b.get("value", b.get("price", 0)))
    try:
        gift_value = max(0, int(raw_val))
    except Exception:
        gift_value = 0

    if item_id in ITEMS and not gift_name:
        gift_name = str(ITEMS[item_id].get("name") or item_id)
    if item_id in ITEMS and gift_value == 0:
        try:
            gift_value = int(ITEMS[item_id].get("v", 0))
        except Exception:
            gift_value = 0

    if not item_id and not gift_name:
        return web.json_response({"error": "выбери подарок для вывода"}, status=400)
    if not gift_name:
        gift_name = item_id
    if not item_id:
        item_id = gift_name

    if not recipient:
        tg_user = u.get("username")
        recipient = f"@{tg_user}" if tg_user else f"ID {u['id']}"
    elif not recipient.startswith("@") and not recipient.isdigit():
        recipient = "@" + recipient.lstrip("@")

    uname = f"@{u['username']}" if u.get("username") else f"ID {u['id']}"

    try:
        rec, is_new = create_or_get_withdrawal(
            uid=u["id"],
            username=uname,
            item_id=item_id[:120],
            gift_name=gift_name[:200],
            gift_value=gift_value,
            recipient=recipient[:120],
            client_id=client_id,
        )
    except Exception:
        logging.exception("Failed to create withdrawal for user %s", u["id"])
        return web.json_response({"error": "ошибка сохранения заявки на сервере"}, status=500)

    if is_new:
        text = (
            f"🎁 <b>ЗАЯВКА НА ВЫВОД #{rec['code']}</b>\n"
            f"👤 <b>Игрок:</b> {rec['username']} (<code>{rec['user_id']}</code>)\n"
            f"🎀 <b>Подарок:</b> {rec['gift_name']} (★ {rec['gift_value']})\n"
            f"📩 <b>Получатель:</b> {rec['recipient']}\n"
            f"🕒 <b>Время:</b> {rec['created_at']}\n"
            f"📌 <b>Статус:</b> {rec['status']}\n"
            f"🔎 Проверка: <code>/check {rec['code']}</code>"
        )
        for admin_id in ADMINS:
            try:
                await bot.send_message(admin_id, text, parse_mode="HTML")
            except Exception:
                logging.warning("Could not notify admin %s about withdrawal %s", admin_id, rec["code"])

    return web.json_response({
        "ok": True,
        "code": rec["code"],
        "withdrawalCode": rec["code"],
        "status": rec["status"],
        "recipient": rec["recipient"],
        "giftName": rec["gift_name"],
        "giftValue": rec["gift_value"],
    })


def pick(case):
    """Шанс предмета внутри яруса ∝ 1/цена (как в cases.js). Криптостойкий RNG на сервере."""
    r = secrets.randbelow(10**9) / 10**9
    for p, ids in case["t"]:
        its = [ITEMS[i] for i in ids]
        sw = sum(1 / x["v"] for x in its)
        for x in its:
            r -= p * (1 / x["v"]) / sw
            if r <= 0:
                return x
    return its[-1]


async def api_case(req):
    u, b = await user_of(req)
    c = CASES.get(b.get("case"))
    if not c or c["price"] <= 0:
        return web.json_response({"error": "нет такого кейса"}, status=400)
    if not credit(u["id"], -c["price"], "case", f"case:{u['id']}:{secrets.token_hex(8)}"):
        return web.json_response({"error": "не хватает ★"}, status=402)
    prize = pick(c)
    db.execute("INSERT INTO inv(uid,item,n) VALUES(?,?,1) ON CONFLICT(uid,item) DO UPDATE SET n=n+1", (u["id"], prize["id"]))
    return web.json_response({"prize": prize["id"], "balance": balance(u["id"])})


async def api_sell(req):
    u, b = await user_of(req)
    it = ITEMS.get(b.get("item"))
    if not it:
        return web.json_response({"error": "?"}, status=400)
    cur = db.execute("UPDATE inv SET n=n-1 WHERE uid=? AND item=? AND n>0", (u["id"], it["id"]))
    if cur.rowcount != 1:
        return web.json_response({"error": "нет предмета"}, status=409)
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
async def paysupport(m: Message):
    await m.answer("Проблема с оплатой? Напишите администратору и укажите ID платежа из чата с ботом.")


# ---------- Ручная проверка заявок TON и Telegram Gifts ----------
def is_admin(m: Message) -> bool:
    return bool(m.from_user and m.from_user.id in ADMINS)


@dp.message(Command("deposits"))
async def deposits(m: Message):
    if not is_admin(m):
        return
    rows = db.execute(
        "SELECT id,uid,method,details,ts FROM deposit_requests WHERE status='pending' ORDER BY id ASC LIMIT 30"
    ).fetchall()
    if not rows:
        return await m.answer("Ожидающих заявок нет.")
    out = ["Ожидающие пополнения ERMAK:"]
    for rid, uid, method, details, ts in rows:
        out.append(f"\n#{rid} · {method.upper()} · user {uid} · {time.strftime('%d.%m %H:%M', time.localtime(ts))}\n{details}")
    out.append("\nПодтвердить: /approve ID STARS\nОтклонить: /reject ID причина")
    await m.answer("\n".join(out))


@dp.message(Command("approve"))
async def approve_deposit(m: Message):
    if not is_admin(m):
        return
    try:
        _, rid_s, stars_s = m.text.split()
        rid, stars = int(rid_s), int(stars_s)
        if not (1 <= stars <= 1000000):
            raise ValueError()
    except Exception:
        return await m.answer("Формат: /approve ID STARS")
    try:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT uid,status,method FROM deposit_requests WHERE id=?", (rid,)).fetchone()
        if not row or row[1] != "pending":
            db.execute("ROLLBACK")
            return await m.answer("Заявка не найдена или уже обработана.")
        uid, method = row[0], row[2]
        ensure(uid)
        db.execute(
            "INSERT INTO ledger(ts,uid,delta,kind,ref) VALUES(?,?,?,?,?)",
            (int(time.time()), uid, stars, "deposit_manual_" + method, f"deposit_request:{rid}"),
        )
        db.execute("UPDATE users SET balance=balance+? WHERE id=?", (stars, uid))
        db.execute(
            "UPDATE deposit_requests SET status='approved',credited_stars=?,reviewed_by=?,reviewed_at=? WHERE id=? AND status='pending'",
            (stars, m.from_user.id, int(time.time()), rid),
        )
        db.execute("COMMIT")
    except sqlite3.IntegrityError:
        db.execute("ROLLBACK")
        return await m.answer("Эта заявка уже была зачислена.")
    except Exception:
        db.execute("ROLLBACK")
        logging.exception("approve request failed")
        return await m.answer("Не удалось подтвердить заявку.")
    await m.answer(f"Заявка #{rid} подтверждена: +{stars} ★ пользователю {uid}. Баланс: {balance(uid)} ★")
    try:
        await bot.send_message(uid, f"✅ Пополнение подтверждено. Начислено {stars} ★. Баланс: {balance(uid)} ★")
    except Exception:
        pass


@dp.message(Command("reject"))
async def reject_deposit(m: Message):
    if not is_admin(m):
        return
    try:
        parts = m.text.split(maxsplit=2)
        rid = int(parts[1])
        note = parts[2] if len(parts) > 2 else "Не подтверждено"
    except Exception:
        return await m.answer("Формат: /reject ID причина")
    cur = db.execute(
        "UPDATE deposit_requests SET status='rejected',reviewed_by=?,reviewed_at=?,admin_note=? WHERE id=? AND status='pending'",
        (m.from_user.id, int(time.time()), note[:500], rid),
    )
    if cur.rowcount != 1:
        return await m.answer("Заявка не найдена или уже обработана.")
    uidrow = db.execute("SELECT uid FROM deposit_requests WHERE id=?", (rid,)).fetchone()
    await m.answer(f"Заявка #{rid} отклонена.")
    try:
        await bot.send_message(uidrow[0], f"Заявка на пополнение #{rid} отклонена. Причина: {note[:300]}")
    except Exception:
        pass


# ---------- Проверка и управление заявками на вывод подарков ----------
@dp.message(Command("check"))
async def cmd_check(m: Message):
    if not is_admin(m):
        return
    parts = (m.text or "").strip().split(maxsplit=1)
    code = parts[1].strip().upper().lstrip("#") if len(parts) > 1 else ""
    if not code:
        return await m.answer("Укажи код заявки. Пример: <code>/check EW-1A2B3C4D</code>", parse_mode="HTML")
    rec = get_withdrawal_record(code)
    if not rec:
        return await m.answer(f"❌ Заявка <code>#{code}</code> не найдена.", parse_mode="HTML")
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
    rows = db.execute(
        "SELECT code,gift_name,recipient,status FROM gift_withdrawals ORDER BY id DESC LIMIT 10"
    ).fetchall()
    if rows:
        lines = ["📋 <b>Последние заявки на вывод:</b>"]
        for code, gift_name, recipient, status in rows:
            lines.append(f"• <code>#{code}</code> — {gift_name} → {recipient} [{status}]")
        return await m.answer("\n".join(lines), parse_mode="HTML")

    store = load_withdrawals()
    if not store:
        return await m.answer("Заявок на вывод пока нет.")
    items = list(store.values())[-10:]
    lines = ["📋 <b>Последние заявки на вывод:</b>"]
    for r in reversed(items):
        lines.append(f"• <code>#{r['code']}</code> — {r['gift_name']} → {r['recipient']} [{r['status']}]")
    await m.answer("\n".join(lines), parse_mode="HTML")


@dp.message(Command("done"))
async def cmd_done(m: Message):
    if not is_admin(m):
        return
    parts = (m.text or "").strip().split(maxsplit=1)
    code = parts[1].strip().upper().lstrip("#") if len(parts) > 1 else ""
    if not code:
        return await m.answer("Укажи код заявки. Пример: <code>/done EW-1A2B3C4D</code>", parse_mode="HTML")
    rec = set_withdrawal_status(code, "Выполнено")
    if not rec:
        return await m.answer(f"❌ Заявка <code>#{code}</code> не найдена.", parse_mode="HTML")
    await m.answer(f"✅ Заявка <code>#{rec['code']}</code> отмечена как <b>Выполнено</b>.", parse_mode="HTML")


@dp.message(Command("balance"))
async def admin_balance(m: Message):
    if not is_admin(m):
        return
    try:
        uid = int(m.text.split()[1])
    except Exception:
        return await m.answer("Формат: /balance TELEGRAM_ID")
    await m.answer(f"Баланс пользователя {uid}: {balance(uid)} ★")


@dp.message(Command("history"))
async def admin_history(m: Message):
    if not is_admin(m):
        return
    try:
        uid = int(m.text.split()[1])
    except Exception:
        return await m.answer("Формат: /history TELEGRAM_ID")
    rows = db.execute("SELECT ts,delta,kind,ref FROM ledger WHERE uid=? ORDER BY id DESC LIMIT 20", (uid,)).fetchall()
    if not rows:
        return await m.answer("Операций нет.")
    await m.answer("История пользователя " + str(uid) + ":\n" + "\n".join(
        f"{time.strftime('%d.%m %H:%M', time.localtime(ts))}: {delta:+} ★ · {kind} · {ref}" for ts, delta, kind, ref in rows
    ))


@dp.message(CommandStart())
async def start(m: Message):
    await m.answer(
        "<b>ERMAK</b> — кейсы, апгрейд и подарки за ★",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="🎁 Открыть", web_app=WebAppInfo(url=WEBAPP_URL))]]
        ),
    )


async def main():
    logging.basicConfig(level=logging.INFO)
    app = web.Application(middlewares=[cors_middleware])
    app.add_routes([
        web.get("/health", api_health),
        web.post("/api/me", api_me),
        web.post("/api/invoice", api_invoice),
        web.post("/api/deposit_request", api_deposit_request),
        web.post("/api/withdraw-gift", api_withdraw_gift),
        web.post("/api/case", api_case),
        web.post("/api/sell", api_sell),
    ])
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.environ.get("PORT", 8080))
    await web.TCPSite(runner, "0.0.0.0", port).start()
    logging.info("HTTP server listening on 0.0.0.0:%s", port)
    await bot.set_chat_menu_button(
        menu_button=MenuButtonWebApp(text="ERMAK", web_app=WebAppInfo(url=WEBAPP_URL))
    )
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
