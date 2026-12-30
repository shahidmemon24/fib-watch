"""
Swing Fib backtest  (Shahid)  -  runs on your laptop, no TradingView needed.

Same rules as the TradingView strategy "Swing Fib Strategy v1":
  * 1 hour candles are built from 15 minute candles
  * swings = ATR zigzag on highs and lows (1.5 x ATR reversal, ATR length 14)
  * fib A/B logic, B slides until price touches 0.5 and locks, A touched cancels, B touched = finished
  * entries on a 15 minute candle that touches 0.5 (or 0.786) and closes back beyond it, candle in trade direction
  * six setups: Tight/Safe stop x 2R / 2.5R / Full B
  * if both stop and target are inside one 15 minute candle, the STOP is counted first (pessimistic)

Markets: XAUUSD, NAS100, BTCUSD, USOIL, USDJPY, GBPUSD, EURUSD, AUDUSD   (Dukascopy data, free)

HOW TO RUN (Windows):   python swing_fib_backtest.py
Results go into the folder  results_swing_fib  next to this file.
"""
import argparse, json, os, sys, time
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd

# ------------------------------------------------------------------ markets
# name -> (Dukascopy code, spread/cost per trade in PRICE units, smallest tick)
# The cost is a rough typical spread. Change it to your prop firm's real spread + commission.
MARKETS = {
    "XAUUSD": ("XAU-USD",           0.30,    0.01),
    "NAS100": ("USATECH.IDX-USD",   1.50,    0.01),
    "BTCUSD": ("BTC-USD",           25.0,    0.01),
    "USOIL":  ("LIGHT.CMD-USD",     0.04,    0.001),
    "USDJPY": ("USD-JPY",           0.015,   0.001),
    "GBPUSD": ("GBP-USD",           0.00012, 0.00001),
    "EURUSD": ("EUR-USD",           0.00010, 0.00001),
    "AUDUSD": ("AUD-USD",           0.00012, 0.00001),
    # extra markets (run separately with --markets)
    "USDCAD": ("USD-CAD",           0.00015, 0.00001),
    "USDCHF": ("USD-CHF",           0.00015, 0.00001),
    "NZDUSD": ("NZD-USD",           0.00015, 0.00001),
    "EURJPY": ("EUR-JPY",           0.020,   0.001),
    "GBPJPY": ("GBP-JPY",           0.030,   0.001),
    "EURGBP": ("EUR-GBP",           0.00015, 0.00001),
    "XAGUSD": ("XAG-USD",           0.030,   0.001),
    "US500":  ("USA500.IDX-USD",    0.50,    0.01),
    "US30":   ("USA30.IDX-USD",     3.00,    0.01),
    "GER40":  ("DEU.IDX-EUR",       1.50,    0.01),
    "UKOIL":  ("BRENT.CMD-USD",     0.04,    0.001),
    "ETHUSD": ("ETH-USD",           2.0,     0.01),
}
CORE = ["XAUUSD","NAS100","BTCUSD","USOIL","USDJPY","GBPUSD","EURUSD","AUDUSD"]

VARIANTS = [(s, e) for s in ("Tight", "Safe") for e in ("2R", "2.5R", "Full B")]
WARMUP_DAYS = 30

# sessions are decided on UTC hour of the ENTRY candle; the labels show your Indian time
SESSIONS = [
    (0, 7,   "1 Asia (05:30-12:30 IST)"),
    (7, 12,  "2 London (12:30-17:30 IST)"),
    (12, 16, "3 London+NewYork (17:30-21:30 IST)"),
    (16, 21, "4 New York (21:30-02:30 IST)"),
    (21, 24, "5 Late/Rollover (02:30-05:30 IST)"),
]


def session_of(hour_utc):
    for a, b, name in SESSIONS:
        if a <= hour_utc < b:
            return name
    return SESSIONS[-1][2]


# ------------------------------------------------------------------ data
def fetch_dukascopy(code, start, end, base=15):
    import dukascopy_python as dk
    frames = []
    cur = start
    while cur < end:
        nxt = min(cur + timedelta(days=30), end)
        for attempt in range(4):
            try:
                cs = dk.fetch_candles(code, base, dk.TimeUnit.MINUTE, dk.OfferSide.BID, cur, nxt)
                df = dk.to_dataframe(cs)
                if len(df):
                    frames.append(df[["open", "high", "low", "close"]])
                break
            except Exception as ex:  # noqa
                print(f"    retry {attempt+1} ({ex})")
                time.sleep(3)
        print(f"    {cur:%Y-%m-%d} -> {nxt:%Y-%m-%d} done")
        cur = nxt
    if not frames:
        raise RuntimeError("no data downloaded")
    df = pd.concat(frames)
    df = df[~df.index.duplicated(keep="first")].sort_index()
    return df


def load_market(name, years, data_dir, refresh, base=15):
    code = MARKETS[name][0]
    end = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    start = end - timedelta(days=int(365 * years) + WARMUP_DAYS)
    path = os.path.join(data_dir, f"{name}_{base}m.csv")
    if os.path.exists(path) and not refresh:
        df = pd.read_csv(path, index_col=0, parse_dates=True)
        if df.index.tz is None:
            df.index = df.index.tz_localize("UTC")
        print(f"  using saved data {path}  ({len(df)} candles)")
        if df.index[0] > pd.Timestamp(start) + pd.Timedelta(days=7):
            print(f"  saved data starts {df.index[0]:%Y-%m-%d}; downloading the earlier years ...")
            try:
                older = fetch_dukascopy(code, start, df.index[0].to_pydatetime(), base)
                df = pd.concat([older, df])
                df = df[~df.index.duplicated(keep="last")].sort_index()
                df.to_csv(path)
            except Exception as ex:  # noqa
                print(f"  no earlier data available ({ex}); using what is saved")
    else:
        print(f"  downloading {name} from Dukascopy (this takes a few minutes the first time) ...")
        df = fetch_dukascopy(code, start, end, base)
        df.to_csv(path)
    df = df[df.index >= pd.Timestamp(start)]
    df = df.dropna()
    return df


# ------------------------------------------------------------------ fib engine (exact port of the Pine strategy)
def run_fibs(df, rev_tenths=15, atr_len=14, tf_min=60, htf=None):
    t = df.index.values.astype("datetime64[ns]").astype("int64")
    o = df["open"].values; h = df["high"].values; l = df["low"].values; c = df["close"].values
    n = len(df)
    HNS = tf_min * 60_000_000_000   # structure candle length (60 = 1 hour, as before)
    hk = t // HNS

    hKey = None
    hS = hO = hH = hL = hC = None
    hIdx = -1
    prevHC = None
    trSum = 0.0
    atrH = None
    hours = []                           # finished 1h candles: (start_ns, o, h, l, c)

    trend = 0
    extHi = extHiI = extLo = extLoI = None
    swK, swI, swP = [], [], []

    fDir = 0
    fA = fAI = fB = fBI = None
    fLocked = False
    fLockBar = None
    pbExt = None
    lastAI = None
    cur = None
    fibs, signals = [], []

    def end_fib(i, reason):
        nonlocal cur
        cur["end_i"] = i
        cur["end_t"] = int(t[i])
        cur["reason"] = reason
        cur["B"] = fB
        fibs.append(cur)
        cur = None

    for i in range(n):
        hourDone = False
        dH = dL = dC = None
        if hKey is None:
            hKey = hk[i]; hS = hk[i] * HNS; hO = o[i]; hH = h[i]; hL = l[i]; hC = c[i]
        elif hk[i] != hKey:
            dH, dL, dC = hH, hL, hC
            hours.append((hS, hO, hH, hL, hC))
            hourDone = True
            hKey = hk[i]; hS = hk[i] * HNS; hO = o[i]; hH = h[i]; hL = l[i]; hC = c[i]
        else:
            hH = max(hH, h[i]); hL = min(hL, l[i]); hC = c[i]

        # ---------- at each 1 hour close
        if hourDone:
            hIdx += 1
            if prevHC is None:
                tr = dH - dL
            else:
                tr = max(dH - dL, abs(dH - prevHC), abs(dL - prevHC))
            prevHC = dC
            if hIdx < atr_len:
                trSum += tr
                if hIdx == atr_len - 1:
                    atrH = trSum / atr_len
            else:
                atrH = (atrH * (atr_len - 1) + tr) / atr_len

            if atrH is not None:
                thr = rev_tenths / 10.0 * atrH
                newKind = 0; newI = None; newP = None
                if trend == 0:
                    if extHi is None:
                        extHi = dH; extHiI = hIdx; extLo = dL; extLoI = hIdx
                    else:
                        if dH > extHi:
                            extHi = dH; extHiI = hIdx
                        if dL < extLo:
                            extLo = dL; extLoI = hIdx
                    if extHi - extLo >= thr:
                        if extLoI < extHiI:
                            newKind, newI, newP, trend = -1, extLoI, extLo, 1
                        else:
                            newKind, newI, newP, trend = 1, extHiI, extHi, -1
                elif trend == 1:
                    if dH > extHi:
                        extHi = dH; extHiI = hIdx
                    elif extHi - dL >= thr:
                        newKind, newI, newP, trend = 1, extHiI, extHi, -1
                        extLo = dL; extLoI = hIdx
                else:
                    if dL < extLo:
                        extLo = dL; extLoI = hIdx
                    elif dH - extLo >= thr:
                        newKind, newI, newP, trend = -1, extLoI, extLo, 1
                        extHi = dH; extHiI = hIdx
                if newKind != 0:
                    swK.append(newKind); swI.append(newI); swP.append(newP)
                    if len(swK) > 300:
                        swK.pop(0); swI.pop(0); swP.pop(0)

            # structure turned: close beyond the last proper swing between A and B, before B is locked
            if fDir != 0 and not fLocked:
                bear2 = fDir == -1
                refP = None
                for k in range(len(swK) - 1, -1, -1):
                    if swK[k] == (1 if bear2 else -1) and swI[k] > fAI and swI[k] < fBI:
                        refP = swP[k]
                        break
                if refP is not None and ((bear2 and dC > refP) or ((not bear2) and dC < refP)):
                    lastAI = fAI
                    end_fib(i, "ended")
                    fDir = 0

            # start a new fib when none is active
            if fDir == 0:
                sn = len(swK)
                if sn >= 3:
                    kk = sn - 1
                    kind = swK[kk]; p0 = swP[kk]; p1 = swP[kk - 1]; p2 = swP[kk - 2]; i0 = swI[kk]
                    okNew = lastAI is None or i0 != lastAI
                    started = 0
                    if okNew and kind == 1 and p0 < p2 and dC < p1 and hIdx > i0:
                        fDir = -1; fA = p0; fAI = i0; fB = extLo; fBI = extLoI; started = 1
                        bt = hours[extLoI][0]
                    elif okNew and kind == -1 and p0 > p2 and dC > p1 and hIdx > i0:
                        fDir = 1; fA = p0; fAI = i0; fB = extHi; fBI = extHiI; started = 1
                        bt = hours[extHiI][0]
                    if started:
                        fLocked = False; fLockBar = None; pbExt = None
                        cur = dict(id=len(fibs) + 1, dir=fDir, A=fA, A_t=int(hours[fAI][0]),
                                   B=fB, B_t=int(bt), start_i=i, start_t=int(t[i]),
                                   lock_i=None, lock_t=None, nsig=0, atr=atrH)

        # ---------- every 15 minute candle: lifecycle + entries
        if fDir != 0:
            bear = fDir == -1
            if (bear and h[i] >= fA) or ((not bear) and l[i] <= fA):
                lastAI = fAI
                end_fib(i, "cancel")          # A touched
                fDir = 0
            elif fLocked and i > fLockBar and ((bear and l[i] <= fB) or ((not bear) and h[i] >= fB)):
                lastAI = fAI
                end_fib(i, "tp")              # B touched after lock
                fDir = 0
            else:
                if not fLocked:
                    if (bear and l[i] < fB) or ((not bear) and h[i] > fB):
                        fB = l[i] if bear else h[i]
                        fBI = hIdx + 1
                        cur["B"] = fB; cur["B_t"] = int(t[i])
                    halfP = fB + (fA - fB) * 0.5
                    if (bear and h[i] >= halfP) or ((not bear) and l[i] <= halfP):
                        fLocked = True
                        fLockBar = i
                        pbExt = h[i] if bear else l[i]
                        cur["lock_i"] = i; cur["lock_t"] = int(t[i])
                else:
                    pbExt = max(pbExt, h[i]) if bear else min(pbExt, l[i])
                if fLocked:
                    L05 = fB + (fA - fB) * 0.5
                    L618 = fB + (fA - fB) * 0.618
                    L786 = fB + (fA - fB) * 0.786
                    dirC = (c[i] < o[i]) if bear else (c[i] > o[i])
                    t05 = (h[i] >= L05) if bear else (l[i] <= L05)
                    k05 = (c[i] < L05) if bear else (c[i] > L05)
                    t786 = (h[i] >= L786) if bear else (l[i] <= L786)
                    k786 = (c[i] < L786) if bear else (c[i] > L786)
                    e05 = dirC and t05 and k05
                    e786 = dirC and t786 and k786 and not e05
                    if e05 or e786:
                        cur["nsig"] += 1
                        signals.append(dict(i=i, t=int(t[i]), fib=cur["id"], n=cur["nsig"], bear=bear,
                                            level="0.5" if e05 else "0.786", close=c[i], high=h[i], low=l[i],
                                            fB=fB, fA=fA, L618=L618, pbExt=pbExt, atr=atrH,
                                            lock_i=fLockBar, htf=(0 if htf is None else float(htf[i]))))
    if cur is not None:
        cur["end_i"] = n - 1; cur["end_t"] = int(t[n - 1]); cur["reason"] = "active"; cur["B"] = fB
        fibs.append(cur)
    return fibs, signals, hours


# ------------------------------------------------------------------ trade simulation
def simulate(signals, df, stop_type, exit_type, cost, tick, since_ns, base=15):
    o = df["open"].values; h = df["high"].values; l = df["low"].values
    t = df.index.values.astype("datetime64[ns]").astype("int64")
    n = len(df)
    out = []
    busy_until = -1
    for s in signals:
        if s["t"] < since_ns or s["i"] < busy_until:
            continue
        i = s["i"]; bear = s["bear"]; close = s["close"]
        sgn = -1 if bear else 1
        if stop_type == "Tight":
            stp = s["high"] if bear else s["low"]
        else:
            stp = max(s["L618"], s["pbExt"]) if bear else min(s["L618"], s["pbExt"])
        rk = abs(stp - close)
        distB = abs(close - s["fB"])
        if not (rk > tick and distB > 0):
            continue
        mult = 2.0 if exit_type == "2R" else 2.5
        if exit_type == "Full B":
            tg = s["fB"]
        else:
            tg = close + sgn * mult * rk if distB >= mult * rk else s["fB"]
        j0 = i + 1
        j1 = min(n, j0 + 6000)
        if j0 >= n:
            continue
        hh = h[j0:j1]; ll = l[j0:j1]
        if bear:
            hit_stop = hh >= stp; hit_tg = ll <= tg
        else:
            hit_stop = ll <= stp; hit_tg = hh >= tg
        either = hit_stop | hit_tg
        if not either.any():
            continue                               # never resolved (data ended)
        k = int(np.argmax(either))
        j = j0 + k
        if hit_stop[k]:
            px = max(o[j], stp) if bear else min(o[j], stp)
            outcome = "SL"
        else:
            px = min(o[j], tg) if bear else max(o[j], tg)
            outcome = "TP"
        pnl = sgn * (px - close)
        busy_until = j
        tt = pd.Timestamp(s["t"], tz="UTC")
        out.append(dict(fib=s["fib"], dir="SELL" if bear else "BUY", level=s["level"], entry_n=s["n"],
                        entry_time=tt, entry=close, stop=stp, target=tg, risk=rk,
                        exit_time=pd.Timestamp(int(t[j]), tz="UTC"), exit=px, outcome=outcome,
                        R_gross=pnl / rk, R_net=(pnl - cost) / rk,
                        hold_hours=(j - i) * base / 60.0,
                        session=session_of(tt.hour), weekday=tt.day_name(),
                        fib_range_atr=abs(s["fA"] - s["fB"]) / s["atr"],
                        risk_atr=rk / s["atr"],
                        hours_since_lock=(i - s["lock_i"]) * base / 60.0,
                        htf_align=int((bear and s.get("htf", 0) < 0) or ((not bear) and s.get("htf", 0) > 0))))
    return pd.DataFrame(out)


def stats(tr):
    if tr is None or len(tr) == 0:
        return dict(trades=0, win_pct=np.nan, avg_R=np.nan, total_R=np.nan, avg_R_nocost=np.nan,
                    profit_factor=np.nan, max_drawdown_R=np.nan)
    r = tr["R_net"]
    gp = r[r > 0].sum(); gl = -r[r < 0].sum()
    eq = r.cumsum()
    return dict(trades=len(tr), win_pct=round((tr["outcome"] == "TP").mean() * 100, 1),
                avg_R=round(r.mean(), 3), total_R=round(r.sum(), 1),
                avg_R_nocost=round(tr["R_gross"].mean(), 3),
                profit_factor=round(gp / gl, 2) if gl > 0 else np.nan,
                max_drawdown_R=round((eq.cummax() - eq).max(), 1))


# ------------------------------------------------------------------ fib viewer (html)
VIEWER = """<!doctype html><html><head><meta charset="utf-8"><title>%(title)s</title>
<script src="https://cdn.plot.ly/plotly-2.35.2.min.js"></script>
<style>body{font-family:Segoe UI,Arial;background:#111;color:#ddd;margin:8px}
select,button{font-size:16px;padding:6px;background:#222;color:#fff;border:1px solid #555}
#c{height:82vh}</style></head><body>
<b>%(title)s</b> &nbsp; times are Indian time (IST). Use the arrow keys, or the buttons, to go through every fib.<br>
<select id="f" style="max-width:70%%"></select>
<button onclick="go(-1)">&larr; Previous</button><button onclick="go(1)">Next &rarr;</button>
<div id="info" style="margin:6px 0"></div><div id="c"></div>
<script>
const H=%(hours)s, F=%(fibs)s;
const sel=document.getElementById('f');
F.forEach((f,i)=>{const o=document.createElement('option');o.value=i;o.text=f.label;sel.add(o)});
function go(d){let i=+sel.value+d;if(i<0||i>=F.length)return;sel.value=i;draw();}
document.addEventListener('keydown',e=>{if(e.key=='ArrowRight')go(1);if(e.key=='ArrowLeft')go(-1)});
sel.onchange=draw;
function draw(){
 const f=F[+sel.value];
 const a=Math.max(0,f.a_idx-12), b=Math.min(H.length,f.end_idx+8);
 const s=H.slice(a,b);
 const tr={type:'candlestick',x:s.map(x=>x[0]),open:s.map(x=>x[1]),high:s.map(x=>x[2]),low:s.map(x=>x[3]),close:s.map(x=>x[4]),
  increasing:{line:{color:'#26a69a'}},decreasing:{line:{color:'#ef5350'}},name:'1h'};
 const x0=f.a_t, x1=f.end_t, sh=[], an=[];
 const lv=[0,0.236,0.382,0.5,0.618,0.786,1];
 lv.forEach(l=>{const p=f.B+(f.A-f.B)*l;
   sh.push({type:'line',x0:x0,x1:x1,y0:p,y1:p,line:{color:(l==0.5||l==0.618)?'#ffd54f':'#888',width:(l==0.5||l==0.618)?2:1,dash:'dot'}});
   an.push({x:x1,y:p,text:l+'  '+p.toFixed(f.dec),showarrow:false,xanchor:'left',font:{color:'#ccc',size:11}});});
 an.push({x:f.a_t,y:f.A,text:'A',showarrow:true,ay:f.dir<0?-30:30,font:{color:'#fff'}});
 an.push({x:f.b_t,y:f.B,text:'B',showarrow:true,ay:f.dir<0?30:-30,font:{color:'#fff'}});
 const mk={type:'scatter',mode:'markers+text',x:f.trades.map(t=>t.t),y:f.trades.map(t=>t.p),
  text:f.trades.map(t=>t.txt),textposition:'top center',
  marker:{size:12,symbol:f.trades.map(t=>t.dir=='SELL'?'triangle-down':'triangle-up'),color:f.trades.map(t=>t.R>0?'#00e676':'#ff5252')},name:'entries'};
 Plotly.newPlot('c',[tr,mk],{paper_bgcolor:'#111',plot_bgcolor:'#111',font:{color:'#ddd'},shapes:sh,annotations:an,
  xaxis:{rangeslider:{visible:false},type:'category',nticks:12,tickangle:-30},yaxis:{side:'right'},margin:{l:30,r:80,t:10,b:60}, showlegend:false});
 document.getElementById('info').innerText=f.label+'   |   '+f.note;
}
sel.value=0;draw();
</script></body></html>"""


def build_viewer(name, fibs, hours, trades_focus, path, dec):
    ist = "Asia/Kolkata"
    htimes = pd.to_datetime([x[0] for x in hours], unit="ns", utc=True).tz_convert(ist).strftime("%Y-%m-%d %H:%M")
    H = [[htimes[i], x[1], x[2], x[3], x[4]] for i, x in enumerate(hours)]
    hstart = np.array([x[0] for x in hours])

    def fmt(ns):
        return pd.Timestamp(int(ns), tz="UTC").tz_convert(ist).strftime("%Y-%m-%d %H:%M")

    def hidx(ns):  # index of hour candle containing ns
        return int(max(0, min(len(hours) - 1, np.searchsorted(hstart, ns, side="right") - 1)))

    def snap(ns):  # x position on the category axis = the hour candle label
        return htimes[hidx(ns)]

    out = []
    tf = trades_focus
    for f in fibs:
        tr = []
        if tf is not None and len(tf):
            sub = tf[tf["fib"] == f["id"]]
            for _, r in sub.iterrows():
                ns = r["entry_time"].value
                tr.append(dict(t=snap(ns), p=float(r["entry"]), dir=r["dir"], R=float(r["R_net"]),
                               txt=f'{r["level"]} #{r["entry_n"]} {r["R_net"]:+.1f}R'))
        side = "SELL" if f["dir"] == -1 else "BUY"
        res = {"cancel": "A touched (cancelled)", "tp": "B reached (finished)",
               "ended": "structure turned (ended, no trade)", "active": "still active"}[f["reason"]]
        locked = "locked" if f["lock_t"] else "never reached 0.5"
        net = sum(t["R"] for t in tr)
        label = f'#{f["id"]} {side} {fmt(f["start_t"])} - {res}' + (f' - {len(tr)} trades {net:+.1f}R' if tr else "")
        note = f'A={f["A"]:.{dec}f}  B={f["B"]:.{dec}f}  {locked}   entries taken: {len(tr)}'
        out.append(dict(label=label, note=note, dir=f["dir"], A=f["A"], B=f["B"], dec=dec,
                        a_t=snap(f["A_t"]), b_t=snap(f["B_t"]), end_t=snap(f["end_t"]),
                        a_idx=hidx(f["A_t"]), end_idx=hidx(f["end_t"]), trades=tr))
    html = VIEWER % dict(title=f"{name} - every fib the strategy plotted", hours=json.dumps(H),
                         fibs=json.dumps(out))
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(html)


# ------------------------------------------------------------------ main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--years", type=float, default=1.0, help="how many years back (default 1)")
    ap.add_argument("--markets", default="all", help="comma list, e.g. XAUUSD,EURUSD (default all)")
    ap.add_argument("--focus", default="Tight 2R", help="setup used for the session tables and fib viewer")
    ap.add_argument("--refresh", action="store_true", help="download the data again")
    ap.add_argument("--tf", type=int, default=60, help="fib/structure candle in minutes: 15, 30, 60, 120, 240 (default 60)")
    ap.add_argument("--base", type=int, default=15, help="entry candle in minutes: 5 or 15 (default 15)")
    ap.add_argument("--rev", type=int, default=15, help="reversal in tenths of ATR (15 = 1.5)")
    ap.add_argument("--out", default="results_swing_fib")
    a = ap.parse_args()

    here = os.path.dirname(os.path.abspath(__file__))
    out_dir = os.path.join(here, a.out)
    data_dir = os.path.join(here, "results_swing_fib", "data")   # shared price cache
    os.makedirs(data_dir, exist_ok=True)
    os.makedirs(out_dir, exist_ok=True)
    names = list(MARKETS) if a.markets == "all" else [x.strip().upper() for x in a.markets.split(",")]

    all_tr, all_fibs, overview, sess_rows = [], [], [], []
    for name in names:
        print(f"\n=== {name} ===")
        try:
            df = load_market(name, a.years, data_dir, a.refresh, a.base)
        except Exception as ex:  # noqa
            print(f"  could not get data for {name}: {ex}")
            continue
        if len(df) < 2000:
            print("  not enough data, skipped")
            continue
        _, cost, tick = MARKETS[name][0], MARKETS[name][1], MARKETS[name][2]
        since_ns = int((df.index[0] + pd.Timedelta(days=WARMUP_DAYS)).value)
        fibs, sigs, hours = run_fibs(df, a.rev, 14, a.tf)
        fibs = [f for f in fibs if f["start_t"] >= since_ns]
        cnt = pd.Series([f["reason"] for f in fibs]).value_counts().to_dict()
        print(f"  period {df.index[0]:%Y-%m-%d} to {df.index[-1]:%Y-%m-%d}"
              f" | fibs {len(fibs)}: finished(B reached) {cnt.get('tp',0)}, ended {cnt.get('ended',0)},"
              f" cancelled {cnt.get('cancel',0)}, active {cnt.get('active',0)}")
        focus_tr = None
        for stp, ex in VARIANTS:
            vname = f"{stp} {ex}"
            tr = simulate(sigs, df, stp, ex, cost, tick, since_ns, a.base)
            if len(tr):
                tr.insert(0, "variant", vname)
                tr.insert(0, "market", name)
                all_tr.append(tr)
            st = stats(tr)
            overview.append(dict(market=name, setup=vname, **st))
            if vname == a.focus:
                focus_tr = tr
                if len(tr):
                    g = tr.groupby("session")
                    for sname, sub in g:
                        sess_rows.append(dict(market=name, setup=vname, session=sname, **stats(sub)))
        for f in fibs:
            all_fibs.append(dict(market=name, fib=f["id"], direction="SELL" if f["dir"] == -1 else "BUY",
                                 start_IST=pd.Timestamp(f["start_t"], tz="UTC").tz_convert("Asia/Kolkata").tz_localize(None),
                                 A=f["A"], B=f["B"], locked=f["lock_t"] is not None, result=f["reason"],
                                 entries_signalled=f["nsig"]))
        dec = 2 if tick >= 0.01 else (3 if tick >= 0.001 else 5)
        build_viewer(name, fibs, hours, focus_tr, os.path.join(out_dir, f"fibs_{name}.html"), dec)

    if not overview:
        print("\nNo results. Check your internet connection and run again.")
        return
    ov = pd.DataFrame(overview)
    se = pd.DataFrame(sess_rows)
    trades = pd.concat(all_tr, ignore_index=True) if all_tr else pd.DataFrame()

    # winners vs losers (focus setup)
    wl = pd.DataFrame()
    if len(trades):
        ft = trades[trades["variant"] == a.focus].copy()
        feats = ["entry_n", "fib_range_atr", "risk_atr", "hours_since_lock", "hold_hours"]
        ft["level_0.786"] = (ft["level"] == "0.786").astype(int)
        feats.append("level_0.786")
        rows = []
        for m, g in list(ft.groupby("market")) + [("ALL", ft)]:
            for fe in feats:
                rows.append(dict(market=m, feature=fe,
                                 winners_avg=round(g.loc[g.outcome == "TP", fe].mean(), 2),
                                 losers_avg=round(g.loc[g.outcome == "SL", fe].mean(), 2)))
        wl = pd.DataFrame(rows)
        ent = ft.groupby(["market", "entry_n"]).apply(lambda x: pd.Series(stats(x))).reset_index()
        lev = ft.groupby(["market", "level"]).apply(lambda x: pd.Series(stats(x))).reset_index()
        dr = ft.groupby(["market", "dir"]).apply(lambda x: pd.Series(stats(x))).reset_index()
        wd = ft.groupby(["market", "weekday"]).apply(lambda x: pd.Series(stats(x))).reset_index()
    else:
        ent = lev = dr = wd = pd.DataFrame()

    xl = os.path.join(out_dir, "swing_fib_results.xlsx")
    with pd.ExcelWriter(xl) as w:
        ov.to_excel(w, sheet_name="Overview all setups", index=False)
        se.to_excel(w, sheet_name="By session", index=False)
        lev.to_excel(w, sheet_name="By entry level", index=False)
        ent.to_excel(w, sheet_name="By entry number", index=False)
        dr.to_excel(w, sheet_name="By direction", index=False)
        wd.to_excel(w, sheet_name="By weekday", index=False)
        wl.to_excel(w, sheet_name="Winners vs losers", index=False)
        if len(trades):
            t2 = trades.copy()
            for col in ("entry_time", "exit_time"):
                t2[col] = t2[col].dt.tz_convert("Asia/Kolkata").dt.tz_localize(None)
            t2.to_excel(w, sheet_name="All trades", index=False)
        pd.DataFrame(all_fibs).to_excel(w, sheet_name="All fibs", index=False)
    if len(trades):
        t2.to_csv(os.path.join(out_dir, "all_trades.csv"), index=False)

    pd.set_option("display.width", 200)
    print("\n\n==================  RESULTS  (R = multiples of the risk, spread cost already subtracted)  ==================")
    for m in ov["market"].unique():
        print(f"\n{m}")
        print(ov[ov.market == m].drop(columns="market").to_string(index=False))
    if len(se):
        print(f"\n\n==========  BY SESSION  ({a.focus})  ==========")
        for m in se["market"].unique():
            print(f"\n{m}")
            print(se[se.market == m][["session", "trades", "win_pct", "avg_R", "total_R", "profit_factor"]].to_string(index=False))
    print(f"\n\nFiles are in: {out_dir}")
    print("  swing_fib_results.xlsx  -> everything in tabs")
    print("  fibs_<MARKET>.html      -> open in Chrome to see every fib on a chart and check by eye")


if __name__ == "__main__":
    main()
