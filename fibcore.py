"""Fib engine used by the watcher. Same rules as the TradingView indicator."""
def run_fibs(df, rev_tenths=15, atr_len=14, tf_min=60, htf=None, allow_rev=True):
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
                    if okNew and kind == 1 and (allow_rev or p0 < p2) and dC < p1 and hIdx > i0:
                        fDir = -1; fA = p0; fAI = i0; fB = extLo; fBI = extLoI; started = 1
                        bt = hours[extLoI][0]
                    elif okNew and kind == -1 and (allow_rev or p0 > p2) and dC > p1 and hIdx > i0:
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
