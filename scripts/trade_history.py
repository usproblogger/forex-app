"""Trades as games: every trade setup is one row, scored by each method, graded W/L on later candles.

Run after build_snapshot.py (same workflow). Reads out/hourly, out/intraday, out/macro.json, out/cot.json,
out/calendar.json, event history, data/costs.json and data/trades_real.json. Writes:
  out/trades.json         simulated + real trades with per-method scores, composite edge and result
  out/trade_context.json  live-only context scores frozen the first time each open trade is seen

Simulated: replays the stored hourly candles one closed hour at a time. A signal at hour i uses only candles up
to and including hour i; entry is that hour's close plus the FOREX.com typical spread (buys pay it, sells give it
up); stop and target come from the hourly ATR at that hour; grading uses only later candles. Target first = W,
stop first = L, both inside the same hour = L. One open trade per pair per method at a time.
Real: data/trades_real.json, graded from prices after the time the trade was seen open.
"""
import bisect, json, os, sys, time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from strategies import atr_series, sma_series, rsi_series

CHI = ZoneInfo("America/Chicago")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "out")
NOW = time.time()
METHODS = ("bos_retest", "trend_pullback", "mean_reversion")
CONTEXT = ("trend_4h", "rate_gap", "positioning", "news_tone", "event_risk")
LIVE_ONLY = ("rate_gap", "positioning", "news_tone")
STOP_ATR, TARGET_ATR = 1.5, 3.0


def jload(path, default=None):
    try:
        return json.load(open(path))
    except Exception:
        return default


def clamp(x, a=0.0, b=100.0):
    return max(a, min(b, x))


def chi(ts):
    return datetime.fromtimestamp(ts, CHI).strftime("%Y-%m-%d %H:%M")


costs = (jload(os.path.join(ROOT, "data", "costs.json"), {}) or {}).get("pairs", {})
macro = jload(os.path.join(OUT, "macro.json"), {}) or {}
cot = (jload(os.path.join(OUT, "cot.json"), {}) or {}).get("currencies", {})
calendar = (jload(os.path.join(OUT, "calendar.json"), {}) or {}).get("events", [])
evh = (jload(os.path.join(OUT, "event_history.json")) or jload(os.path.join(ROOT, "data", "event_history.json"), {}) or {}).get("events", {})
frozen = jload(os.path.join(OUT, "trade_context.json"), {}) or {}

# high-impact release times per currency: past ones from event history, this week's from the calendar
EVENTS = {}
for ev in evh.values():
    for o in ev.get("occurrences", []):
        EVENTS.setdefault(ev["currency"], set()).add(int(o["time"]))
for e in calendar:
    if e.get("impact") == "High" and e.get("currency"):
        EVENTS.setdefault(e["currency"], set()).add(int(e["time"]))
EVENTS = {k: sorted(v) for k, v in EVENTS.items()}


def candles(sym):
    """Closed hourly candles: 2y hourly file, extended with hours built from 15-minute candles."""
    raw = sym.replace("/", "")
    h = jload(os.path.join(OUT, "hourly", raw + ".json"))
    if not h:
        return []
    cut = min(NOW, h.get("fetched") or NOW)
    c = []
    for t, o, hi, lo, cl in zip(h["t"], h["o"], h["h"], h["l"], h["c"]):
        b = t // 3600 * 3600
        if b + 3600 > cut:
            continue  # hour still forming when fetched
        if c and c[-1]["t"] == b:
            x = c[-1]; x["h"] = max(x["h"], hi); x["l"] = min(x["l"], lo); x["c"] = cl
        else:
            c.append({"t": b, "o": o, "h": hi, "l": lo, "c": cl})
    i = jload(os.path.join(OUT, "intraday", raw + ".json"))
    if i and c:
        last_t = max(i["t"]) if i["t"] else 0
        extra = []
        for t, o, hi, lo, cl in zip(i["t"], i["o"], i["h"], i["l"], i["c"]):
            b = t // 3600 * 3600
            if b <= c[-1]["t"]:
                continue
            if extra and extra[-1]["t"] == b:
                x = extra[-1]; x["h"] = max(x["h"], hi); x["l"] = min(x["l"], lo); x["c"] = cl
            else:
                extra.append({"t": b, "o": o, "h": hi, "l": lo, "c": cl})
        c += [x for x in extra if x["t"] + 3600 <= min(NOW, last_t + 900)]
    return c


def structure_signals(c, L=2):
    """Break of structure, then a retest within 12 candles. Returns (side, retest_idx, level, break_idx)."""
    n = len(c); last_h = last_l = None; out = []
    def rng(i):
        k0 = max(0, i - 13); return sum(c[k]["h"] - c[k]["l"] for k in range(k0, i + 1)) / (i + 1 - k0)
    for i in range(n):
        p = i - L
        if p >= L:
            if all(c[p]["h"] > c[p - k]["h"] and c[p]["h"] >= c[p + k]["h"] for k in range(1, L + 1)):
                last_h = (p, c[p]["h"])
            if all(c[p]["l"] < c[p - k]["l"] and c[p]["l"] <= c[p + k]["l"] for k in range(1, L + 1)):
                last_l = (p, c[p]["l"])
        if last_h and c[i]["c"] > last_h[1]:
            lvl = last_h[1]
            for j in range(i + 1, min(n, i + 12)):
                if c[j]["l"] <= lvl + 0.25 * rng(j) and c[j]["c"] >= lvl: out.append(("buy", j, lvl, i)); break
                if c[j]["c"] < lvl: break
            last_h = None
        elif last_l and c[i]["c"] < last_l[1]:
            lvl = last_l[1]
            for j in range(i + 1, min(n, i + 12)):
                if c[j]["h"] >= lvl - 0.25 * rng(j) and c[j]["c"] <= lvl: out.append(("sell", j, lvl, i)); break
                if c[j]["c"] > lvl: break
            last_l = None
    return out


def method_signals(c, ind):
    """{index: {side: {method: score}}}; every score uses candles up to that index only."""
    atr, s20, s50, rsi = ind["atr"], ind["s20"], ind["s50"], ind["rsi"]
    sig = {}
    def add(i, side, m, score):
        sig.setdefault(i, {}).setdefault(side, {})[m] = int(round(clamp(score)))
    for side, j, lvl, i in structure_signals(c):
        a = atr[j]
        if not a:
            continue
        brk = abs(c[i]["c"] - lvl) / a
        add(j, side, "bos_retest", 40 + 40 * min(1, brk / 1.0) + 20 * (1 - min(1, (j - i) / 12)))
    for i in range(51, len(c)):
        a = atr[i]
        if not a or s50[i] is None or s20[i] is None or s20[i - 1] is None:
            continue
        x, px = c[i], c[i - 1]
        if s20[i] > s50[i] and x["l"] <= s20[i] < x["c"] and px["l"] > s20[i - 1]:
            add(i, "buy", "trend_pullback", 40 + 40 * min(1, (s20[i] - s50[i]) / a / 3) + 20 * min(1, (x["c"] - s20[i]) / (0.5 * a)))
        elif s20[i] < s50[i] and x["h"] >= s20[i] > x["c"] and px["h"] < s20[i - 1]:
            add(i, "sell", "trend_pullback", 40 + 40 * min(1, (s50[i] - s20[i]) / a / 3) + 20 * min(1, (s20[i] - x["c"]) / (0.5 * a)))
        if rsi[i] is not None and rsi[i - 1] is not None:
            if rsi[i] < 25 <= rsi[i - 1]:
                add(i, "buy", "mean_reversion", 40 + 30 * min(1, (25 - rsi[i]) / 10) + 30 * min(1, (s20[i] - x["c"]) / a / 3))
            elif rsi[i] > 75 >= rsi[i - 1]:
                add(i, "sell", "mean_reversion", 40 + 30 * min(1, (rsi[i] - 75) / 10) + 30 * min(1, (x["c"] - s20[i]) / a / 3))
    return sig


def trend4h_lookup(c):
    """Returns f(ts) -> 'up'/'down'/'sideways'/None using 4h candles that closed at or before ts."""
    bars = []
    for x in c:
        b = x["t"] // 14400 * 14400
        if bars and bars[-1]["t"] == b:
            bars[-1]["c"] = x["c"]
        else:
            bars.append({"t": b, "c": x["c"]})
    closes = [b["c"] for b in bars]
    a20, a50 = sma_series(closes, 20), sma_series(closes, 50)
    ends = [b["t"] + 14400 for b in bars]
    state = []
    for k, b in enumerate(bars):
        if a50[k] is None:
            state.append(None)
        else:
            state.append("up" if b["c"] > a20[k] > a50[k] else "down" if b["c"] < a20[k] < a50[k] else
                         "lean_up" if b["c"] > a50[k] else "lean_down")
    def f(ts):
        k = bisect.bisect_right(ends, ts) - 1
        return state[k] if k >= 0 else None
    return f


def trend_score(st, buy):
    if st is None:
        return None
    s = {"up": 85, "lean_up": 62, "lean_down": 38, "down": 15}[st]
    return s if buy else 100 - s


def event_score(ccys, ts):
    """Higher = calmer: no big scheduled release for either currency soon after the entry."""
    best = None
    for cc in ccys:
        ts_list = EVENTS.get(cc, [])
        k = bisect.bisect_left(ts_list, ts - 3600)
        if k < len(ts_list):
            d = ts_list[k] - ts
            best = d if best is None else min(best, d)
    if not EVENTS:
        return None
    if best is None or best > 24 * 3600:
        return 90
    if best > 4 * 3600:
        return 65
    if best > 3600:
        return 40
    return 15


def mget(section, ccy):
    return macro.get(section, {}).get("currencies", {}).get(ccy)


def live_context(sym, buy):
    """Context that only exists as of now (no stored history): rate gap, positioning, news tone."""
    b, q = sym.split("/")
    out = {}
    yb, yq = mget("yields_2y", b), mget("yields_2y", q)
    rb, rq = mget("rates", b), mget("rates", q)
    gap = (yb["yield"] - yq["yield"]) if yb and yq else (rb["rate"] - rq["rate"]) if rb and rq else None
    if gap is not None:
        out["rate_gap"] = clamp(50 + 15 * gap * (1 if buy else -1), 5, 95)
    parts = []
    cb, cq = cot.get(b), cot.get(q)
    if cb and cq and cb.get("cot_index_52w") is not None and cq.get("cot_index_52w") is not None:
        d = cb["cot_index_52w"] - cq["cot_index_52w"]
        parts.append(clamp(50 + 0.4 * d * (1 if buy else -1)))
    rt = macro.get("retail", {}).get("pairs", {}).get(sym)
    if rt and rt.get("long_pct") is not None:
        parts.append(clamp(50 + (50 - rt["long_pct"]) * (1 if buy else -1)))
    if parts:
        out["positioning"] = sum(parts) / len(parts)
    nb, nq = mget("news", b), mget("news", q)
    if nb and nq and nb.get("score") is not None and nq.get("score") is not None:
        out["news_tone"] = clamp(50 + (nb["score"] - nq["score"]) / 4 * (1 if buy else -1))
    return {k: int(round(v)) for k, v in out.items()}


def composite(scores, n_methods):
    m = [scores[k] for k in METHODS if scores.get(k) is not None]
    x = [scores[k] for k in CONTEXT if scores.get(k) is not None]
    if not m and not x:
        return None
    if m and x:
        v = 0.6 * sum(m) / len(m) + 0.4 * sum(x) / len(x)
    else:
        v = sum(m or x) / len(m or x)
    return int(round(clamp(v + 4 * max(0, n_methods - 1))))


def grade(c, start, buy, stop, tgt):
    """First candle from index start where stop or target is touched. Returns (result, exit_ts) or ('Open', None)."""
    for k in range(start, len(c)):
        x = c[k]
        hs = x["l"] <= stop if buy else x["h"] >= stop
        ht = x["h"] >= tgt if buy else x["l"] <= tgt
        if hs:
            return "L", x["t"] + 3600
        if ht:
            return "W", x["t"] + 3600
    return "Open", None


def ptxt(v, pip):
    return round(v, 3 if pip == 0.01 else 5)


# ---------------- simulated ----------------
live_pairs = jload(os.path.join(OUT, "live.json"), {}).get("pairs", {})
hourly_dir = os.path.join(OUT, "hourly")
pairs = sorted(f[:3] + "/" + f[3:6] for f in os.listdir(hourly_dir) if f.endswith(".json")) if os.path.isdir(hourly_dir) else []
pairs = [p for p in pairs if costs.get(p, {}).get("typical_spread") is not None]
sim = []; CANDLES = {}; T4 = {}
for sym in pairs:
    c = candles(sym)
    if len(c) < 300:
        continue
    CANDLES[sym] = c
    base, quote = sym.split("/")
    pip = 0.01 if quote == "JPY" else 0.0001
    spread = costs[sym]["typical_spread"] * pip
    closes = [x["c"] for x in c]
    ind = {"atr": atr_series(c), "s20": sma_series(closes, 20), "s50": sma_series(closes, 50), "rsi": rsi_series(closes)}
    t4 = trend4h_lookup(c); T4[sym] = t4
    sig = method_signals(c, ind)
    busy_until = {m: -1 for m in METHODS}   # candle index where that method's open trade closed
    for i in sorted(sig):
        if not ind["atr"][i]:
            continue
        for side, ms in sig[i].items():
            free = {m: s for m, s in ms.items() if busy_until[m] is not None and i > busy_until[m]}
            if not free:
                continue
            buy = side == "buy"; a = ind["atr"][i]
            entry = c[i]["c"] + (spread if buy else -spread)
            stop = entry - STOP_ATR * a if buy else entry + STOP_ATR * a
            tgt = entry + TARGET_ATR * a if buy else entry - TARGET_ATR * a
            res, exit_ts = grade(c, i + 1, buy, stop, tgt)
            opened = c[i]["t"] + 3600
            if res == "Open":
                for m in free: busy_until[m] = None
            else:
                k_exit = next(k for k in range(i + 1, len(c)) if c[k]["t"] + 3600 == exit_ts)
                for m in free: busy_until[m] = k_exit
            scores = dict(free)
            scores["trend_4h"] = trend_score(t4(opened), buy)
            scores["event_risk"] = event_score((base, quote), opened)
            sim.append({"id": f"S|{sym}|{side}|{opened}", "src": "Simulated", "pair": sym, "side": "Buy" if buy else "Sell",
                        "entry": ptxt(entry, pip), "stop": ptxt(stop, pip), "target": ptxt(tgt, pip),
                        "opened": opened, "opened_chicago": chi(opened), "by": sorted(free), "scores": scores,
                        "result": res, "closed": exit_ts, "closed_chicago": chi(exit_ts) if exit_ts else None,
                        "r": 2.0 if res == "W" else -1.0 if res == "L" else None})

# ---------------- real ----------------
real_src = jload(os.path.join(ROOT, "data", "trades_real.json"), {}) or {}
real = []
for t in real_src.get("trades", []):
    sym = t["pair"]; buy = t["side"].lower() == "buy"
    base, quote = sym.split("/")
    pip = 0.01 if quote == "JPY" else 0.0001
    opened = int(datetime.strptime(t["opened_chicago"], "%Y-%m-%d %H:%M").replace(tzinfo=CHI).timestamp())
    row = {"id": "R|" + str(t.get("id")), "src": "Real", "pair": sym, "side": "Buy" if buy else "Sell", "entry": t["entry"],
           "stop": t.get("stop"), "target": t.get("target"), "opened": opened, "opened_chicago": chi(opened),
           "opened_note": t.get("opened_note"), "by": [], "scores": {}, "result": "Open", "closed": None, "closed_chicago": None}
    c = CANDLES.get(sym) or candles(sym)
    # which methods fired the same way in the 24 hours up to the open time (candles up to then only)
    if c:
        k_open = bisect.bisect_right([x["t"] + 3600 for x in c], opened) - 1
        if k_open > 60:
            cc = c[:k_open + 1]
            closes = [x["c"] for x in cc]
            ind = {"atr": atr_series(cc), "s20": sma_series(closes, 20), "s50": sma_series(closes, 50), "rsi": rsi_series(closes)}
            sig = method_signals(cc, ind)
            for i in range(max(0, k_open - 23), k_open + 1):
                for m, s in sig.get(i, {}).get("buy" if buy else "sell", {}).items():
                    row["scores"][m] = max(s, row["scores"].get(m, 0))
            row["by"] = sorted(row["scores"])
            t4 = T4.get(sym) or trend4h_lookup(c)
            row["scores"]["trend_4h"] = trend_score(t4(opened), buy)
    row["scores"]["event_risk"] = event_score((base, quote), opened)
    manual = (t.get("result") or "Open").upper()
    if manual in ("W", "L"):
        row["result"] = manual
        if t.get("closed_chicago"):
            ct = int(datetime.strptime(t["closed_chicago"], "%Y-%m-%d %H:%M").replace(tzinfo=CHI).timestamp())
            row["closed"] = ct; row["closed_chicago"] = chi(ct)
        row["graded_by"] = "Hark (FOREX.com)"
    elif t.get("stop") and t.get("target"):
        # grade from 15-minute candles after the open time, hourly candles before the 15-minute window
        i15 = jload(os.path.join(OUT, "intraday", sym.replace("/", "") + ".json")) or {"t": []}
        first15 = i15["t"][0] if i15["t"] else 1e12
        g = [x for x in (c or []) if x["t"] >= opened and x["t"] < first15]
        g += [{"t": t15, "o": o, "h": h, "l": l, "c": cl, "len": 900} for t15, o, h, l, cl in zip(i15["t"], i15["o"], i15["h"], i15["l"], i15["c"]) if t15 >= opened]
        for x in g:
            hs = x["l"] <= t["stop"] if buy else x["h"] >= t["stop"]
            ht = x["h"] >= t["target"] if buy else x["l"] <= t["target"]
            if hs or ht:
                row["result"] = "L" if hs else "W"
                ct = x["t"] + x.get("len", 3600); row["closed"] = ct; row["closed_chicago"] = chi(ct)
                row["graded_by"] = "prices (Yahoo, mid); confirm on FOREX.com"
                break
    if row["result"] in ("W", "L") and t.get("stop") and t.get("target"):
        risk = abs(t["entry"] - t["stop"])
        row["r"] = round(abs(t["target"] - t["entry"]) / risk, 2) if row["result"] == "W" and risk else -1.0
    real.append(row)

# ---------------- live-only context, frozen when an open trade is first seen ----------------
keep = {}
for row in sim + real:
    if row["id"] in frozen:
        fz = frozen[row["id"]]
    elif row["result"] == "Open":
        fz = {"as_of": int(NOW), **live_context(row["pair"], row["side"] == "Buy")}
    else:
        fz = None
    if fz:
        keep[row["id"]] = fz
        for k in LIVE_ONLY:
            if fz.get(k) is not None:
                row["scores"][k] = fz[k]
        row["context_as_of"] = chi(fz["as_of"])
for row in sim + real:
    row["composite"] = composite(row["scores"], len(row["by"]))


def record(rows):
    w = sum(1 for r in rows if r["result"] == "W"); l = sum(1 for r in rows if r["result"] == "L")
    return {"w": w, "l": l, "open": sum(1 for r in rows if r["result"] == "Open"),
            "win_rate": round(100 * w / (w + l), 1) if w + l else None,
            "net_r": round(sum(r.get("r") or 0 for r in rows if r["result"] in ("W", "L")), 1)}


graded_sim = [r for r in sim if r["result"] != "Open"]
summary = {
    "simulated": {**record(sim), "trades": len(sim),
                  "from": min((r["opened_chicago"] for r in sim), default=None), "to": max((r["opened_chicago"] for r in sim), default=None),
                  "by_method": {m: record([r for r in sim if m in r["by"]]) for m in METHODS},
                  "by_composite": {b: record([r for r in sim if r["composite"] is not None and lo <= r["composite"] < hi])
                                   for b, lo, hi in (("70+", 70, 101), ("60-69", 60, 70), ("50-59", 50, 60), ("under 50", 0, 50))}},
    "real": {**record(real), "trades": len(real)},
}
for r in sim + real:
    r.pop("opened", None); r.pop("closed", None)
json.dump(keep, open(os.path.join(OUT, "trade_context.json"), "w"), separators=(",", ":"))
rules = {"stop_atr": STOP_ATR, "target_atr": TARGET_ATR, "costs": "FOREX.com typical spread (data/costs.json)"}
# trades.json: what the page needs first (open trades, real trades, the latest graded ones);
# trades_history.json: every graded simulated trade in compact rows, loaded on demand
open_sim = [r for r in sim if r["result"] == "Open"]
recent = sorted(graded_sim, key=lambda r: r["opened_chicago"], reverse=True)[:1500]
json.dump({"generated": int(NOW), "generated_chicago": chi(NOW), "summary": summary, "rules": rules,
           "real": real, "simulated_open": open_sim, "simulated_recent": recent, "simulated_graded_total": len(graded_sim)},
          open(os.path.join(OUT, "trades.json"), "w"), separators=(",", ":"))
COLS = ["pair", "side", "entry", "stop", "target", "opened_chicago", "by", *METHODS, *CONTEXT, "composite", "result", "closed_chicago"]
rows = [[r["pair"], r["side"], r["entry"], r["stop"], r["target"], r["opened_chicago"], ",".join(r["by"]),
         *[r["scores"].get(k) for k in METHODS + CONTEXT], r["composite"], r["result"], r["closed_chicago"]] for r in graded_sim]
json.dump({"generated": int(NOW), "cols": COLS, "rows": rows}, open(os.path.join(OUT, "trades_history.json"), "w"), separators=(",", ":"))
s = summary["simulated"]
print(f"trades: simulated {s['trades']} ({s['w']}-{s['l']}, open {s['open']}, {s['from']} to {s['to']}); real {len(real)} "
      f"({summary['real']['w']}-{summary['real']['l']}, open {summary['real']['open']})")
