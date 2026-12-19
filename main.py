import asyncio
import base64
import json
import os
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timezone

import aiohttp
from aiohttp import web
import numpy as np
import websockets
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
)

# ================== الإعدادات من البيئة ==================
WS_URL = os.getenv("WS_URL", "wss://demo-api-eu.po.market/socket.io/?EIO=4&transport=websocket")
ORIGIN = os.getenv("WS_ORIGIN", "https://pocketoption.com")
SYMBOL = os.getenv("SYMBOL", "EURUSD_otc")
DB_PATH = os.getenv("DB_PATH", "candles.db")

BOT_TOKEN = os.getenv(
    "BOT_TOKEN",
    "8604552604:AAFyLf32w3VtDrR4_ClGjZp68wwKCZYZDFo",
)
CHAT_ID = os.getenv("CHAT_ID", "8456056018")
PROXY_URL = os.getenv("PROXY_URL", "")
PORT = int(os.getenv("PORT", "8080"))

USER_AGENT = os.getenv(
    "WS_USER_AGENT",
    "Mozilla/5.0 (Linux; Android 14; Mobile) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Mobile Safari/537.36",
)

TIMEFRAME_SEC = int(os.getenv("TIMEFRAME_SEC", "60"))
LEAD_SECONDS = int(os.getenv("LEAD_SECONDS", "12"))
RSI_PERIOD = int(os.getenv("RSI_PERIOD", "14"))
RSI_OVERSOLD = float(os.getenv("RSI_OVERSOLD", "25"))
RSI_OVERBOUGHT = float(os.getenv("RSI_OVERBOUGHT", "75"))
BB_PERIOD = int(os.getenv("BB_PERIOD", "20"))
BB_STD = float(os.getenv("BB_STD", "2.0"))
HISTORY_OFFSETS = tuple(
    int(x) for x in os.getenv("HISTORY_OFFSETS", "0,200,400,600").split(",")
)

SESSION_FILE = os.getenv("SESSION_FILE", "session.txt")


def _read_session() -> str:
    env_val = os.getenv("SESSION", "").strip()
    if env_val:
        return env_val
    if os.path.exists(SESSION_FILE):
        try:
            with open(SESSION_FILE, "r", encoding="utf-8") as f:
                v = f.read().strip()
                if v:
                    return v
        except Exception:
            pass
    return "vtftn12e6f5f5008moitsd6skl"


def _write_session(new_session: str) -> None:
    try:
        with open(SESSION_FILE, "w", encoding="utf-8") as f:
            f.write(new_session.strip())
    except Exception as exc:
        print(f"[SESSION-WRITE-ERR] {exc}")


def build_auth_json() -> str:
    return json.dumps(
        [
            "auth",
            {
                "session": _read_session(),
                "isDemo": int(os.getenv("IS_DEMO", "1")),
                "uid": int(os.getenv("UID", "27658142")),
                "platform": 2,
                "isFastHistory": True,
                "isOptimized": True,
            },
        ],
        separators=(",", ":"),
    )


HEX_RE = re.compile(r"^[0-9a-fA-F]+$")
B64_RE = re.compile(r"^[A-Za-z0-9+/=]+$")


@dataclass
class Tick:
    symbol: str
    price: float
    ts: float


class CandleStore:
    def __init__(self, db_path: str = DB_PATH):
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS candles (
                symbol TEXT NOT NULL,
                bucket_ts INTEGER NOT NULL,
                open REAL NOT NULL,
                high REAL NOT NULL,
                low REAL NOT NULL,
                close REAL NOT NULL,
                ticks INTEGER NOT NULL,
                PRIMARY KEY (symbol, bucket_ts)
            )
            """
        )
        self.conn.commit()

    def save_candle(self, symbol, bucket_ts, open_p, high_p, low_p, close_p, ticks):
        self.conn.execute(
            """
            INSERT OR REPLACE INTO candles
            (symbol, bucket_ts, open, high, low, close, ticks)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (symbol, bucket_ts, open_p, high_p, low_p, close_p, ticks),
        )
        self.conn.commit()

    def save_history_candles(
        self, symbol, timestamps, opens, highs, lows, closes,
        replace_older_than_sec=120,
    ):
        saved = 0
        cutoff = int(time.time()) - replace_older_than_sec
        for ts, o, h, l, c in zip(timestamps, opens, highs, lows, closes):
            try:
                ts_val = float(ts)
                if ts_val > 1e12:
                    ts_val /= 1000.0
                bucket = int(ts_val)
                if bucket <= 0:
                    continue
                op = "INSERT OR REPLACE" if bucket < cutoff else "INSERT OR IGNORE"
                cur = self.conn.execute(
                    f"""{op} INTO candles
                    (symbol, bucket_ts, open, high, low, close, ticks)
                    VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (symbol, bucket, float(o), float(h), float(l), float(c), 0),
                )
                if cur.rowcount > 0:
                    saved += 1
            except Exception:
                continue
        self.conn.commit()
        return saved

    def save_history_ticks_as_candles(
        self, symbol, tick_pairs, period_sec=60, replace_older_than_sec=120,
    ):
        if not tick_pairs:
            return 0
        buckets = {}
        for pair in tick_pairs:
            try:
                if not isinstance(pair, (list, tuple)) or len(pair) < 2:
                    continue
                ts = float(pair[0])
                price = float(pair[1])
                if ts > 1e12:
                    ts /= 1000.0
                b = int(ts // period_sec) * period_sec
                if b not in buckets:
                    buckets[b] = {
                        "open": price, "high": price, "low": price,
                        "close": price, "ticks": 1,
                    }
                else:
                    buckets[b]["high"] = max(buckets[b]["high"], price)
                    buckets[b]["low"] = min(buckets[b]["low"], price)
                    buckets[b]["close"] = price
                    buckets[b]["ticks"] += 1
            except Exception:
                continue

        saved = 0
        cutoff = int(time.time()) - replace_older_than_sec
        for b, vals in buckets.items():
            try:
                op = "INSERT OR REPLACE" if b < cutoff else "INSERT OR IGNORE"
                cur = self.conn.execute(
                    f"""{op} INTO candles
                    (symbol, bucket_ts, open, high, low, close, ticks)
                    VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (
                        symbol, b, vals["open"], vals["high"],
                        vals["low"], vals["close"], vals["ticks"],
                    ),
                )
                if cur.rowcount > 0:
                    saved += 1
            except Exception:
                continue
        self.conn.commit()
        return saved

    def count_candles(self, symbol):
        row = self.conn.execute(
            "SELECT COUNT(*) FROM candles WHERE symbol = ?", (symbol,)
        ).fetchone()
        return int(row[0]) if row else 0

    def load_closes(self, symbol, limit=120):
        rows = self.conn.execute(
            """
            SELECT close FROM candles
            WHERE symbol = ?
            ORDER BY bucket_ts DESC
            LIMIT ?
            """,
            (symbol, limit),
        ).fetchall()
        if not rows:
            return np.array([], dtype=np.float64)
        arr = np.array([float(r[0]) for r in rows], dtype=np.float64)
        return arr[::-1]

    def load_last_candles(self, symbol, limit=5):
        return self.conn.execute(
            """
            SELECT bucket_ts, open, high, low, close, ticks
            FROM candles
            WHERE symbol = ?
            ORDER BY bucket_ts DESC
            LIMIT ?
            """,
            (symbol, limit),
        ).fetchall()


def compute_rsi_np(close, period=14):
    if close.size < period + 1:
        return 50.0
    deltas = np.diff(close)
    gains = np.maximum(deltas, 0.0)
    losses = np.maximum(-deltas, 0.0)
    alpha = 1.0 / period
    avg_gain = gains[0]
    avg_loss = losses[0]
    for g, l in zip(gains[1:], losses[1:]):
        avg_gain = alpha * g + (1.0 - alpha) * avg_gain
        avg_loss = alpha * l + (1.0 - alpha) * avg_loss
    if avg_loss == 0.0:
        return 100.0
    rs = avg_gain / avg_loss
    return float(100.0 - (100.0 / (1.0 + rs)))


def compute_bollinger_last_np(close, period=20, num_std=2.0):
    if close.size < period:
        return None
    window = close[-period:]
    mid = float(np.mean(window))
    std = float(np.std(window, ddof=0))
    return mid - num_std * std, mid, mid + num_std * std


def evaluate_signal_np(closes):
    bb = compute_bollinger_last_np(closes, BB_PERIOD, BB_STD)
    if bb is None or closes.size < max(RSI_PERIOD + 1, BB_PERIOD):
        return None, 50.0
    lower, _, upper = bb
    rsi_val = compute_rsi_np(closes, RSI_PERIOD)
    last_price = float(closes[-1])
    if rsi_val < RSI_OVERSOLD and last_price <= lower:
        return "CALL", rsi_val
    if rsi_val > RSI_OVERBOUGHT and last_price >= upper:
        return "PUT", rsi_val
    return None, rsi_val


def _norm_sym(sym):
    return sym.replace("/", "").replace("_", "").replace("#", "").lower()


def _normalize_ts(ts_val):
    return ts_val / 1000.0 if ts_val > 1e12 else ts_val


def _try_decode_encoded_text(token):
    s = token.strip().strip('"').strip("'")
    if len(s) >= 8 and len(s) % 2 == 0 and HEX_RE.match(s):
        try:
            return json.loads(bytes.fromhex(s).decode("utf-8", errors="strict"))
        except Exception:
            pass
    if len(s) >= 8 and B64_RE.match(s):
        padded = s + "=" * ((4 - len(s) % 4) % 4)
        try:
            return json.loads(
                base64.b64decode(padded, validate=False).decode("utf-8", errors="strict")
            )
        except Exception:
            pass
    return None


def extract_json_from_frame(raw_msg):
    text = raw_msg.strip()
    if not text:
        return None
    enc = _try_decode_encoded_text(text)
    if enc is not None:
        return enc
    if text[0] in "{[":
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass
    cleaned = "".join(ch for ch in text if ch.isprintable())
    s = cleaned.find("[")
    e = cleaned.rfind("]")
    if s != -1 and e > s:
        try:
            return json.loads(cleaned[s:e + 1])
        except json.JSONDecodeError:
            pass
    s = cleaned.find("{")
    e = cleaned.rfind("}")
    if s != -1 and e > s:
        try:
            return json.loads(cleaned[s:e + 1])
        except json.JSONDecodeError:
            pass
    return None


def _extract_tick_from_item(item, target_norm, target_symbol):
    if isinstance(item, dict):
        sym = item.get("symbol") or item.get("asset") or item.get("pair")
        price = item.get("price") or item.get("close") or item.get("quote") or item.get("rate")
        ts = item.get("ts") or item.get("timestamp") or item.get("time")
        if isinstance(sym, str) and isinstance(price, (int, float)):
            if _norm_sym(sym) == target_norm:
                ts_val = float(ts) if isinstance(ts, (int, float)) else datetime.now(timezone.utc).timestamp()
                return Tick(target_symbol, float(price), _normalize_ts(ts_val))
        return None
    if isinstance(item, (list, tuple)) and len(item) >= 3:
        sym, ts, price = item[0], item[1], item[2]
        if isinstance(sym, str) and isinstance(ts, (int, float)) and isinstance(price, (int, float)):
            if _norm_sym(sym) == target_norm:
                return Tick(target_symbol, float(price), _normalize_ts(float(ts)))
    return None


def parse_price_payload(raw_msg, target_symbol):
    data = extract_json_from_frame(raw_msg)
    if data is None:
        return None
    target_norm = _norm_sym(target_symbol)
    direct = _extract_tick_from_item(data, target_norm, target_symbol)
    if direct:
        return direct
    if isinstance(data, list):
        if len(data) >= 2 and isinstance(data[0], str) and data[0] in (
            "updateStream", "updateHistory", "updateHistoryNewFast"
        ):
            inner = data[1]
            if isinstance(inner, list):
                for it in inner:
                    t = _extract_tick_from_item(it, target_norm, target_symbol)
                    if t:
                        return t
            return None
        for it in data:
            t = _extract_tick_from_item(it, target_norm, target_symbol)
            if t:
                return t
            if isinstance(it, list):
                for sub in it:
                    t = _extract_tick_from_item(sub, target_norm, target_symbol)
                    if t:
                        return t
    return None


def parse_binary_update_stream(payload, target_symbol):
    if not payload:
        return None
    try:
        text = payload.decode("utf-8", errors="ignore")
    except Exception:
        text = ""
    if text:
        t = parse_price_payload(text, target_symbol)
        if t:
            return t
    try:
        pattern = re.compile(
            rb'\[\s*"([^"]+)"\s*,\s*(\d+(?:\.\d+)?)\s*,\s*(\d+(?:\.\d+)?)\s*\]'
        )
        target_norm = _norm_sym(target_symbol)
        for m in pattern.finditer(payload):
            sym = m.group(1).decode("utf-8", errors="ignore")
            if _norm_sym(sym) == target_norm:
                return Tick(target_symbol, float(m.group(3)), _normalize_ts(float(m.group(2))))
    except Exception:
        pass
    return None


def parse_history_payload(payload, target_symbol):
    try:
        text = payload.decode("utf-8", errors="ignore")
    except Exception:
        text = ""
    data = extract_json_from_frame(text) if text else None
    if data is None:
        try:
            data = json.loads(payload.decode("utf-8"))
        except Exception:
            return None
    if not isinstance(data, dict):
        return None
    asset = data.get("asset") or data.get("symbol")
    if asset and _norm_sym(str(asset)) != _norm_sym(target_symbol):
        return None
    if isinstance(data.get("data"), list):
        ts_list, o_list, h_list, l_list, c_list = [], [], [], [], []
        for c in data["data"]:
            try:
                if isinstance(c, dict) and all(
                    c.get(k) is not None for k in ("time", "open", "high", "low", "close")
                ):
                    ts_list.append(float(c["time"]))
                    o_list.append(float(c["open"]))
                    h_list.append(float(c["high"]))
                    l_list.append(float(c["low"]))
                    c_list.append(float(c["close"]))
            except Exception:
                continue
        if ts_list:
            return {
                "type": "candles", "timestamps": ts_list,
                "open": o_list, "high": h_list, "low": l_list, "close": c_list,
            }
    if isinstance(data.get("history"), list):
        return {"type": "ticks", "pairs": data["history"]}
    return None


def build_ws_headers():
    return {"Origin": ORIGIN, "User-Agent": USER_AGENT}


def parse_json_compact(raw_val, label):
    try:
        parsed = json.loads(raw_val)
    except json.JSONDecodeError as exc:
        print(f"[{label}-ERR] {exc}")
        return None
    return json.dumps(parsed, separators=(",", ":"))


class FatalAuthError(Exception):
    pass


class StaleStreamError(Exception):
    pass


# ================== حالة النظام ==================
class EngineState:
    def __init__(self):
        self.signals_enabled = True
        self.last_tick = None
        self.last_rsi = 50.0
        self.last_bb = None
        self.total_ticks = 0
        self.connected = False


STATE = EngineState()


# ================== Telegram UI ==================
def build_signal_keyboard(symbol, side):
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ ادخلت الصفقة", callback_data=f"entry|{symbol}|{side}"),
                InlineKeyboardButton("❌ تجاهلت", callback_data=f"skip|{symbol}|{side}"),
            ],
            [
                InlineKeyboardButton("📊 حالة النظام", callback_data="status"),
                InlineKeyboardButton("📈 آخر 5 شموع", callback_data=f"last5|{symbol}"),
            ],
            [
                InlineKeyboardButton(
                    "⏹ إيقاف الإشارات" if STATE.signals_enabled else "▶️ تشغيل الإشارات",
                    callback_data="toggle_signals",
                ),
            ],
        ]
    )


def build_main_keyboard():
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("📊 حالة النظام", callback_data="status"),
                InlineKeyboardButton("📈 آخر 5 شموع", callback_data=f"last5|{SYMBOL}"),
            ],
            [
                InlineKeyboardButton("🔔 اختبار", callback_data="test"),
                InlineKeyboardButton(
                    "⏹ إيقاف الإشارات" if STATE.signals_enabled else "▶️ تشغيل الإشارات",
                    callback_data="toggle_signals",
                ),
            ],
        ]
    )


def status_text():
    last = STATE.last_tick
    last_price = f"{last.price:.5f}" if last else "—"
    last_ts = (
        datetime.fromtimestamp(last.ts, tz=timezone.utc).strftime("%H:%M:%S UTC")
        if last else "—"
    )
    bb = STATE.last_bb
    bb_str = f"({bb[0]:.5f} / {bb[1]:.5f} / {bb[2]:.5f})" if bb else "—"
    db_total = CandleStore().count_candles(SYMBOL)
    return (
        f"📊 *حالة النظام*\n"
        f"الحالة: {'🟢 متصل' if STATE.connected else '🔴 غير متصل'}\n"
        f"الإشارات: {'🟢 مفعلة' if STATE.signals_enabled else '🔴 متوقفة'}\n"
        f"آخر سعر: `{last_price}`\n"
        f"آخر وقت: `{last_ts}`\n"
        f"RSI: `{STATE.last_rsi:.1f}`\n"
        f"BB: `{bb_str}`\n"
        f"تكات: `{STATE.total_ticks}`\n"
        f"شموع محفوظة: `{db_total}`"
    )


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🤖 *بوت إشارات Pocket Option*\n\n"
        f"الرمز: `{SYMBOL}`\n"
        f"الإطار: `{TIMEFRAME_SEC}s`\n"
        f"RSI: `{RSI_PERIOD}` ({RSI_OVERSOLD}/{RSI_OVERBOUGHT})\n"
        f"BB: `{BB_PERIOD}` ({BB_STD}σ)\n\n"
        "استخدم الأزرار أدناه:",
        parse_mode="Markdown",
        reply_markup=build_main_keyboard(),
    )


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        status_text(), parse_mode="Markdown", reply_markup=build_main_keyboard()
    )


async def cmd_update_session(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if str(update.effective_chat.id) != CHAT_ID:
        return
    if not context.args:
        await update.message.reply_text("الاستخدام: `/update_session <new_session>`", parse_mode="Markdown")
        return
    new_session = context.args[0].strip()
    if len(new_session) < 10:
        await update.message.reply_text("⚠️ session قصير جداً.")
        return
    _write_session(new_session)
    await update.message.reply_text(
        "✅ تم حفظ الجلسة الجديدة.\nأعد تشغيل السكربت أو انتظر إعادة الاتصال التلقائية.",
    )


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data or ""

    if data == "status":
        await query.edit_message_text(
            status_text(), parse_mode="Markdown", reply_markup=build_main_keyboard()
        )
    elif data == "test":
        await query.message.reply_text("🔔 اختبار ناجح! البوت يعمل.")
    elif data == "toggle_signals":
        STATE.signals_enabled = not STATE.signals_enabled
        await query.edit_message_text(
            status_text(), parse_mode="Markdown", reply_markup=build_main_keyboard()
        )
    elif data.startswith("last5|"):
        _, symbol = data.split("|", 1)
        rows = CandleStore().load_last_candles(symbol, 5)
        if not rows:
            await query.message.reply_text("لا توجد شموع.")
            return
        lines = [f"📈 *آخر 5 شموع لـ {symbol}:*"]
        for r in rows:
            ts, o, h, l, c, t = r
            dt = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%H:%M:%S")
            lines.append(f"`{dt}` O:{o:.5f} H:{h:.5f} L:{l:.5f} C:{c:.5f} ({t})")
        await query.message.reply_text("\n".join(lines), parse_mode="Markdown")
    elif data.startswith("entry|") or data.startswith("skip|"):
        parts = data.split("|")
        action, symbol, side = parts[0], parts[1], parts[2]
        await query.edit_message_text(
            f"{query.message.text}\n\n"
            f"{'✅ تم تسجيل الدخول' if action == 'entry' else '❌ تم تجاهل الإشارة'}",
            reply_markup=None,
        )


async def tg_send_text(app, chat_id, text, reply_markup=None):
    if not app or not chat_id:
        print(f"[TG-DRY SEND] {text}")
        return 1
    msg = await app.bot.send_message(
        chat_id=chat_id, text=text, parse_mode="Markdown",
        disable_web_page_preview=True, reply_markup=reply_markup,
    )
    return msg.message_id


async def tg_edit_text(app, chat_id, message_id, text):
    if not app or not chat_id or message_id is None:
        print(f"[TG-DRY EDIT #{message_id}] {text}")
        return
    try:
        await app.bot.edit_message_text(
            chat_id=chat_id, message_id=message_id, text=text,
            parse_mode="Markdown", disable_web_page_preview=True,
        )
    except Exception as exc:
        print(f"[TG-ERR edit] {exc}")


# ================== المحرك ==================
async def run_signal_engine(ws_url, symbol, app, chat_id):
    store = CandleStore()
    additional_headers = build_ws_headers()

    st = {
        "current_bucket": None, "open": 0.0, "high": 0.0, "low": 0.0,
        "close": 0.0, "ticks": 0, "pending_bucket": None,
        "pending_msg_id": None, "pending_side": None, "pre_alert_sent": False,
    }

    change_symbol_msg = json.dumps(
        ["changeSymbol", {"asset": symbol, "period": TIMEFRAME_SEC}],
        separators=(",", ":"),
    )
    subscribe_msg = json.dumps(["subscribeSymbol", symbol], separators=(",", ":"))

    backoff = 2
    history_loaded = False

    while True:
        try:
            auth_payload = parse_json_compact(build_auth_json(), "AUTH")
            async with websockets.connect(
                ws_url,
                additional_headers=additional_headers,
                ping_interval=None,
                ping_timeout=None,
                max_size=None,
            ) as ws:
                backoff = 2
                printed = 0
                total_ticks = 0
                auth_sent = False
                subscribed = False
                history_requested = False
                awaiting_update_stream = False
                awaiting_update_assets = False
                awaiting_history = False
                last_tick_mono = time.monotonic()
                last_status_mono = time.monotonic()
                last_resub_mono = 0.0
                stale_warned = False
                STATE.connected = True
                print("[WS] Connected")

                while True:
                    now = time.monotonic()
                    if subscribed and (now - last_tick_mono) >= 20:
                        if not stale_warned:
                            print("[WATCHDOG] No ticks for 20s; resubscribing")
                            stale_warned = True
                        if (now - last_resub_mono) >= 10:
                            try:
                                await ws.send(f"42{change_symbol_msg}")
                                await ws.send(f"42{subscribe_msg}")
                            except Exception:
                                pass
                            last_resub_mono = now
                        if (now - last_tick_mono) >= 40:
                            raise StaleStreamError("No ticks for 40s")
                    if (now - last_status_mono) >= 15 and subscribed:
                        print(
                            f"[STATUS] ticks={total_ticks} silence="
                            f"{int(now-last_tick_mono)}s db={store.count_candles(symbol)}"
                        )
                        last_status_mono = now

                    try:
                        raw_msg = await asyncio.wait_for(ws.recv(), timeout=5.0)
                    except asyncio.TimeoutError:
                        continue
                    except websockets.ConnectionClosed as cc:
                        print(f"[WS] Closed code={cc.code}")
                        raise

                    # ===== نصوص =====
                    if isinstance(raw_msg, str):
                        if printed < 6:
                            print(f"[RAW #{printed+1}] {raw_msg[:300]}")
                            printed += 1

                        if raw_msg == "2":
                            await ws.send("3")
                            continue
                        if raw_msg.startswith("0"):
                            await ws.send("40")
                            continue
                        if raw_msg.startswith("40"):
                            if auth_payload and not auth_sent:
                                await ws.send(f"42{auth_payload}")
                                auth_sent = True
                                print("[WS] Sent auth")
                            continue
                        if raw_msg.startswith('42["ps"'):
                            await ws.send('43["ps"]')
                            continue

                        if (
                            raw_msg.startswith('42["successauth"')
                            or raw_msg.startswith('451-["successauth"')
                        ):
                            print("[WS] ✅ successauth")
                            if auth_sent and not subscribed:
                                await asyncio.sleep(0.2)
                                await ws.send(f"42{change_symbol_msg}")
                                await asyncio.sleep(0.1)
                                await ws.send(f"42{subscribe_msg}")
                                print(f"[WS] Subscribed -> {symbol}")
                                subscribed = True
                                last_tick_mono = time.monotonic()
                                last_status_mono = time.monotonic()
                                if not history_requested:
                                    history_requested = True
                                    now_ts = int(time.time())
                                    for offset in HISTORY_OFFSETS:
                                        req = json.dumps(
                                            ["loadHistoryPeriod", {
                                                "asset": symbol,
                                                "period": TIMEFRAME_SEC,
                                                "time": now_ts,
                                                "offset": offset,
                                            }],
                                            separators=(",", ":"),
                                        )
                                        await asyncio.sleep(0.15)
                                        await ws.send(f"42{req}")
                                        print(f"[WS] loadHistoryPeriod offset={offset}")
                                    awaiting_history = True
                            continue

                        if raw_msg.startswith("41"):
                            print("[WS] ❌ 41 disconnect")
                            if app and chat_id:
                                await tg_send_text(
                                    app, chat_id,
                                    "⚠️ *انتهت صلاحية الجلسة (41)*\n"
                                    "استخرج SSID جديداً وأرسله للأمر:\n"
                                    "`/update_session <new_session>`",
                                )
                            raise FatalAuthError("41")

                        if raw_msg.startswith('451-["updateStream"'):
                            awaiting_update_stream = True
                            awaiting_update_assets = False
                            continue
                        if raw_msg.startswith('451-["updateAssets"'):
                            awaiting_update_assets = True
                            awaiting_update_stream = False
                            continue
                        if (
                            raw_msg.startswith('451-["loadHistoryPeriod')
                            or raw_msg.startswith('451-["updateHistory')
                        ):
                            awaiting_history = True
                            awaiting_update_stream = False
                            awaiting_update_assets = False
                            continue

                        tick = parse_price_payload(raw_msg, symbol)
                        if not tick:
                            continue

                    # ===== باينري =====
                    else:
                        parsed_hist = None
                        if awaiting_history or len(raw_msg) > 500:
                            try:
                                peek = raw_msg.decode("utf-8", errors="ignore")
                            except Exception:
                                peek = ""
                            if '"history"' in peek or '"data"' in peek:
                                parsed_hist = parse_history_payload(raw_msg, symbol)

                        if awaiting_history:
                            awaiting_history = False
                            if parsed_hist is None:
                                parsed_hist = parse_history_payload(raw_msg, symbol)
                            if parsed_hist:
                                if parsed_hist["type"] == "candles":
                                    saved = store.save_history_candles(
                                        symbol, parsed_hist["timestamps"],
                                        parsed_hist["open"], parsed_hist["high"],
                                        parsed_hist["low"], parsed_hist["close"],
                                    )
                                    print(
                                        f"[HISTORY] candles recv={len(parsed_hist['timestamps'])} "
                                        f"saved={saved}"
                                    )
                                else:
                                    saved = store.save_history_ticks_as_candles(
                                        symbol, parsed_hist["pairs"], TIMEFRAME_SEC
                                    )
                                    print(
                                        f"[HISTORY] ticks recv={len(parsed_hist['pairs'])} "
                                        f"saved={saved}"
                                    )
                                if not history_loaded:
                                    history_loaded = True
                                    closes_after = store.load_closes(symbol, 200)
                                    if closes_after.size >= 30:
                                        STATE.last_rsi = compute_rsi_np(closes_after)
                                        STATE.last_bb = compute_bollinger_last_np(closes_after)
                            continue

                        if awaiting_update_stream:
                            awaiting_update_stream = False
                            tick = parse_binary_update_stream(raw_msg, symbol)
                            if not tick:
                                continue
                        elif awaiting_update_assets:
                            awaiting_update_assets = False
                            continue
                        else:
                            if parsed_hist:
                                continue
                            tick = parse_binary_update_stream(raw_msg, symbol)
                            if not tick:
                                continue

                    # ===== tick =====
                    total_ticks += 1
                    STATE.total_ticks = total_ticks
                    STATE.last_tick = tick
                    last_tick_mono = time.monotonic()
                    stale_warned = False

                    if total_ticks <= 5 or total_ticks % 10 == 0:
                        print(
                            f"[TICK #{total_ticks}] {tick.symbol} {tick.price} "
                            f"(ts={datetime.fromtimestamp(tick.ts, tz=timezone.utc).strftime('%H:%M:%S')})"
                        )

                    bucket = int(tick.ts // TIMEFRAME_SEC) * TIMEFRAME_SEC
                    remaining = (bucket + TIMEFRAME_SEC) - tick.ts

                    if st["current_bucket"] is None:
                        st["current_bucket"] = bucket
                        st["open"] = st["high"] = st["low"] = st["close"] = tick.price
                        st["ticks"] = 1
                    elif bucket == st["current_bucket"]:
                        st["high"] = max(st["high"], tick.price)
                        st["low"] = min(st["low"], tick.price)
                        st["close"] = tick.price
                        st["ticks"] += 1
                    else:
                        store.save_candle(
                            symbol, st["current_bucket"], st["open"],
                            st["high"], st["low"], st["close"], st["ticks"],
                        )
                        closed = store.load_closes(symbol, 120)
                        final_side, rsi_val = evaluate_signal_np(closed)
                        STATE.last_rsi = rsi_val

                        if st["pending_bucket"] == st["current_bucket"] and st["pre_alert_sent"]:
                            entry_time = datetime.fromtimestamp(
                                bucket, tz=timezone.utc
                            ).strftime("%H:%M:%S UTC")
                            if final_side == st["pending_side"] and final_side:
                                await tg_edit_text(
                                    app, chat_id, st["pending_msg_id"],
                                    f"✅ *ادخل الآن* | {symbol}\n"
                                    f"الاتجاه: *{final_side}*\n"
                                    f"وقت الدخول: `{entry_time}`\n"
                                    f"RSI: `{rsi_val:.1f}` | Close: `{st['close']}`",
                                )
                            else:
                                await tg_edit_text(
                                    app, chat_id, st["pending_msg_id"],
                                    f"⚠️ *ملغاة* | {symbol}\n"
                                    f"RSI: `{rsi_val:.1f}` | Close: `{st['close']}`",
                                )

                        st["pending_bucket"] = None
                        st["pending_msg_id"] = None
                        st["pending_side"] = None
                        st["pre_alert_sent"] = False
                        st["current_bucket"] = bucket
                        st["open"] = st["high"] = st["low"] = st["close"] = tick.price
                        st["ticks"] = 1

                    if remaining <= LEAD_SECONDS and not st["pre_alert_sent"] and STATE.signals_enabled:
                        closed_hist = store.load_closes(symbol, 120)
                        combined = np.append(closed_hist, float(st["close"]))
                        side, rsi_val = evaluate_signal_np(combined)
                        if side:
                            next_start = datetime.fromtimestamp(
                                bucket + TIMEFRAME_SEC, tz=timezone.utc
                            ).strftime("%H:%M:%S UTC")
                            text = (
                                f"🎯 *إشارة {side}* | {symbol}\n"
                                f"الاتجاه المتوقع: *{side}*\n"
                                f"المتبقي للإغلاق: `{max(1, int(remaining))}s`\n"
                                f"دخول بداية شمعة: `{next_start}`\n"
                                f"RSI: `{rsi_val:.1f}` | Close: `{st['close']}`"
                            )
                            msg_id = await tg_send_text(
                                app, chat_id, text,
                                reply_markup=build_signal_keyboard(symbol, side),
                            )
                            st["pending_bucket"] = bucket
                            st["pending_msg_id"] = msg_id
                            st["pending_side"] = side
                            st["pre_alert_sent"] = True

        except FatalAuthError:
            STATE.connected = False
            print("[FATAL] 41; waiting 30s before retry...")
            await asyncio.sleep(30)
            continue
        except StaleStreamError as stale:
            STATE.connected = False
            print(f"[RECONNECT-STALE] {stale} -> {backoff}s")
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60)
        except Exception as exc:
            STATE.connected = False
            print(f"[RECONNECT] {exc} -> {backoff}s")
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60)


# ================== Dummy HTTP Server ==================
async def _handle_health(request):
    return web.json_response(
        {
            "status": "ok",
            "connected": STATE.connected,
            "ticks": STATE.total_ticks,
            "rsi": round(STATE.last_rsi, 2),
            "symbol": SYMBOL,
        }
    )


async def start_dummy_http():
    app = web.Application()
    app.router.add_get("/", _handle_health)
    app.router.add_get("/health", _handle_health)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    print(f"[HTTP] Dummy server listening on port {PORT}")


# ================== بناء تطبيق Telegram ==================
def build_telegram_app():
    builder = (
        Application.builder()
        .token(BOT_TOKEN)
        .connect_timeout(60)
        .read_timeout(60)
        .get_updates_connect_timeout(60)
        .get_updates_read_timeout(60)
        .get_updates_pool_timeout(30)
    )
    if PROXY_URL:
        print(f"[TG] Using proxy: {PROXY_URL}")
        builder = builder.proxy(PROXY_URL).get_updates_proxy(PROXY_URL)
    return builder.build()


# ================== التشغيل الرئيسي ==================
async def main():
    await start_dummy_http()

    app = None
    if BOT_TOKEN:
        app = build_telegram_app()
        app.add_handler(CommandHandler("start", cmd_start))
        app.add_handler(CommandHandler("status", cmd_status))
        app.add_handler(CommandHandler("update_session", cmd_update_session))
        app.add_handler(CallbackQueryHandler(on_callback))

        for attempt in range(1, 6):
            try:
                await app.initialize()
                await app.start()
                await app.updater.start_polling(drop_pending_updates=True)
                print(f"[TG] Polling started. CHAT_ID={CHAT_ID}")
                break
            except Exception as exc:
                print(f"[TG-INIT-ERR attempt {attempt}] {exc}")
                await asyncio.sleep(5)
        else:
            print("[TG] Telegram unavailable; continuing in DRY mode.")
            app = None

        if app:
            try:
                await tg_send_text(
                    app, CHAT_ID,
                    "🟢 *تم تشغيل محرك الإشارات بنجاح*\n"
                    f"الرمز: `{SYMBOL}`\n"
                    "استخدم /start للوحة التحكم.\n"
                    "لتحديث الجلسة: `/update_session <session>`",
                    reply_markup=build_main_keyboard(),
                )
            except Exception as exc:
                print(f"[TG-INIT-MSG-ERR] {exc}")

    print(
        f"Starting -> symbol={SYMBOL} "
        f"tg={'ON' if (app and CHAT_ID) else 'DRY'} "
        f"proxy={'ON' if PROXY_URL else 'OFF'} "
        f"port={PORT} db={DB_PATH}"
    )

    try:
        await run_signal_engine(
            ws_url=WS_URL,
            symbol=SYMBOL,
            app=app,
            chat_id=CHAT_ID,
        )
    finally:
        if app:
            try:
                await app.updater.stop()
                await app.stop()
                await app.shutdown()
            except Exception:
                pass


if __name__ == "__main__":
    asyncio.run(main())
