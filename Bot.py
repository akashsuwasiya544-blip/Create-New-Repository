import asyncio
import html
import io
import logging
import os
import json
import secrets
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import psycopg
from aiohttp import ClientSession, ClientTimeout, web
from psycopg import errors as pgerr
from psycopg.rows import dict_row

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BufferedInputFile, CallbackQuery, FSInputFile, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder
from dotenv import load_dotenv

try:
    import qrcode
except ImportError:  # QR na ho to bhi bot chalega
    qrcode = None

load_dotenv()

# ================= CONFIG: Render ke Environment Variables se aata hai =================
try:
    import settings as _S
except ImportError:
    _S = None


def cfg(name, default=""):
    v = os.getenv(name)  # Render env var ho to wo pehle
    if v not in (None, ""):
        return str(v).strip()
    return str(getattr(_S, name, default)).strip() if _S else str(default)


def _placeholder(v):
    return (not v) or v.startswith("yaha_")


BOT_TOKEN = cfg("BOT_TOKEN")
ADMIN_ID = int(cfg("ADMIN_ID", "0")) if cfg("ADMIN_ID", "0").lstrip("-").isdigit() else 0
BRAND = cfg("BRAND_NAME", "Premium Store")
UPI_ID = cfg("UPI_ID", "yourupi@bank")
UPI_NAME = cfg("UPI_NAME", "Your Name")
MIN_DEPOSIT = int(cfg("MIN_DEPOSIT", "50"))
MAX_DEPOSIT = int(cfg("MAX_DEPOSIT", "10000"))
BONUS_MIN = int(cfg("BONUS_MIN", "500"))          # itna ya zyada deposit pe bonus
BONUS_PERCENT = int(cfg("BONUS_PERCENT", "0"))    # 0 = bonus band
SUPPORT = cfg("SUPPORT_USERNAME", "@your_username")
DATABASE_URL = cfg("DATABASE_URL")                # Render Postgres ka Internal Database URL
DB_LIFETIME_DAYS = int(cfg("DB_LIFETIME_DAYS", "30"))  # free Postgres kitne din chalta hai
DASH_KEY = "" if _placeholder(cfg("DASH_KEY")) else cfg("DASH_KEY")  # private dashboard: /admin?key=DASH_KEY
QUICK_AMOUNTS = [50, 100, 200, 500, 1000]
LINE = "━━━━━━━━━━━━━━━━━━━"

logging.basicConfig(level=logging.INFO)

# ================= DATABASE (PostgreSQL) =================
class DB:
    """Chhota wrapper: ? placeholders, commit/rollback aur auto-reconnect."""

    def __init__(self, dsn):
        self.dsn = dsn
        self.conn = None
        self.in_tx = False
        self._connect()

    def _connect(self):
        self.conn = psycopg.connect(
            self.dsn,
            autocommit=True,          # transaction hum khud BEGIN/COMMIT se chalate hain
            row_factory=dict_row,
            connect_timeout=15,
            keepalives=1,
            keepalives_idle=30,
            keepalives_interval=10,
            keepalives_count=3,
        )
        self.in_tx = False

    def execute(self, sql, args=()):
        sql = sql.replace("?", "%s")
        is_write = sql.lstrip()[:6].upper() in ("INSERT", "UPDATE", "DELETE")
        for attempt in (1, 2):
            try:
                if is_write and not self.in_tx:
                    self.conn.execute("BEGIN")
                    self.in_tx = True
                return self.conn.execute(sql, args or None)
            except (psycopg.OperationalError, psycopg.InterfaceError):
                lost_tx = self.in_tx      # tx beech me toot gaya to retry nahi karenge
                self._connect()
                if lost_tx or attempt == 2:
                    raise
            except psycopg.Error:
                self.rollback()
                raise

    def commit(self):
        if self.in_tx:
            self.in_tx = False
            self.conn.execute("COMMIT")

    def rollback(self):
        if self.in_tx:
            self.in_tx = False
            try:
                self.conn.execute("ROLLBACK")
            except psycopg.Error:
                self._connect()


SCHEMA = [
    """CREATE TABLE IF NOT EXISTS users(
        id BIGINT PRIMARY KEY,
        username TEXT,
        balance BIGINT NOT NULL DEFAULT 0,
        banned INTEGER NOT NULL DEFAULT 0,
        joined TIMESTAMPTZ NOT NULL DEFAULT now())""",
    """CREATE TABLE IF NOT EXISTS categories(
        id SERIAL PRIMARY KEY,
        name TEXT UNIQUE NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS products(
        id SERIAL PRIMARY KEY,
        name TEXT NOT NULL,
        price INTEGER NOT NULL,
        kind TEXT NOT NULL,
        content TEXT NOT NULL,
        descr TEXT NOT NULL DEFAULT '',
        cat_id INTEGER,
        active INTEGER NOT NULL DEFAULT 1)""",
    """CREATE TABLE IF NOT EXISTS stock(
        id SERIAL PRIMARY KEY,
        product_id INTEGER NOT NULL,
        data TEXT NOT NULL,
        sold INTEGER NOT NULL DEFAULT 0,
        sold_to BIGINT)""",
    """CREATE TABLE IF NOT EXISTS deposits(
        id SERIAL PRIMARY KEY,
        user_id BIGINT NOT NULL,
        amount INTEGER NOT NULL,
        utr TEXT NOT NULL,
        shot TEXT,
        status TEXT NOT NULL DEFAULT 'pending',
        created TIMESTAMPTZ NOT NULL DEFAULT now())""",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_utr ON deposits(utr) WHERE status <> 'rejected'",
    """CREATE TABLE IF NOT EXISTS codes(
        code TEXT PRIMARY KEY,
        amount INTEGER NOT NULL,
        used INTEGER NOT NULL DEFAULT 0,
        used_by BIGINT,
        created TIMESTAMPTZ NOT NULL DEFAULT now())""",
    """CREATE TABLE IF NOT EXISTS purchases(
        id SERIAL PRIMARY KEY,
        user_id BIGINT NOT NULL,
        product_id INTEGER NOT NULL,
        price INTEGER NOT NULL,
        keydata TEXT,
        created TIMESTAMPTZ NOT NULL DEFAULT now())""",
    "CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)",
]

if _placeholder(DATABASE_URL):
    raise SystemExit("DATABASE_URL set nahi hai. Render -> Environment me DATABASE_URL daalo (Internal Database URL).")
db = DB(DATABASE_URL)
for _stmt in SCHEMA:
    db.execute(_stmt)
# database kab bana (expiry countdown ke liye); naye DB me apne aap naya date set hota hai
db.execute(
    "INSERT INTO meta(key,value) VALUES('db_created', ?) ON CONFLICT(key) DO NOTHING",
    (datetime.now(timezone.utc).isoformat(),),
)
db.commit()


# ================= HELPERS =================
def e(s):
    return html.escape(str(s))


def card(title, body=""):
    return f"💎 <b>{e(title)}</b>\n{LINE}\n{body}"


def q1(sql, args=()):
    r = db.execute(sql, args).fetchone()   # row dict hoti hai, isliye r[0] nahi chalta
    if not r:
        return 0
    v = next(iter(r.values()))
    return int(v) if v is not None else 0


def ensure_user(uid, username):
    db.execute(
        "INSERT INTO users(id, username) VALUES(?,?) "
        "ON CONFLICT(id) DO UPDATE SET username=excluded.username",
        (uid, username),
    )
    db.commit()


def get_balance(uid):
    return q1("SELECT balance FROM users WHERE id=?", (uid,))


def is_banned(uid):
    return bool(q1("SELECT banned FROM users WHERE id=?", (uid,)))


def stock_left(pid):
    return q1("SELECT COUNT(*) FROM stock WHERE product_id=? AND sold=0", (pid,))


def get_cat(name):
    db.execute("INSERT INTO categories(name) VALUES(?) ON CONFLICT(name) DO NOTHING", (name.strip(),))
    db.commit()
    return db.execute("SELECT id FROM categories WHERE name=?", (name.strip(),)).fetchone()["id"]


def bonus_for(amount):
    if BONUS_PERCENT > 0 and amount >= BONUS_MIN:
        return amount * BONUS_PERCENT // 100
    return 0


def make_code(amount):
    code = secrets.token_hex(4).upper()
    db.execute("INSERT INTO codes(code, amount) VALUES(?,?)", (code, amount))
    db.commit()
    return code


def redeem_code(uid, code):
    row = db.execute(
        "UPDATE codes SET used=1, used_by=? WHERE code=? AND used=0 RETURNING amount", (uid, code)
    ).fetchone()
    if not row:
        db.rollback()
        return None
    db.execute("UPDATE users SET balance = balance + ? WHERE id=?", (row["amount"], uid))
    db.commit()
    return row["amount"]


def buy_product(uid, pid):
    """Return (status, product, info). Sab kuch ek saath hota hai, double-buy nahi."""
    p = db.execute("SELECT * FROM products WHERE id=? AND active=1", (pid,)).fetchone()
    if not p:
        return "gone", None, None
    if p["kind"] == "keys" and stock_left(pid) == 0:
        return "nostock", p, None
    # neeche ke sab steps ek transaction me: ya to sab hote hain ya kuch nahi
    cur = db.execute(
        "UPDATE users SET balance = balance - ? WHERE id=? AND balance >= ?",
        (p["price"], uid, p["price"]),
    )
    if cur.rowcount == 0:
        db.rollback()
        return "nobalance", p, None
    key = stock_id = None
    if p["kind"] == "keys":
        s = db.execute(
            "UPDATE stock SET sold=1, sold_to=? WHERE id=("
            "SELECT id FROM stock WHERE product_id=? AND sold=0 ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED"
            ") RETURNING id, data",
            (uid, pid),
        ).fetchone()
        if not s:
            db.rollback()
            return "nostock", p, None
        stock_id, key = s["id"], s["data"]
    row = db.execute(
        "INSERT INTO purchases(user_id, product_id, price, keydata) VALUES(?,?,?,?) RETURNING id",
        (uid, pid, p["price"], key),
    ).fetchone()
    db.commit()
    return "ok", p, {"purchase_id": row["id"], "stock_id": stock_id, "key": key}


def undo_purchase(uid, price, info):
    db.execute("DELETE FROM purchases WHERE id=?", (info["purchase_id"],))
    if info["stock_id"]:
        db.execute("UPDATE stock SET sold=0, sold_to=NULL WHERE id=?", (info["stock_id"],))
    db.execute("UPDATE users SET balance = balance + ? WHERE id=?", (price, uid))
    db.commit()


async def deliver(bot: Bot, uid: int, p, key=None):
    cap = f"📦 <b>{e(p['name'])}</b>"
    if p["kind"] == "keys":
        await bot.send_message(uid, f"{cap}\n{LINE}\n🔑 <code>{e(key)}</code>", protect_content=True)
    elif p["kind"] == "text":
        await bot.send_message(uid, f"{cap}\n{LINE}\n{e(p['content'])}", protect_content=True)
    elif p["kind"] == "document":
        await bot.send_document(uid, p["content"], caption=cap, protect_content=True)
    elif p["kind"] == "video":
        await bot.send_video(uid, p["content"], caption=cap, protect_content=True)
    elif p["kind"] == "photo":
        await bot.send_photo(uid, p["content"], caption=cap, protect_content=True)


async def show(c: CallbackQuery, text, markup=None):
    """Message edit kare; agar photo wala message ho to delete karke naya bheje."""
    m = c.message
    try:
        if m.text is None:
            try:
                await m.delete()
            except Exception:
                pass
            await m.answer(text, reply_markup=markup)
        else:
            await m.edit_text(text, reply_markup=markup)
    except TelegramBadRequest as ex:
        if "not modified" not in str(ex):
            await m.answer(text, reply_markup=markup)


# ================= KEYBOARDS / TEXTS =================
def main_menu(uid):
    b = InlineKeyboardBuilder()
    b.button(text="🛍 Shop Products", callback_data="products")
    b.button(text="➕ Add Balance", callback_data="addbal")
    b.button(text="💰 Wallet", callback_data="wallet")
    b.button(text="📦 My Orders", callback_data="orders")
    b.button(text="🎟 Redeem Code", callback_data="redeem")
    b.button(text="🆘 Support", callback_data="support")
    rows = [1, 2, 2, 1]
    if uid == ADMIN_ID:
        b.button(text="🛠 Admin Panel", callback_data="adm:home")
        rows.append(1)
    b.adjust(*rows)
    return b.as_markup()


def back_menu(extra=None):
    b = InlineKeyboardBuilder()
    if extra:
        b.button(text=extra[0], callback_data=extra[1])
    b.button(text="⬅️ Menu", callback_data="menu")
    b.adjust(1)
    return b.as_markup()


def home_text(uid, name):
    orders = q1("SELECT COUNT(*) FROM purchases WHERE user_id=?", (uid,))
    return card(
        BRAND,
        f"👋 Hello, <b>{e(name)}</b>\n\n"
        f"💰 Balance: <b>₹{get_balance(uid)}</b>\n"
        f"📦 Orders: <b>{orders}</b>\n\n"
        "⚡ Instant Delivery  •  🔒 Secure  •  🕒 24/7",
    )


# ================= STATES =================
class Dep(StatesGroup):
    amount = State()
    utr = State()
    shot = State()


class Red(StatesGroup):
    code = State()


class AddP(StatesGroup):
    name = State()
    price = State()
    cat = State()
    descr = State()
    kind = State()
    content = State()


class StockAdd(StatesGroup):
    data = State()


class EditP(StatesGroup):
    price = State()


class Gen(StatesGroup):
    amount = State()


class Bcast(StatesGroup):
    text = State()


class BanMW(BaseMiddleware):
    async def __call__(self, handler, event, data):
        db.rollback()  # pichli update ka koi adhura transaction ho to saaf
        u = data.get("event_from_user")
        if u and u.id != ADMIN_ID and is_banned(u.id):
            if isinstance(event, CallbackQuery):
                await event.answer("🚫 Tumhara account band hai.", show_alert=True)
            elif isinstance(event, Message):
                await event.answer("🚫 Tumhara account band hai.")
            return
        return await handler(event, data)


cmd_r = Router()    # /start, /cancel hamesha state clear karte hain
admin_r = Router()
user_r = Router()
admin_r.message.filter(F.from_user.id == ADMIN_ID)
admin_r.callback_query.filter(F.from_user.id == ADMIN_ID)


# ================= COMMON =================
@cmd_r.message(CommandStart())
@cmd_r.message(Command("cancel"))
async def start(m: Message, state: FSMContext):
    await state.clear()
    ensure_user(m.from_user.id, m.from_user.username)
    await m.answer(home_text(m.from_user.id, m.from_user.first_name), reply_markup=main_menu(m.from_user.id))


@user_r.callback_query(F.data == "menu")
async def cb_menu(c: CallbackQuery, state: FSMContext):
    await state.clear()
    ensure_user(c.from_user.id, c.from_user.username)
    await show(c, home_text(c.from_user.id, c.from_user.first_name), main_menu(c.from_user.id))
    await c.answer()


@user_r.callback_query(F.data == "support")
async def cb_support(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await show(c, card("Support", f"Koi problem ho to yaha contact karo:\n👉 {e(SUPPORT)}\n\nOrder ya deposit ka issue ho to apna UTR saath bhejo."), back_menu())
    await c.answer()


# ================= WALLET / ORDERS =================
@user_r.callback_query(F.data == "wallet")
async def cb_wallet(c: CallbackQuery, state: FSMContext):
    await state.clear()
    uid = c.from_user.id
    spent = q1("SELECT SUM(price) FROM purchases WHERE user_id=?", (uid,))
    added = q1("SELECT SUM(amount) FROM deposits WHERE user_id=? AND status='approved'", (uid,))
    deps = db.execute("SELECT amount, status FROM deposits WHERE user_id=? ORDER BY id DESC LIMIT 5", (uid,)).fetchall()
    icon = {"approved": "✅", "pending": "⏳", "rejected": "❌"}
    t = (
        f"Balance: <b>₹{get_balance(uid)}</b>\n"
        f"Total added: ₹{added}  •  Total spent: ₹{spent}\n\n"
        "<b>Recent deposits</b>\n"
        + ("\n".join(f"{icon.get(x['status'], '•')} ₹{x['amount']} ({x['status']})" for x in deps) or "Abhi koi nahi")
    )
    await show(c, card("Wallet", t), back_menu(("➕ Add Balance", "addbal")))
    await c.answer()


@user_r.callback_query(F.data == "orders")
async def cb_orders(c: CallbackQuery, state: FSMContext):
    await state.clear()
    rows = db.execute(
        "SELECT pu.id, p.name, pu.price FROM purchases pu JOIN products p ON p.id=pu.product_id "
        "WHERE pu.user_id=? ORDER BY pu.id DESC LIMIT 10",
        (c.from_user.id,),
    ).fetchall()
    if not rows:
        await show(c, card("My Orders", "Abhi tak koi order nahi."), back_menu(("🛍 Shop", "products")))
        return await c.answer()
    b = InlineKeyboardBuilder()
    for r in rows:
        b.button(text=f"📥 {r['name']} • ₹{r['price']}", callback_data=f"ord:{r['id']}")
    b.button(text="⬅️ Menu", callback_data="menu")
    b.adjust(1)
    await show(c, card("My Orders", "Kisi par tap karo, wo dobara mil jayega:"), b.as_markup())
    await c.answer()


@user_r.callback_query(F.data.startswith("ord:"))
async def cb_order_again(c: CallbackQuery, bot: Bot):
    pu = db.execute("SELECT * FROM purchases WHERE id=? AND user_id=?", (int(c.data[4:]), c.from_user.id)).fetchone()
    if not pu:
        return await c.answer("Order nahi mila", show_alert=True)
    p = db.execute("SELECT * FROM products WHERE id=?", (pu["product_id"],)).fetchone()
    try:
        await deliver(bot, c.from_user.id, p, pu["keydata"])
        await c.answer("✅ Dobara bhej diya")
    except Exception as ex:
        logging.exception(ex)
        await c.answer("Bhejne me dikkat aayi, support se baat karo.", show_alert=True)


# ================= SHOP =================
@user_r.callback_query(F.data == "products")
async def cb_products(c: CallbackQuery, state: FSMContext):
    await state.clear()
    cats = db.execute(
        "SELECT c.id, c.name, COUNT(p.id) n FROM categories c "
        "JOIN products p ON p.cat_id=c.id AND p.active=1 GROUP BY c.id ORDER BY c.name"
    ).fetchall()
    if not cats:
        return await show_products(c, "all")
    b = InlineKeyboardBuilder()
    for r in cats:
        b.button(text=f"📂 {r['name']} ({r['n']})", callback_data=f"pl:{r['id']}")
    if q1("SELECT COUNT(*) FROM products WHERE active=1 AND cat_id IS NULL"):
        b.button(text="🗂 Other", callback_data="pl:u")
    b.button(text="📚 All Products", callback_data="pl:all")
    b.button(text="⬅️ Menu", callback_data="menu")
    b.adjust(1)
    await show(c, card("Categories", "Category chuno:"), b.as_markup())
    await c.answer()


async def show_products(c: CallbackQuery, cat):
    sql, args = "SELECT * FROM products WHERE active=1", ()
    if cat == "u":
        sql += " AND cat_id IS NULL"
    elif cat != "all":
        sql, args = sql + " AND cat_id=?", (int(cat),)
    rows = db.execute(sql + " ORDER BY id", args).fetchall()
    if not rows:
        await show(c, card("Shop", "Abhi koi product nahi hai."), back_menu())
        return await c.answer()
    b = InlineKeyboardBuilder()
    for r in rows:
        tag = ""
        if r["kind"] == "keys" and stock_left(r["id"]) == 0:
            tag = " • 🔴 Sold out"
        b.button(text=f"{r['name']} • ₹{r['price']}{tag}", callback_data=f"buy:{r['id']}")
    b.button(text="⬅️ Back", callback_data="products" if cat != "all" else "menu")
    b.adjust(1)
    await show(c, card("Shop", "Kharidne ke liye product chuno:"), b.as_markup())
    await c.answer()


@user_r.callback_query(F.data.startswith("pl:"))
async def cb_plist(c: CallbackQuery):
    await show_products(c, c.data[3:])


@user_r.callback_query(F.data.startswith("buy:"))
async def cb_buy(c: CallbackQuery):
    pid = int(c.data[4:])
    p = db.execute("SELECT * FROM products WHERE id=? AND active=1", (pid,)).fetchone()
    if not p:
        return await c.answer("Product nahi mila", show_alert=True)
    bal = get_balance(c.from_user.id)
    t = f"<b>{e(p['name'])}</b>\n"
    if p["descr"]:
        t += f"{e(p['descr'])}\n"
    t += f"\n💵 Price: <b>₹{p['price']}</b>\n"
    soldout = False
    if p["kind"] == "keys":
        left = stock_left(pid)
        soldout = left == 0
        t += f"📦 Stock: <b>{'🔴 Sold out' if soldout else str(left) + ' left'}</b>\n"
    t += f"💰 Tumhara balance: ₹{bal}\n\n⚠️ Digital product hai, kharidne ke baad refund nahi hota."
    b = InlineKeyboardBuilder()
    if soldout:
        pass
    elif bal >= p["price"]:
        b.button(text=f"✅ Buy Now • ₹{p['price']}", callback_data=f"buyok:{pid}")
    else:
        b.button(text=f"➕ Add Balance (₹{p['price'] - bal} aur chahiye)", callback_data="addbal")
    b
