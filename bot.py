# -*- coding: utf-8 -*-
"""Futures signal watcher bot (Telegram).

Send it a signal (symbol, LONG/SHORT, entry, tp, sl). It watches the market and
announces each entry confirmation that forms between the entry and the stop,
and keeps watching until the stop or the last target is hit.
"""
import json
import os
import re
import signal as _signal
import sys
import time
from datetime import datetime

import requests

TOKEN = os.environ.get("BOT_TOKEN", "").strip()
OWNER_ID = os.environ.get("OWNER_ID", "").strip()
EXIT_AFTER = float(os.environ.get("EXIT_AFTER_MINUTES", "0") or 0)
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "state.json")
API = f"https://api.telegram.org/bot{TOKEN}/"

ZONE_BUFFER = 0.003      # zone reaches 0.3% beyond entry (toward profit side)
REARM_EXIT = 0.004       # price must leave the zone by 0.4% to re-arm
COOLDOWN = 30 * 60       # min seconds between two confirmations of one signal
CHECK_EVERY = 20         # seconds between market checks
TIMEFRAMES = ["5m", "15m"]
TF_SEC = {"1m": 60, "5m": 300, "15m": 900}

START = time.time()
STOP = False


def _term(*_):
    global STOP
    STOP = True


_signal.signal(_signal.SIGTERM, _term)
_signal.signal(_signal.SIGINT, _term)

# ---------------------------------------------------------------- state

state = {"owner": OWNER_ID or None, "offset": 0, "next_id": 1, "signals": []}


def load_state():
    global state
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            s = json.load(f)
        state.update(s)
        if OWNER_ID:
            state["owner"] = OWNER_ID
    except Exception:
        pass


def save_state():
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE_FILE)


# ---------------------------------------------------------------- telegram

SESSION = requests.Session()
_fails = 0


def tg(method, **params):
    global SESSION, _fails
    for attempt in range(3):
        try:
            r = SESSION.post(API + method, json=params, timeout=40,
                             headers={"Connection": "close"})
            _fails = 0
            return r.json()
        except Exception as e:
            _fails += 1
            print("tg error", method, attempt, e, flush=True)
            SESSION.close()
            SESSION = requests.Session()
            time.sleep(min(30, 2 * _fails))
    return {}


def send(text, chat=None):
    chat = chat or state.get("owner")
    if not chat:
        return
    tg("sendMessage", chat_id=chat, text=text, disable_web_page_preview=True)


# ---------------------------------------------------------------- market data

S = requests.Session()


def _okx_candles(sym, tf, limit):
    bar = {"1m": "1m", "5m": "5m", "15m": "15m"}[tf]
    for inst in (f"{sym}-USDT-SWAP", f"{sym}-USDT"):
        r = S.get("https://www.okx.com/api/v5/market/candles",
                  params={"instId": inst, "bar": bar, "limit": limit}, timeout=15).json()
        if r.get("code") == "0" and r.get("data"):
            out = []
            for k in r["data"][::-1]:
                out.append({"t": int(k[0]) // 1000, "o": float(k[1]), "h": float(k[2]),
                            "l": float(k[3]), "c": float(k[4]), "v": float(k[5]),
                            "closed": k[8] == "1" if len(k) > 8 else True})
            return out
    return None


def _gate_candles(sym, tf, limit):
    r = S.get("https://api.gateio.ws/api/v4/futures/usdt/candlesticks",
              params={"contract": f"{sym}_USDT", "interval": tf, "limit": limit}, timeout=15)
    d = r.json()
    if not isinstance(d, list) or not d:
        return None
    now = time.time()
    out = []
    for k in d:
        t = int(k["t"])
        out.append({"t": t, "o": float(k["o"]), "h": float(k["h"]), "l": float(k["l"]),
                    "c": float(k["c"]), "v": float(k.get("v", 0)),
                    "closed": t + TF_SEC[tf] <= now})
    return out


def candles(sym, tf, limit=60):
    for fn in (_okx_candles, _gate_candles):
        try:
            c = fn(sym, tf, limit)
            if c:
                return c
        except Exception as e:
            print("data error", fn.__name__, sym, tf, e, flush=True)
    return None


def last_price(sym):
    c = candles(sym, "1m", 3)
    return c[-1]["c"] if c else None


# ---------------------------------------------------------------- parsing

NUM = r"([0-9]*[.,]?[0-9]+)"
FA_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩٫", "01234567890123456789.")


SKIP_WORDS = {"LONG", "SHORT", "BUY", "SELL", "TP", "SL", "NOW", "ENTRY", "ENTRIES", "USDT", "PERP",
              "LEV", "LEVERAGE", "X", "SIGNAL", "ID", "COIN", "PAIR", "SYMBOL", "DIRECTION", "TYPE",
              "SWING", "SCALP", "PULLBACK", "BREAKOUT", "STRENGTH", "TARGET", "TARGETS", "STOP", "LOSS",
              "TAKE", "PROFIT", "ZONE", "CROSS", "ISOLATED", "MARGIN", "FUTURES", "SPOT", "THE", "AND"}
LABEL_TP = r"(?:take\s*profits?|targets?|tp\s*\d*|تارگت|هدف|حد\s*سود)"
LABEL_SL = r"(?:stop\s*loss|stop|sl|استاپ|حد\s*ضرر)"
LABEL_EN = r"(?:entry\s*zone|entries|entry|enter|buy\s*zone|sell\s*zone|نقطه\s*ورود|ورود)"


def _nums(s):
    """All numbers in s; '-' between numbers is a separator; 47,474.25 -> 47474.25."""
    out = []
    for m in re.finditer(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d*[.,]?\d+", s):
        v = m.group(0)
        if re.fullmatch(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?", v):
            v = v.replace(",", "")
        else:
            v = v.replace(",", ".")
        try:
            out.append(float(v))
        except ValueError:
            pass
    return out


LABEL_OTHER = r"(?:leverage|lev|strength|direction|type|momentum|risk|ratio|signal\s*id|coin|pair|symbol|اهرم|لوریج)"
_LABELS = [("tp", LABEL_TP), ("sl", LABEL_SL), ("en", LABEL_EN), ("other", LABEL_OTHER)]


def _segments(low):
    """{'tp': [...], 'sl': [...], 'en': [...]} -- numbers that follow each label, up to the next label."""
    rx = re.compile("|".join(f"(?P<{k}>(?<![a-z]){p}(?![a-z]))" for k, p in _LABELS))
    hits = list(rx.finditer(low))
    out = {"tp": [], "sl": [], "en": []}
    for i, m in enumerate(hits):
        kind = m.lastgroup
        if kind == "other":
            continue
        seg = low[m.end(): hits[i + 1].start() if i + 1 < len(hits) else len(low)]
        seg_lines = seg.split("\n")
        keep = [seg_lines[0]]
        for ln in seg_lines[1:]:
            stripped = re.sub(r"tp\s*\d+|^\s*\d+\s*[).\-:]", " ", ln)
            if re.search(r"[a-z\u0600-\u06ff]", stripped):
                break  # prose line ends the list
            keep.append(ln)
        if kind == "tp":
            keep = [re.sub(r"^\s*\d+\s*[).:]\s+", " ", k) for k in keep]
        out[kind] += _nums(" ".join(keep))
    return out


def parse_signal(text):
    t = text.translate(FA_DIGITS)
    low = t.lower()
    lines = [l.strip() for l in low.splitlines() if l.strip()]
    side = None
    m = re.search(r"(?:direction|side|جهت)\s*[:=\-]?\s*(long|short|buy|sell|لانگ|شورت)", low)
    if m:
        side = "long" if m.group(1) in ("long", "buy", "لانگ") else "short"
    if not side and re.search(r"\b(long|buy)\b|لانگ|خرید", low):
        side = "long"
    if not side and re.search(r"\b(short|sell)\b|شورت|فروش", low):
        side = "short"
    if not side:
        return None, "جهت معامله (LONG یا SHORT) پیدا نشد."

    sym = None
    m = (re.search(r"(?:coin|pair|symbol|ارز|نماد)\s*[:=\-]?\s*#?\s*([a-z0-9]*[a-z][a-z0-9]*)", low)
         or re.search(r"#\s*([a-z0-9]*[a-z][a-z0-9]{1,14})", low)
         or re.search(r"\b([a-z0-9]{2,12})\s*/?\s*usdt\b", low))
    if m and m.group(1).upper() not in SKIP_WORDS:
        sym = m.group(1).upper()
    if not sym:
        for w in re.findall(r"[A-Za-z0-9]{2,15}", t):
            u = w.upper()
            if u in SKIP_WORDS or re.fullmatch(r"TP\d+|[0-9]+X?|X[0-9]+", u):
                continue
            sym = u
            break
    if sym:
        sym = re.sub(r"(USDT|PERP|/)+$", "", sym.replace("/", ""))
    if not sym:
        return None, "نماد ارز پیدا نشد."

    seg = _segments(low)
    tps, sls, entries = seg["tp"], seg["sl"], seg["en"]
    if not entries:
        m = re.search(r"(?:long|short|buy|sell|لانگ|شورت)\s*[_:\-]?\s*([0-9]*[.,]?[0-9]+)", low)
        if m:
            entries = [float(m.group(1).replace(",", "."))]
    if not tps or not sls:
        return None, "حد سود (tp) یا حد ضرر (sl) پیدا نشد."
    sl = sls[0]
    # targets ordered from nearest to farthest
    tps = sorted(set(tps), reverse=(side == "short"))
    entry = None
    if entries:
        # entry range: use the edge nearest the targets (zone then extends to SL)
        entry = max(entries) if side == "long" else min(entries)
    return {"symbol": sym, "side": side, "entry": entry, "tps": tps, "sl": sl,
            "entry_range": [min(entries), max(entries)] if len(entries) > 1 else None}, None


# ---------------------------------------------------------------- logic

def fmt(x):
    if x is None:
        return "-"
    if x >= 100:
        return f"{x:,.2f}"
    if x >= 1:
        return f"{x:.4f}"
    return f"{x:.6f}".rstrip("0")


def zone(sig):
    e, sl = sig["entry"], sig["sl"]
    if sig["side"] == "long":
        return sl, e * (1 + ZONE_BUFFER)
    return e * (1 - ZONE_BUFFER), sl


def in_zone(sig, price):
    lo, hi = zone(sig)
    return lo <= price <= hi


def rr(sig, price):
    risk = abs(price - sig["sl"])
    if risk <= 0:
        return 0
    return abs(sig["tps"][-1] - price) / risk


def detect(sig, cs):
    """Return (pattern_name, candle, sweep_extreme) for the latest closed candle, or None."""
    closed = [c for c in cs if c["closed"]]
    if len(closed) < 22:
        return None
    c, p = closed[-1], closed[-2]
    prev = closed[-12:-1]
    lo, hi = zone(sig)
    vol_avg = sum(x["v"] for x in closed[-21:-1]) / 20 or 1
    vol_ok = c["v"] >= 1.0 * vol_avg
    vol_strong = c["v"] >= 1.2 * vol_avg
    rng = (c["h"] - c["l"]) or 1e-12
    body = abs(c["c"] - c["o"])
    if sig["side"] == "long":
        touched = min(x["l"] for x in closed[-3:]) <= sig["entry"]
        if not touched or c["c"] <= sig["sl"]:
            return None
        prev_low = min(x["l"] for x in prev)
        # 1) liquidity sweep + reclaim
        if c["l"] < prev_low and c["c"] > prev_low and (c["c"] - c["l"]) / rng >= 0.6 and vol_ok:
            return "جمع‌شدن نقدینگی زیر کف قبلی و برگشت (Sweep + Reclaim)", c, c["l"]
        # 2) bullish engulfing
        if p["c"] < p["o"] and c["c"] > c["o"] and c["c"] >= p["o"] and c["o"] <= p["c"] and vol_ok:
            return "کندل پوشای صعودی (Bullish Engulfing)", c, min(c["l"], p["l"])
        # 3) pin bar / hammer
        lower_wick = min(c["o"], c["c"]) - c["l"]
        if lower_wick >= 2 * max(body, rng * 0.05) and (c["c"] - c["l"]) / rng >= 0.65 and vol_ok:
            return "پین‌بار صعودی (دم بلند پایین)", c, c["l"]
        # 4) micro structure break (CHoCH)
        recent = closed[-7:-1]
        swing_hi = max(x["h"] for x in recent)
        recent_low = min(x["l"] for x in closed[-10:])
        if c["c"] > swing_hi and recent_low <= sig["entry"] and c["c"] > c["o"] and vol_strong:
            return "شکست ساختار کوتاه‌مدت به سمت بالا (CHoCH)", c, recent_low
    else:
        touched = max(x["h"] for x in closed[-3:]) >= sig["entry"]
        if not touched or c["c"] >= sig["sl"]:
            return None
        prev_high = max(x["h"] for x in prev)
        if c["h"] > prev_high and c["c"] < prev_high and (c["h"] - c["c"]) / rng >= 0.6 and vol_ok:
            return "جمع‌شدن نقدینگی بالای سقف قبلی و برگشت (Sweep + Reclaim)", c, c["h"]
        if p["c"] > p["o"] and c["c"] < c["o"] and c["c"] <= p["o"] and c["o"] >= p["c"] and vol_ok:
            return "کندل پوشای نزولی (Bearish Engulfing)", c, max(c["h"], p["h"])
        upper_wick = c["h"] - max(c["o"], c["c"])
        if upper_wick >= 2 * max(body, rng * 0.05) and (c["h"] - c["c"]) / rng >= 0.65 and vol_ok:
            return "پین‌بار نزولی (دم بلند بالا)", c, c["h"]
        recent = closed[-7:-1]
        swing_lo = min(x["l"] for x in recent)
        recent_high = max(x["h"] for x in closed[-10:])
        if c["c"] < swing_lo and recent_high >= sig["entry"] and c["c"] < c["o"] and vol_strong:
            return "شکست ساختار کوتاه‌مدت به سمت پایین (CHoCH)", c, recent_high
    return None


def sig_title(sig):
    side = "لانگ 🟢" if sig["side"] == "long" else "شورت 🔴"
    return f"#{sig['id']} {sig['symbol']} {side}"


def check_signal(sig):
    sym = sig["symbol"]
    m1 = candles(sym, "1m", 10)
    if not m1:
        return
    price = m1[-1]["c"]
    sig["last_price"] = price
    long = sig["side"] == "long"

    # --- stop / targets, using 1m highs and lows since last check
    since = sig.get("checked_t", m1[-1]["t"] - 60)
    new = [c for c in m1 if c["t"] >= since]
    for c in new:
        hit_sl = c["l"] <= sig["sl"] if long else c["h"] >= sig["sl"]
        if hit_sl:
            sig["status"] = "sl"
            send(f"⛔️ {sig_title(sig)}\nحد ضرر {fmt(sig['sl'])} خورد. پیگیری این سیگنال تمام شد.")
            return
        hit_idx = sig.get("tp_hit", 0)
        while hit_idx < len(sig["tps"]):
            tp = sig["tps"][hit_idx]
            if (c["h"] >= tp) if long else (c["l"] <= tp):
                hit_idx += 1
                sig["tp_hit"] = hit_idx
                last = hit_idx == len(sig["tps"])
                send(f"✅ {sig_title(sig)}\nتارگت {hit_idx} ({fmt(tp)}) خورد."
                     + (" پیگیری این سیگنال تمام شد." if last else " پیگیری ادامه دارد."))
                if last:
                    sig["status"] = "tp"
                    return
            else:
                break
    sig["checked_t"] = m1[-1]["t"]

    # --- zone entry / exit
    lo, hi = zone(sig)
    inside = in_zone(sig, price)
    if inside and not sig.get("inside"):
        sig["inside"] = True
        send(f"📍 {sig_title(sig)}\nقیمت وارد محدوده ورود شد ({fmt(price)}). منتظر تأییدیه‌ام.")
    if not inside:
        far = price > hi * (1 + REARM_EXIT) if long else price < lo * (1 - REARM_EXIT)
        if far and sig.get("inside"):
            sig["inside"] = False
            sig["armed"] = True

    # --- confirmations
    now = time.time()
    for tf in TIMEFRAMES:
        cs = candles(sym, tf, 40)
        if not cs:
            continue
        closed = [c for c in cs if c["closed"]]
        if not closed:
            continue
        key = f"seen_{tf}"
        if sig.get(key) == closed[-1]["t"]:
            continue
        sig[key] = closed[-1]["t"]
        res = detect(sig, cs)
        if not res:
            continue
        name, c, extreme = res
        # fresh sweep beyond the last confirmation re-arms
        lc = sig.get("last_confirm_extreme")
        if lc is not None and ((long and extreme < lc * 0.997) or (not long and extreme > lc * 1.003)):
            sig["armed"] = True
        if not sig.get("armed", True):
            continue
        if now - sig.get("last_confirm_ts", 0) < COOLDOWN:
            continue
        sig["armed"] = False
        sig["last_confirm_ts"] = now
        sig["last_confirm_extreme"] = extreme
        sig["confirms"] = sig.get("confirms", 0) + 1
        tight = extreme * (0.998 if long else 1.002)
        if (long and tight < sig["sl"]) or (not long and tight > sig["sl"]):
            tight = sig["sl"]
        t_local = datetime.fromtimestamp(c["t"] + TF_SEC[tf]).strftime("%H:%M")
        send(
            f"🔔 تأییدیه ورود {sig_title(sig)}\n"
            f"الگو: {name}\n"
            f"تایم‌فریم: {tf}، کندل بسته‌شده {t_local}\n"
            f"قیمت فعلی: {fmt(price)}\n"
            f"حد ضرر سیگنال: {fmt(sig['sl'])}"
            + (f"\nحد ضرر تهاجمی (زیر/بالای کندل تأیید): {fmt(tight)}" if tight != sig["sl"] else "")
            + f"\nتارگت: {', '.join(fmt(x) for x in sig['tps'])}\n"
            f"نسبت سود به ضرر از این قیمت: {rr(sig, price):.1f}\n"
            f"تأییدیه شماره {sig['confirms']} این سیگنال.\n"
            f"⚠️ تصمیم ورود با خودتان است."
        )
        break


# ---------------------------------------------------------------- commands

HELP = (
    "سیگنال را همین‌طور بفرست، مثلاً:\n\n"
    "ARB\nLONG\nentry: 0.1196\ntp: 0.1321\nsl: 0.1168\n\n"
    "اگر ورود نداشت (مثل LONG _now) قیمت لحظه‌ی دریافت، نقطه‌ی ورود حساب می‌شود.\n"
    "چند تارگت هم می‌شود داد: tp1: ... tp2: ...\n\n"
    "دستورها:\n/list سیگنال‌های فعال\n/close 3 بستن سیگنال شماره ۳\n/closeall بستن همه\n/help راهنما"
)


def handle(msg):
    chat = str(msg["chat"]["id"])
    text = (msg.get("text") or msg.get("caption") or "").strip()
    if not text:
        return
    if not state.get("owner"):
        state["owner"] = chat
        save_state()
        send("این ربات حالا فقط به تو جواب می‌دهد. ✅\n\n" + HELP, chat)
        return
    if chat != str(state["owner"]):
        tg("sendMessage", chat_id=chat, text="این ربات خصوصی است.")
        return
    cmd = text.split()[0].lower()
    if cmd in ("/start", "/help"):
        send(HELP)
        return
    active = [s for s in state["signals"] if s.get("status") == "active"]
    if cmd == "/list":
        if not active:
            send("سیگنال فعالی نیست.")
            return
        lines = []
        for s in active:
            lines.append(f"{sig_title(s)}\nورود {fmt(s['entry'])} | حد ضرر {fmt(s['sl'])} | تارگت {', '.join(fmt(x) for x in s['tps'])}\n"
                         f"قیمت آخر {fmt(s.get('last_price'))} | تأییدیه‌ها {s.get('confirms', 0)}")
        send("\n\n".join(lines))
        return
    if cmd == "/closeall":
        for s in active:
            s["status"] = "closed"
        save_state()
        send("همه‌ی سیگنال‌ها بسته شدند.")
        return
    if cmd == "/close":
        m = re.search(r"\d+", text.translate(FA_DIGITS))
        for s in active:
            if m and s["id"] == int(m.group()):
                s["status"] = "closed"
                save_state()
                send(f"{sig_title(s)} بسته شد.")
                return
        send("شماره‌ی سیگنال پیدا نشد. /list را بزن.")
        return
    sig, err = parse_signal(text)
    if err:
        send("❗️" + err + "\n\n" + HELP)
        return
    price = last_price(sig["symbol"])
    if price is None:
        send(f"❗️ داده‌ی قیمت {sig['symbol']} پیدا نشد. نماد را چک کن.")
        return
    if sig["entry"] is None:
        sig["entry"] = price
    long = sig["side"] == "long"
    if (long and not (sig["sl"] < sig["entry"] < sig["tps"][0])) or \
       (not long and not (sig["tps"][0] < sig["entry"] < sig["sl"])):
        send("❗️ ترتیب ورود، حد ضرر و تارگت با جهت معامله نمی‌خواند. دوباره بفرست.")
        return
    sig["checked_t"] = int(time.time()) // 60 * 60
    sig.update({"id": state["next_id"], "status": "active", "armed": True, "inside": False,
                "created": time.time(), "last_price": price, "confirms": 0, "tp_hit": 0})
    state["next_id"] += 1
    state["signals"].append(sig)
    save_state()
    lo, hi = zone(sig)
    send(f"👁 {sig_title(sig)} ثبت شد و زیر نظر است.\n"
         f"ورود {(fmt(sig['entry_range'][0]) + ' - ' + fmt(sig['entry_range'][1])) if sig.get('entry_range') else fmt(sig['entry'])} | حد ضرر {fmt(sig['sl'])} | تارگت {', '.join(fmt(x) for x in sig['tps'])}\n"
         f"محدوده‌ی تأییدیه: {fmt(lo)} تا {fmt(hi)}\nقیمت الان: {fmt(price)}\n"
         f"هر تأییدیه‌ای در این محدوده ببینم فوری خبر می‌دهم، تا حد ضرر یا تارگت بخورد.")


# ---------------------------------------------------------------- main loop

def main():
    if not TOKEN:
        print("BOT_TOKEN missing", flush=True)
        sys.exit(1)
    load_state()
    me = tg("getMe")
    print("getMe:", me.get("ok"), (me.get("result") or {}).get("username"), me.get("description"), flush=True)
    print("deleteWebhook:", tg("deleteWebhook", drop_pending_updates=False), flush=True)
    print("owner:", state.get("owner"), "signals:", len(state["signals"]), flush=True)
    print("price test ARB:", last_price("ARB"), flush=True)
    last_check = 0
    while not STOP:
        if EXIT_AFTER and time.time() - START > EXIT_AFTER * 60:
            break
        r = tg("getUpdates", offset=state.get("offset", 0), timeout=10,
               allowed_updates=["message"])
        if not r.get("ok", False):
            print("getUpdates failed:", r, flush=True)
            time.sleep(5)
        for u in r.get("result", []) or []:
            state["offset"] = u["update_id"] + 1
            if "message" in u:
                print("update from", u["message"]["chat"]["id"], flush=True)
                try:
                    handle(u["message"])
                except Exception as e:
                    print("handle error", e, flush=True)
            save_state()
        if time.time() - last_check >= CHECK_EVERY:
            last_check = time.time()
            changed = False
            for s in state["signals"]:
                if s.get("status") != "active":
                    continue
                try:
                    check_signal(s)
                    changed = True
                except Exception as e:
                    print("check error", s.get("symbol"), e, flush=True)
            # keep only last 50 closed signals
            act = [s for s in state["signals"] if s.get("status") == "active"]
            old = [s for s in state["signals"] if s.get("status") != "active"][-50:]
            state["signals"] = old + act
            if changed:
                save_state()
    save_state()
    print("bye", flush=True)


if __name__ == "__main__":
    main()
