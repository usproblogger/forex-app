"""Daily strategy backtests with ATR stops, costs, and walk-forward.

Every trade: entry at the signal day's close, stop = k x ATR(14), target = 2 x stop (carry: no target,
exits when the trend turns), 30-day time exit (carry 60), spread deducted, nightly rollover added
using today's FOREX.com rollover (past rollover is unknown, so treat that part as an estimate).
"""
from datetime import datetime, timezone

KS = (1.0, 1.5, 2.0)
YEAR = 365 * 86400

def atr_series(c, n=14):
    out = [None] * len(c); trs = []
    for i in range(1, len(c)):
        trs.append(max(c[i]["h"] - c[i]["l"], abs(c[i]["h"] - c[i - 1]["c"]), abs(c[i]["l"] - c[i - 1]["c"])))
        if len(trs) >= n:
            out[i] = sum(trs[-n:]) / n
    return out

def sma_series(v, n):
    out = [None] * len(v); s = 0.0
    for i, x in enumerate(v):
        s += x
        if i >= n: s -= v[i - n]
        if i >= n - 1: out[i] = s / n
    return out

def rsi_series(v, n=14):
    out = [None] * len(v)
    if len(v) <= n: return out
    g = l = 0.0
    for i in range(1, n + 1):
        ch = v[i] - v[i - 1]; g += max(ch, 0); l += max(-ch, 0)
    ag, al = g / n, l / n
    out[n] = 100 if al == 0 else 100 - 100 / (1 + ag / al)
    for i in range(n + 1, len(v)):
        ch = v[i] - v[i - 1]
        ag = (ag * (n - 1) + max(ch, 0)) / n; al = (al * (n - 1) + max(-ch, 0)) / n
        out[i] = 100 if al == 0 else 100 - 100 / (1 + ag / al)
    return out

def signals(name, c, ind, retests=None, carry_dir=0):
    """Returns list of (index, 'buy'|'sell')."""
    s20, s50, rsi = ind["s20"], ind["s50"], ind["rsi"]
    out = []
    if name == "bos_retest":
        return [(i, d) for d, i, _ in (retests or [])]
    for i in range(51, len(c)):
        if s50[i] is None or s20[i] is None:
            continue
        if name == "trend_pullback":
            # 20/50 cross sets the trend; buy when price dips to the 20 SMA and closes back above it (mirror for sells)
            if s20[i] > s50[i] and c[i]["l"] <= s20[i] < c[i]["c"] and c[i - 1]["l"] > s20[i - 1]:
                out.append((i, "buy"))
            elif s20[i] < s50[i] and c[i]["h"] >= s20[i] > c[i]["c"] and c[i - 1]["h"] < s20[i - 1]:
                out.append((i, "sell"))
        elif name == "mean_reversion":
            if rsi[i] is not None and rsi[i - 1] is not None:
                if rsi[i] < 25 <= rsi[i - 1]: out.append((i, "buy"))
                elif rsi[i] > 75 >= rsi[i - 1]: out.append((i, "sell"))
        elif name == "carry":
            up = c[i]["c"] > s50[i]; was = c[i - 1]["c"] > s50[i - 1]
            if carry_dir > 0 and up and not was: out.append((i, "buy"))
            if carry_dir < 0 and not up and was: out.append((i, "sell"))
    return out

def simulate(name, c, ind, sigs, k, pip, spread, roll_l, roll_s, upq, start=0, end=None):
    end = len(c) if end is None else end
    atr, s20, s50 = ind["atr"], ind["s20"], ind["s50"]
    res = []; busy = -1
    max_hold = 60 if name == "carry" else 30
    for i, d in sigs:
        if i < start or i >= end - 1 or i <= busy or atr[i] is None:
            continue
        buy = d == "buy"; e = c[i]["c"]; sl = k * atr[i]
        stop = e - sl if buy else e + sl
        tgt = None if name == "carry" else (e + 2 * sl if buy else e - 2 * sl)
        r = None; x = None
        for j in range(i + 1, min(len(c), i + 1 + max_hold)):
            if (c[j]["l"] <= stop) if buy else (c[j]["h"] >= stop):
                r = -1.0; x = j; break
            if tgt is not None and ((c[j]["h"] >= tgt) if buy else (c[j]["l"] <= tgt)):
                r = 2.0; x = j; break
            if name == "mean_reversion" and s20[j] is not None and ((c[j]["c"] >= s20[j]) if buy else (c[j]["c"] <= s20[j])):
                r = (c[j]["c"] - e) * (1 if buy else -1) / sl; x = j; break
            if name == "carry" and s50[j] is not None and ((c[j]["c"] < s50[j]) if buy else (c[j]["c"] > s50[j])):
                r = (c[j]["c"] - e) * (1 if buy else -1) / sl; x = j; break
        if r is None:
            x = min(len(c) - 1, i + max_hold)
            if x <= i: break
            r = (c[x]["c"] - e) * (1 if buy else -1) / sl
        r -= (spread or 0) * pip / sl
        if upq:
            roll = (roll_l if buy else roll_s) or 0.0
            r += roll * (c[x]["t"] - c[i]["t"]) / 86400 / (sl * 10000 * upq)
        res.append(r); busy = x
    return stats(res)

def stats(res):
    if not res:
        return {"trades": 0}
    eq = peak = dd = 0.0; streak = worst = 0
    for r in res:
        eq += r; peak = max(peak, eq); dd = max(dd, peak - eq)
        streak = streak + 1 if r <= 0 else 0; worst = max(worst, streak)
    return {"trades": len(res), "win_rate": round(sum(1 for r in res if r > 0) / len(res), 3), "net_r": round(sum(res), 2),
            "avg_r": round(sum(res) / len(res), 3), "max_losing_streak": worst, "max_drawdown_r": round(dd, 2)}

def run_all(c, pip, spread, roll_l, roll_s, upq, retests, carry_dir):
    if len(c) < 300:
        return None
    closes = [x["c"] for x in c]
    ind = {"atr": atr_series(c), "s20": sma_series(closes, 20), "s50": sma_series(closes, 50), "rsi": rsi_series(closes)}
    t0, tend = c[0]["t"], c[-1]["t"]
    def idx_at(t):
        for i, x in enumerate(c):
            if x["t"] >= t: return i
        return len(c)
    one_year = idx_at(tend - YEAR); two_year = idx_at(tend - 2 * YEAR)
    out = {}
    for name in ("bos_retest", "trend_pullback", "mean_reversion", "carry"):
        sigs = signals(name, c, ind, retests, carry_dir)
        if name == "carry":
            if not carry_dir:
                out[name] = {"note": "No rate gap, no carry side."}; continue
            out[name] = {"side": "buy" if carry_dir > 0 else "sell",
                         "note": "Uses today's rate gap and rollover, tested on the last 2 years only (past gaps were different, so no walk-forward).",
                         "by_stop_last_2y": {f"{k}xATR": simulate(name, c, ind, sigs, k, pip, spread, roll_l, roll_s, upq, start=two_year) for k in KS}}
            continue
        full = {f"{k}xATR": simulate(name, c, ind, sigs, k, pip, spread, roll_l, roll_s, upq) for k in KS}
        last1 = {f"{k}xATR": simulate(name, c, ind, sigs, k, pip, spread, roll_l, roll_s, upq, start=one_year) for k in KS}
        # walk-forward: pick k on 2 years, trade it on the next year
        wins = []; oos = []; y = 0
        while t0 + (y + 3) * YEAR <= tend + YEAR * 0.5:
            a, b, e = idx_at(t0 + y * YEAR), idx_at(t0 + (y + 2) * YEAR), idx_at(t0 + (y + 3) * YEAR)
            if b >= len(c) - 5: break
            best = None
            for k in KS:
                st = simulate(name, c, ind, sigs, k, pip, spread, roll_l, roll_s, upq, start=a, end=b)
                if st["trades"] >= 3 and (best is None or st["net_r"] > best[1]["net_r"]):
                    best = (k, st)
            if best:
                t = simulate(name, c, ind, sigs, best[0], pip, spread, roll_l, roll_s, upq, start=b, end=e)
                wins.append({"test_from": datetime.fromtimestamp(c[b]["t"], timezone.utc).strftime("%Y-%m-%d"), "stop": f"{best[0]}xATR", **t})
                if t["trades"]: oos.append(t)
            y += 1
        n = sum(w["trades"] for w in oos)
        total = {"trades": n, "net_r": round(sum(w["net_r"] for w in oos), 2),
                 "win_rate": round(sum(w["win_rate"] * w["trades"] for w in oos) / n, 3) if n else None,
                 "max_losing_streak": max([w["max_losing_streak"] for w in oos], default=0),
                 "max_drawdown_r_worst_year": max([w["max_drawdown_r"] for w in oos], default=0)}
        out[name] = {"by_stop_full_history": full, "by_stop_last_1y": last1, "walk_forward": {"windows": wins, "out_of_sample": total}}
    cands = [(n, v["walk_forward"]["out_of_sample"]) for n, v in out.items() if "walk_forward" in v]
    cands = [(n, o) for n, o in cands if o["trades"] >= 10 and o["net_r"] > 0]
    best = max(cands, key=lambda x: x[1]["net_r"], default=None)
    return {"rules": __doc__.strip().replace("\n", " "), "strategies": out,
            "best_strategy_now": {"name": best[0], "out_of_sample": best[1]} if best else None,
            "best_note": "Only set when a strategy made money out-of-sample with 10+ trades."}
