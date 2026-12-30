"""
Fib Watcher  -  sends Telegram messages when a fib setup is close, and answers the word  check.
Same rules as the TradingView indicator (1 hour fibs, entries on 15 minute candles).
It only reads prices and sends messages. It never trades.
Your bot key stays in watcher_config.txt on this laptop. Nothing else is saved except price files in watcher_data.
"""
import contextlib, io, json, logging, os, sys, time, traceback, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pandas as pd

try:  # use the Windows certificate store, so antivirus or office networks that inspect traffic do not break the secure connection
    import truststore
    truststore.inject_into_ssl()
    print("Windows certificate store: in use", flush=True)
except Exception as _ex:  # noqa
    print("Windows certificate store: NOT in use (" + str(_ex)[:80] + ")", flush=True)

from fibcore import run_fibs
from swing_fib_backtest_v2 import MARKETS, CORE, fetch_dukascopy

HERE = os.path.dirname(os.path.abspath(__file__))
CFG_PATH = os.path.join(HERE, "watcher_config.txt")
STATE_PATH = os.path.join(HERE, "watcher_state.json")
DATA_DIR = os.path.join(HERE, "watcher_data")
IST = timezone(timedelta(hours=5, minutes=30))
HISTORY_DAYS = 45
for _n in ('dukascopy', 'dukascopy-python', 'dukascopy_python'):
    logging.getLogger(_n).setLevel(logging.WARNING)
logging.disable(logging.INFO)


import swing_fib_backtest_v2 as _bt
_bt.print = lambda *a, **k: None   # silence the downloader's progress lines (safe with threads)


def quiet_fetch(code, start, end, base):
    return fetch_dukascopy(code, start, end, base)


def log(*a):
    print(datetime.now().strftime("%H:%M:%S"), *a, flush=True)


# ------------------------------------------------------------------ config and state
def read_config():
    cfg = {"bot_token": "", "markets": "all", "fib_tf": "60", "near": "0.06", "scan_seconds": "60",
           "allow_reversal": "yes", "stop": "Tight", "target": "2R", "alerts": "setups", "quiet_days": "12-25,01-01"}
    if os.path.exists(CFG_PATH):
        for line in open(CFG_PATH, encoding="utf-8"):
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            cfg[k.strip()] = v.strip()
    return cfg


def load_state():
    if os.path.exists(STATE_PATH):
        try:
            return json.load(open(STATE_PATH, encoding="utf-8"))
        except Exception:  # noqa
            pass
    return {"chat_id": None, "alerted": [], "offset": 0}


def save_state(st):
    st["alerted"] = st["alerted"][-3000:]
    json.dump(st, open(STATE_PATH, "w", encoding="utf-8"))


# ------------------------------------------------------------------ telegram
class Bot:
    def __init__(self, token):
        self.base = f"https://api.telegram.org/bot{token}/"

    def call(self, method, timeout=30, **params):
        data = urllib.parse.urlencode(params).encode()
        with urllib.request.urlopen(urllib.request.Request(self.base + method, data=data), timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))

    def send(self, chat_id, text, html=False):
        for i in range(0, len(text), 3800):
            try:
                extra = {"parse_mode": "HTML"} if html else {}
                self.call("sendMessage", chat_id=chat_id, text=text[i:i + 3800], **extra)
            except Exception as ex:  # noqa
                log("could not send message:", ex)

    def updates(self, offset, wait=20):
        try:
            url = self.base + "getUpdates?" + urllib.parse.urlencode({"offset": offset, "timeout": wait})
            with urllib.request.urlopen(url, timeout=wait + 15) as resp:
                return json.loads(resp.read().decode("utf-8")).get("result", [])
        except Exception as ex:  # noqa
            log("telegram wait problem:", ex)
            time.sleep(5)
            return []


# ------------------------------------------------------------------ data
def live_price(name):
    """latest price from 1 minute candles (the fib itself still moves only on closed candles)"""
    end = datetime.now(timezone.utc)
    try:
        d = quiet_fetch(MARKETS[name][0], end - timedelta(minutes=30), end, 1)
        return float(d["close"].iloc[-1])
    except Exception:  # noqa
        return None


def base_minutes(fib_tf):
    return 15 if fib_tf == 60 else 60


def get_candles(name, base):
    os.makedirs(DATA_DIR, exist_ok=True)
    path = os.path.join(DATA_DIR, f"{name}_{base}m.csv")
    end = datetime.now(timezone.utc)
    df = None
    if os.path.exists(path):
        df = pd.read_csv(path, index_col=0, parse_dates=True)
        if df.index.tz is None:
            df.index = df.index.tz_localize("UTC")
        start = df.index[-1].to_pydatetime() - timedelta(hours=3)
    else:
        start = end - timedelta(days=HISTORY_DAYS)
    new = quiet_fetch(MARKETS[name][0], start, end, base)
    df = new if df is None else pd.concat([df, new])
    df = df[~df.index.duplicated(keep="last")].sort_index().dropna()
    df = df[df.index >= pd.Timestamp(end - timedelta(days=HISTORY_DAYS + 15))]
    df.to_csv(path)
    # drop the candle that is still forming
    done = df.index + pd.Timedelta(minutes=base) <= pd.Timestamp(end)
    return df[done]


# ------------------------------------------------------------------ analysis
def analyse(name, cfg):
    fib_tf = int(cfg["fib_tf"])
    base = base_minutes(fib_tf)
    df = get_candles(name, base)
    age_min = (pd.Timestamp(datetime.now(timezone.utc)) - df.index[-1]).total_seconds() / 60 - base
    lp = live_price(name)
    res = {"name": name, "price": lp if lp else float(df["close"].iloc[-1]), "closed": age_min > 120, "fib": None, "signals": []}
    fibs, signals, _ = run_fibs(df, rev_tenths=15, atr_len=14, tf_min=fib_tf,
                                allow_rev=cfg["allow_reversal"].lower().startswith("y"))
    if fibs and fibs[-1]["reason"] == "active":
        f = fibs[-1]
        A, B = f["A"], f["B"]
        rng = A - B
        r = (res["price"] - B) / rng if rng else None
        start = pd.Timestamp(f["start_t"], tz="UTC")
        locked = f["lock_t"] is not None
        pb = None
        if locked:
            seg = df[df.index >= pd.Timestamp(f["lock_t"], tz="UTC")]
            if len(seg):
                pb = float(seg["high"].max() if f["dir"] == -1 else seg["low"].min())
        nowt = pd.Timestamp(datetime.now(timezone.utc))
        touch = {}
        seg2 = df[df.index >= start]
        for lv in (0.5, 0.786):
            L = B + rng * lv
            hit = seg2[(seg2["low"] <= L) & (seg2["high"] >= L)]
            touch[lv] = None if hit.empty else max(0.0, (nowt - hit.index[-1]).total_seconds() / 60 - base)
        res["fib"] = dict(id=f["id"], dir=f["dir"], A=A, B=B, locked=locked, r=r, atr=f["atr"], start=start,
                          pb=pb, touch=touch)
    nlast = df.index[-1].value
    if res["fib"]:
        res["fib"]["sig_min"] = None
        for sg in signals:
            if sg["fib"] == res["fib"]["id"]:
                m = (pd.Timestamp(datetime.now(timezone.utc)) - pd.Timestamp(sg["t"], tz="UTC")).total_seconds() / 60 - base
                if res["fib"]["sig_min"] is None or m < res["fib"]["sig_min"]:
                    res["fib"]["sig_min"] = max(0.0, m)
                    res["fib"]["sig"] = dict(sg, name=name)
    for s in signals:
        s = dict(s)
        s["name"] = name
        res["signals"].append(s)
    res["last_candle_ns"] = nlast
    return res


def levels(f):
    return {k: f["B"] + (f["A"] - f["B"]) * k for k in (0.5, 0.618, 0.786)}


def quiet_today(cfg):
    """True on holiday dates listed in the config (quiet_days=12-25,01-01); the bot stays silent by itself."""
    days = [d.strip() for d in str(cfg.get("quiet_days", "12-25,01-01")).split(",") if d.strip()]
    return datetime.utcnow().strftime("%m-%d") in days


def closeness(f, near):
    """(how close, verdict) or None when the price is not near an entry level"""
    r = f["r"]
    if r is None:
        return None
    if not f["locked"]:
        d = abs(r - 0.5)
        return (d, "ALMOST AT 0.5") if d <= near else None
    if 0.5 <= r <= 0.618:
        return (0.0, "IN THE GOLDEN ZONE")
    for lv, label in ((0.5, "0.5"), (0.618, "0.618"), (0.786, "0.786")):
        if abs(r - lv) <= near:
            return (abs(r - lv), "AT " + label if label != "0.618" else "AT 0.618")
    if 0.618 < r < 0.786:
        return (min(r - 0.618, 0.786 - r), "BETWEEN 0.618 AND 0.786")
    return None


def fmt(name, p):
    tick = MARKETS[name][2]
    dec = 0 if tick >= 1 else max(0, len(("%.8f" % tick).rstrip("0").split(".")[1]))
    return f"{p:.{dec}f}"


def ago(m):
    if m is None:
        return "-"
    if m < 1:
        return "now"
    if m < 90:
        return f"{int(m)}m ago"
    return f"{m / 60:.1f}h ago"


def plan(res, cfg):
    """nearest entry level, planned stop and target (same rules as the signal)"""
    f = res["fib"]
    n = res["name"]
    bear = f["dir"] == -1
    lv = levels(f)
    price = res["price"]
    rng = abs(f["A"] - f["B"])
    cand = [0.5] if not f["locked"] else [0.5, 0.786]
    k = min(cand, key=lambda x: abs(price - (f["B"] + (f["A"] - f["B"]) * x)))
    entry = f["B"] + (f["A"] - f["B"]) * k
    L618 = lv[0.618]
    pb = f["pb"] if f["pb"] is not None else L618
    stop = max(L618, pb) if bear else min(L618, pb)
    if (bear and stop <= entry) or ((not bear) and stop >= entry):
        stop = f["A"]
    risk = abs(stop - entry)
    mult = {"2R": 2.0, "2.5R": 2.5}.get(cfg["target"], None)
    sgn = -1 if bear else 1
    tgt = f["B"] if (mult is None or abs(entry - f["B"]) < mult * risk) else entry + sgn * mult * risk
    d_frac = abs(price - entry) / rng if rng else 9
    return k, entry, stop, tgt, d_frac


def status_of(res, cfg, near):
    """(rank key, icon, word, plan tuple) for one market with an active fib"""
    f = res["fib"]
    k, entry, stop, tgt, d = plan(res, cfg)
    touch = f["touch"].get(k)
    sig = f.get("sig_min")
    if sig is not None and sig <= 120:
        return (0, sig), "🔥", "SIGNAL", (k, entry, stop, tgt, d), touch
    if f["locked"] and 0.5 <= (f["r"] or 0) <= 0.618:
        return (1, touch if touch is not None else 0), "✅", "IN ZONE", (k, entry, stop, tgt, d), touch
    if d <= 0.01 or (touch is not None and touch <= 60):
        return (1, touch if touch is not None else 0), "✅", "TOUCHED", (k, entry, stop, tgt, d), touch
    if d <= near:
        return (2, d), "🟡", "VERY CLOSE", (k, entry, stop, tgt, d), touch
    if d <= near * 2.5:
        return (2, d), "🟠", "CLOSE", (k, entry, stop, tgt, d), touch
    return (3, d), "⚪", "FAR", (k, entry, stop, tgt, d), touch


def card(label, side, name, price, entry, sl, tp):
    dot = "🔴" if side == "SELL" else "🟢"
    return (f"{label}  {dot} {side}\n"
            f"{name}\n"
            f"Price  {fmt(name, price)}\n"
            f"Entry  {fmt(name, entry)}\n"
            f"SL     {fmt(name, sl)}\n"
            f"TP     {fmt(name, tp)}")


def row_text(i, res, st):
    key, icon, word, (k, entry, stop, tgt, d), touch = st
    f = res["fib"]
    side = "SELL" if f["dir"] == -1 else "BUY"
    label = f"{icon} {word}" + (f" {ago(touch)}" if word in ("TOUCHED", "IN ZONE") and touch is not None and touch >= 1 else "")
    return card(label, side, res["name"], res["price"], entry, stop, tgt)


def _plan_from_signal(sg, cfg):
    bear = sg["bear"]
    c, hi, lo, fB, L618, pb = sg["close"], sg["high"], sg["low"], sg["fB"], sg["L618"], sg["pbExt"]
    stop = (hi if bear else lo) if cfg["stop"].lower() == "tight" else (max(L618, pb) if bear else min(L618, pb))
    risk = abs(stop - c)
    mult = {"2R": 2.0, "2.5R": 2.5}.get(cfg["target"], None)
    tgt = fB if (mult is None or abs(c - fB) < mult * risk) else c + (-1 if bear else 1) * mult * risk
    return c, stop, tgt


def signal_row(res, cfg):
    f = res["fib"]
    sg = f["sig"]
    c, stop, tgt = _plan_from_signal(sg, cfg)
    m = f["sig_min"]
    label = "🔥 ENTRY NOW" if m is not None and m <= 16 else f"🔥 ENTRY SIGNAL {ago(m)}"
    return card(label, "SELL" if sg["bear"] else "BUY", res["name"], res["price"], c, stop, tgt)


def check_text(results, cfg, scanned_at, show_all=False):
    near = float(cfg["near"])
    open_res = [r for r in results if not r["closed"] and r["fib"]]
    sigs = sorted([r for r in open_res if r["fib"].get("sig_min") is not None and r["fib"]["sig_min"] <= 120],
                  key=lambda r: r["fib"]["sig_min"])
    sig_names = {r["name"] for r in sigs}
    rows = [(status_of(r, cfg, near), r) for r in open_res if r["name"] not in sig_names]
    rows.sort(key=lambda x: x[0][0])
    if not show_all:
        rows = [x for x in rows if x[0][0][0] <= 2]
    when = scanned_at.astimezone(IST).strftime("%H:%M")
    cards = [signal_row(r, cfg) for r in sigs] + [row_text(i, r, st) for i, (st, r) in enumerate(rows)]
    out = f"CHECK  {when} IST  (closest first)\n\n"
    out += "\n\n".join(cards) if cards else "Nothing is close to an entry right now."
    if rows:
        out += "\n\nEntry, SL and TP on non-signal cards are planned. Final ones come with the ENTRY message."
    return "<pre>" + out + "</pre>"


def signal_text(s, cfg, price=None):
    c, stop, tgt = _plan_from_signal(s, cfg)
    n = s["name"]
    return "<pre>" + card("🔥 ENTRY NOW", "SELL" if s["bear"] else "BUY", n, price if price else c, c, stop, tgt) + "</pre>"


# ------------------------------------------------------------------ scanning
def scan(cfg, st, bot, first_run):
    mk = cfg["markets"].lower()
    names = list(CORE) if mk == "all" else list(MARKETS) if mk == "everything" else [m.strip().upper() for m in cfg["markets"].split(",")]
    near = float(cfg["near"])
    results = []
    names = [n for n in names if n in MARKETS]

    def safe(n):
        try:
            return analyse(n, cfg)
        except Exception as ex:  # noqa
            log(f"  {n}: problem ({str(ex)[:80]})")
            return None

    with ThreadPoolExecutor(max_workers=5) as ex:
        analysed = list(ex.map(safe, names))
    for n, res in zip(names, analysed):
        if res is None:
            continue
        results.append(res)
        # new entry signals and zone alerts, each only once
        for s in res["signals"]:
            key = f"S|{n}|{s['fib']}|{s['n']}|{s['t']}"
            if key in st["alerted"]:
                continue
            st["alerted"].append(key)
            fresh = s["t"] >= res["last_candle_ns"] - 2 * 3600 * 1_000_000_000
            if fresh and not first_run and st["chat_id"] and not quiet_today(cfg):
                bot.send(st["chat_id"], signal_text(s, cfg, res["price"]), html=True)
        f = res["fib"]
        if f and not res["closed"]:
            c = closeness(f, near)
            if c and cfg.get("alerts", "setups") == "setups" and c[1] not in ("ALMOST AT 0.5", "AT 0.5", "AT 0.786"):
                c = None  # only real setup levels send a heads-up by themselves; 'check' still shows everything
            if c and quiet_today(cfg):
                c = None
            if c:
                key = f"Z|{n}|{f['id']}|{c[1]}"
                if key not in st["alerted"]:
                    st["alerted"].append(key)
                    if not first_run and st["chat_id"]:
                        stx = status_of(res, cfg, near)
                        bot.send(st["chat_id"], "<pre>" + row_text(1, res, stx) + "</pre>", html=True)
    log(f"scan done, {len(results)} markets, {sum(1 for r in results if r['closed'])} closed")
    save_state(st)
    return results


HELP = ("Commands:\n check - markets close to 0.5, 0.618 or 0.786\n all - every market with an active fib\n"
        " now - fresh scan, then check\n help - this message")


def main():
    cfg = read_config()
    if not cfg["bot_token"] or "PASTE" in cfg["bot_token"]:
        print("Open watcher_config.txt in Notepad, put your bot key after bot_token= and save. Then run again.")
        input("Press Enter to close")
        return
    bot = Bot(cfg["bot_token"])
    st = load_state()
    try:
        me = bot.call("getMe")["result"]["username"]
    except Exception as ex:  # noqa
        print("Telegram did not accept the key. Check watcher_config.txt.", ex)
        input("Press Enter to close")
        return
    log(f"Connected to bot @{me}")
    if st["chat_id"] is None:
        ups = bot.updates(0, wait=1)
        for u in reversed(ups):
            m = u.get("message")
            if m:
                st["chat_id"] = m["chat"]["id"]
                st["offset"] = u["update_id"] + 1
                log(f"Linked to the chat of {m['chat'].get('first_name', '')}. Only this chat can use the bot.")
                break
        if st["chat_id"] is None:
            print("Open your bot in Telegram, send it the word hello, then run this again.")
            input("Press Enter to close")
            return
        save_state(st)
    first_run = not st["alerted"]
    log("First scan. This takes a few minutes the first time while prices are downloaded ...")
    results = scan(cfg, st, bot, first_run)
    scanned = datetime.now(timezone.utc)
    bot.send(st["chat_id"], "Fib Watcher v3 (table) is running. Type check to see which markets are near an entry level.\n\n" + HELP)
    interval = float(cfg["scan_seconds"])
    last_scan = time.time()
    while True:
        for u in bot.updates(st["offset"], wait=20):
            st["offset"] = u["update_id"] + 1
            m = u.get("message") or {}
            if m.get("chat", {}).get("id") != st["chat_id"]:
                continue
            word = (m.get("text") or "").strip().lower().lstrip("/")
            try:
                if word in ("check", "c"):
                    bot.send(st["chat_id"], check_text(results, cfg, scanned), html=True)
                elif word == "all":
                    bot.send(st["chat_id"], check_text(results, cfg, scanned, show_all=True), html=True)
                elif word in ("now", "refresh"):
                    bot.send(st["chat_id"], "Scanning now, one moment ...")
                    results = scan(cfg, st, bot, False); scanned = datetime.now(timezone.utc); last_scan = time.time()
                    bot.send(st["chat_id"], check_text(results, cfg, scanned), html=True)
                elif word in ("help", "start", "hello", "hi"):
                    bot.send(st["chat_id"], HELP)
                else:
                    bot.send(st["chat_id"], "I did not understand. " + HELP)
            except Exception as ex:  # noqa
                log("command problem:", ex); traceback.print_exc()
        save_state(st)
        if time.time() - last_scan >= interval:
            try:
                results = scan(cfg, st, bot, False)
                scanned = datetime.now(timezone.utc)
            except Exception as ex:  # noqa
                log("scan problem:", ex); traceback.print_exc()
            last_scan = time.time()


if __name__ == "__main__":
    main()
