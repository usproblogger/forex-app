"""Build per-pair snapshot JSON (run after fetch_fx.py, same workflow).

Adds to out/:
  daily/<PAIR>.json      1y daily OHLC from Yahoo (refreshed every 6h)
  calendar.json          this week's economic calendar from Forex Factory (refreshed hourly)
  snapshot/<PAIR>.json   one file per pair: price, trend, RSI, ATR, levels, pivots, BoS,
                         spread + rollover, next news, backtest win rate
  snapshot/index.json    one-line summary of every pair
"""
import json, os, time, math, urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
import sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import strategies
CHI = ZoneInfo("America/Chicago")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "out")
for d in ("daily", "snapshot"):
    os.makedirs(os.path.join(OUT, d), exist_ok=True)
NOW = time.time()
UA = {"User-Agent": "Mozilla/5.0"}

live = json.load(open(os.path.join(OUT, "live.json")))
pairs = sorted(live["pairs"].keys())
costs_path = os.path.join(ROOT, "data", "costs.json")
costs = json.load(open(costs_path)) if os.path.exists(costs_path) else {}

def get_json(url, timeout=20):
    return json.load(urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout))

def age(path):
    """Seconds since the file's own 'fetched'/'updated' stamp (file mtimes reset on checkout)."""
    try:
        j = json.load(open(path))
        return NOW - (j.get("fetched") or j.get("updated") or 0)
    except Exception:
        return 1e12

def sig(x):
    return None if x is None else float(f"{x:.6g}")

# ---------- daily candles (every 6h) ----------
def fetch_daily(sym):
    raw = sym.replace("/", "")
    path = os.path.join(OUT, "daily", raw + ".json")
    try:
        if json.load(open(path)).get("range") == "10y" and age(path) < 6 * 3600:
            return
    except Exception:
        pass
    try:
        d = get_json(f"https://query1.finance.yahoo.com/v8/finance/chart/{raw}=X?interval=1d&range=10y")["chart"]["result"][0]
        q = d["indicators"]["quote"][0]
        rows = [(t, o, h, l, c) for t, o, h, l, c in zip(d["timestamp"], q["open"], q["high"], q["low"], q["close"]) if None not in (o, h, l, c)]
        json.dump({"fetched": int(NOW), "range": "10y", "t": [r[0] for r in rows], "o": [sig(r[1]) for r in rows], "h": [sig(r[2]) for r in rows],
                   "l": [sig(r[3]) for r in rows], "c": [sig(r[4]) for r in rows]}, open(path, "w"), separators=(",", ":"))
    except Exception as e:
        print("daily failed", sym, e)

with ThreadPoolExecutor(max_workers=6) as ex:
    list(ex.map(fetch_daily, pairs))

# ---------- calendar (hourly; Forex Factory asks for light use) ----------
cal_path = os.path.join(OUT, "calendar.json")
if age(cal_path) > 3500:
    try:
        ev = get_json("https://nfs.faireconomy.media/ff_calendar_thisweek.json")
        events = []
        for e in ev:
            try:
                ts = int(datetime.fromisoformat(e["date"]).timestamp())
            except Exception:
                continue
            events.append({"time": ts, "currency": e.get("country"), "title": e.get("title"), "impact": e.get("impact"),
                           "forecast": e.get("forecast", ""), "previous": e.get("previous", ""), "actual": e.get("actual", "")})
        json.dump({"updated": int(NOW), "source": "Forex Factory", "events": sorted(events, key=lambda x: x["time"])},
                  open(cal_path, "w"), separators=(",", ":"))
    except Exception as e:
        print("calendar failed", e)
calendar = json.load(open(cal_path))["events"] if os.path.exists(cal_path) else []

# ---------- CFTC Commitments of Traders (weekly; refresh every 12h) ----------
COT_CODES = {"EUR": "099741", "GBP": "096742", "JPY": "097741", "CHF": "092741", "CAD": "090741",
             "AUD": "232741", "NZD": "112741", "MXN": "095741", "ZAR": "122741", "USD": "098662"}
cot_path = os.path.join(OUT, "cot.json")
if age(cot_path) > 12 * 3600:
    try:
        codes = ",".join("'" + c + "'" for c in COT_CODES.values())
        q = ("https://publicreporting.cftc.gov/resource/6dca-aqww.json?$select=cftc_contract_market_code,report_date_as_yyyy_mm_dd,"
             "noncomm_positions_long_all,noncomm_positions_short_all,open_interest_all&$where=cftc_contract_market_code%20in(" + codes +
             ")&$order=report_date_as_yyyy_mm_dd%20DESC&$limit=700")
        rows = get_json(q, timeout=40)
        by = {}
        for r in rows:
            by.setdefault(r["cftc_contract_market_code"], []).append(r)
        cot = {}
        for ccy, code in COT_CODES.items():
            rs = sorted(by.get(code, []), key=lambda r: r["report_date_as_yyyy_mm_dd"])[-53:]
            if len(rs) < 2:
                continue
            nets = [int(r["noncomm_positions_long_all"]) - int(r["noncomm_positions_short_all"]) for r in rs]
            L, S = int(rs[-1]["noncomm_positions_long_all"]), int(rs[-1]["noncomm_positions_short_all"])
            lo, hi = min(nets), max(nets)
            cot[ccy] = {"report_date": rs[-1]["report_date_as_yyyy_mm_dd"][:10], "net_speculative": nets[-1],
                        "change_week": nets[-1] - nets[-2], "spec_pct_long": round(100 * L / (L + S), 1) if L + S else None,
                        "cot_index_52w": round(100 * (nets[-1] - lo) / (hi - lo), 1) if hi > lo else None,
                        "open_interest": int(rs[-1]["open_interest_all"])}
        json.dump({"updated": int(NOW), "source": "CFTC Legacy Futures-only (non-commercial = speculators)", "currencies": cot},
                  open(cot_path, "w"), separators=(",", ":"))
    except Exception as e:
        print("cot failed", e)
COT = json.load(open(cot_path))["currencies"] if os.path.exists(cot_path) else {}

# ---------- indicators ----------
def candles_from(d):
    return [{"t": t, "o": o, "h": h, "l": l, "c": c} for t, o, h, l, c in zip(d["t"], d["o"], d["h"], d["l"], d["c"])]

def sma(vals, n):
    return sum(vals[-n:]) / n if len(vals) >= n else None

def rsi(closes, n=14):
    if len(closes) <= n:
        return None
    gains = losses = 0.0
    for i in range(1, n + 1):
        ch = closes[i] - closes[i - 1]
        gains += max(ch, 0); losses += max(-ch, 0)
    ag, al = gains / n, losses / n
    for i in range(n + 1, len(closes)):
        ch = closes[i] - closes[i - 1]
        ag = (ag * (n - 1) + max(ch, 0)) / n
        al = (al * (n - 1) + max(-ch, 0)) / n
    return 100.0 if al == 0 else 100 - 100 / (1 + ag / al)

def atr(c, n=14):
    if len(c) <= n:
        return None
    trs = [max(c[i]["h"] - c[i]["l"], abs(c[i]["h"] - c[i - 1]["c"]), abs(c[i]["l"] - c[i - 1]["c"])) for i in range(1, len(c))]
    return sum(trs[-n:]) / n

def structure(c, L=2):
    """Same rules as the page: pivot swings, BoS on close beyond last swing, retest within 12 candles."""
    n = len(c); last_h = last_l = None; bos = []; retests = []; highs = []; lows = []
    def rng(i):
        k0 = max(0, i - 13); return sum(c[k]["h"] - c[k]["l"] for k in range(k0, i + 1)) / (i + 1 - k0)
    for i in range(n):
        p = i - L
        if p >= L:
            if all(c[p]["h"] > c[p - k]["h"] and c[p]["h"] >= c[p + k]["h"] for k in range(1, L + 1)):
                last_h = (p, c[p]["h"]); highs.append(last_h)
            if all(c[p]["l"] < c[p - k]["l"] and c[p]["l"] <= c[p + k]["l"] for k in range(1, L + 1)):
                last_l = (p, c[p]["l"]); lows.append(last_l)
        if last_h and c[i]["c"] > last_h[1]:
            lvl = last_h[1]; bos.append(("bull", i, lvl))
            for j in range(i + 1, min(n, i + 12)):
                if c[j]["l"] <= lvl + 0.25 * rng(j) and c[j]["c"] >= lvl: retests.append(("buy", j, lvl)); break
                if c[j]["c"] < lvl: break
            last_h = None
        elif last_l and c[i]["c"] < last_l[1]:
            lvl = last_l[1]; bos.append(("bear", i, lvl))
            for j in range(i + 1, min(n, i + 12)):
                if c[j]["h"] >= lvl - 0.25 * rng(j) and c[j]["c"] <= lvl: retests.append(("sell", j, lvl)); break
                if c[j]["c"] > lvl: break
            last_l = None
    return bos, retests, highs, lows

def backtest(c, pip, sl_pips, tp_pips, spread_pips=0.0, roll_long=0.0, roll_short=0.0, usd_per_quote=None, max_hold=30):
    """Results in R after costs: spread (pips) and nightly rollover (USD per 10k units)."""
    risk_usd_10k = sl_pips * pip * 10000 * usd_per_quote if usd_per_quote else None
    sl, tp = sl_pips * pip, tp_pips * pip
    cost_r = spread_pips / sl_pips if sl_pips else 0
    _, retests, _, _ = structure(c)
    busy = -1; res = []
    for d, idx, _ in retests:
        if idx <= busy or idx >= len(c) - 1:
            continue
        e = c[idx]["c"]; buy = d == "buy"
        stop = e - sl if buy else e + sl; tgt = e + tp if buy else e - tp
        r = None; k_exit = None
        for k in range(idx + 1, min(len(c), idx + 1 + max_hold)):
            if (c[k]["l"] <= stop) if buy else (c[k]["h"] >= stop): r = -1; k_exit = k; break
            if (c[k]["h"] >= tgt) if buy else (c[k]["l"] <= tgt): r = tp_pips / sl_pips; k_exit = k; break
        if r is None:
            k_exit = idx + max_hold
            if k_exit >= len(c): break
            r = (c[k_exit]["c"] - e) * (1 if buy else -1) / sl
        nights = (c[k_exit]["t"] - c[idx]["t"]) / 86400
        roll = (roll_long if buy else roll_short) or 0.0
        roll_r = (roll * nights / risk_usd_10k) if risk_usd_10k else 0.0
        res.append(r - cost_r + roll_r); busy = k_exit
    if not res:
        return None
    return {"trades": len(res), "win_rate": round(sum(1 for r in res if r > 0) / len(res), 3),
            "avg_r": round(sum(res) / len(res), 3), "net_r": round(sum(res), 2)}

def pips(x, pip):
    return None if x is None else round(x / pip, 1)

# ---------- macro, watch levels, alerts ----------
try:
    MACRO = json.load(open(os.path.join(OUT, "macro.json")))
except Exception:
    MACRO = {}
def mget(section, ccy):
    return MACRO.get(section, {}).get("currencies", {}).get(ccy)
try:
    WATCH = json.load(open(os.path.join(ROOT, "data", "watch_levels.json")))["levels"]
except Exception:
    WATCH = {}

def load_c(folder, sym):
    p = os.path.join(OUT, folder, sym.replace("/", "") + ".json")
    return candles_from(json.load(open(p))) if os.path.exists(p) else []

def resample(c, secs):
    out = []
    for x in c:
        b = x["t"] // secs
        if out and out[-1]["t"] // secs == b:
            out[-1]["h"] = max(out[-1]["h"], x["h"]); out[-1]["l"] = min(out[-1]["l"], x["l"]); out[-1]["c"] = x["c"]
        else:
            out.append(dict(x))
    return out

SESS = [("Asia", 0, 7), ("London", 7, 13), ("New York", 13, 21), ("Late NY", 21, 24)]
def hourly_stats(hc, pip, spread):
    """BoS-retest on 1h candles: stop 1.5x ATR(14), target 3x ATR, 48-bar time exit, spread deducted. Grouped by entry hour (UTC)."""
    if len(hc) < 500:
        return None
    trs = [0] + [max(hc[i]["h"] - hc[i]["l"], abs(hc[i]["h"] - hc[i - 1]["c"]), abs(hc[i]["l"] - hc[i - 1]["c"])) for i in range(1, len(hc))]
    _, retests, _, _ = structure(hc)
    busy = -1; trades = []
    for d, idx, _ in retests:
        if idx <= busy or idx < 15 or idx >= len(hc) - 1:
            continue
        a = sum(trs[idx - 13:idx + 1]) / 14
        if a <= 0:
            continue
        e = hc[idx]["c"]; buy = d == "buy"; sl = 1.5 * a; tp = 3 * a
        stop = e - sl if buy else e + sl; tgt = e + tp if buy else e - tp
        r = None
        for k in range(idx + 1, min(len(hc), idx + 49)):
            if (hc[k]["l"] <= stop) if buy else (hc[k]["h"] >= stop): r = -1.0; break
            if (hc[k]["h"] >= tgt) if buy else (hc[k]["l"] <= tgt): r = 2.0; break
        if r is None:
            k = min(len(hc) - 1, idx + 48); r = (hc[k]["c"] - e) * (1 if buy else -1) / sl
        r -= (spread or 0) * pip / sl
        trades.append((datetime.fromtimestamp(hc[idx]["t"], timezone.utc).hour, r)); busy = k
    if not trades:
        return None
    def agg(rs):
        return {"trades": len(rs), "win_rate": round(sum(1 for r in rs if r > 0) / len(rs), 3), "avg_r": round(sum(rs) / len(rs), 3)} if rs else {"trades": 0}
    return {"method": "1h BoS retest, stop 1.5x ATR, target 3x ATR, 48h max, spread deducted; hours UTC",
            "from": datetime.fromtimestamp(hc[0]["t"], timezone.utc).strftime("%Y-%m-%d"),
            "all": agg([r for _, r in trades]),
            "by_session": {n: agg([r for h, r in trades if a <= h < b]) for n, a, b in SESS},
            "by_hour_utc": {str(h): agg([r for hh, r in trades if hh == h]) for h in range(24)}}

GRID = [(sl, sl * rr) for sl in (20, 30, 50, 80) for rr in (1, 1.5, 2, 3)]
def walk_forward(dc, pip, spread, rl, rs, upq):
    """Pick the best stop/target on 2 years, trade it blind on the next year; roll forward a year at a time."""
    yr = 365 * 86400
    if len(dc) < 800:
        return None
    t0 = dc[0]["t"]; tend = dc[-1]["t"]; out = []; k = 0
    while t0 + (k + 2) * yr < tend:
        tr = [x for x in dc if t0 + k * yr <= x["t"] < t0 + (k + 2) * yr]
        te = [x for x in dc if t0 + (k + 2) * yr - 60 * 86400 <= x["t"] < t0 + (k + 3) * yr]  # 60-day warm-up for swings
        best = None
        for sl, tp in GRID:
            b = backtest(tr, pip, sl, tp, spread, rl, rs, upq)
            if b and b["trades"] >= 5 and (best is None or b["net_r"] > best[2]["net_r"]):
                best = (sl, tp, b)
        if best:
            t = backtest(te, pip, best[0], best[1], spread, rl, rs, upq) or {"trades": 0}
            out.append({"test_year_from": datetime.fromtimestamp(t0 + (k + 2) * yr, timezone.utc).strftime("%Y-%m-%d"),
                        "chosen_stop": best[0], "chosen_target": best[1], "in_sample_net_r": best[2]["net_r"], "out_of_sample": t})
        k += 1
    oos = [w["out_of_sample"] for w in out if w["out_of_sample"].get("trades")]
    n = sum(w["trades"] for w in oos)
    return {"method": "daily BoS retest; train 2y, test next 1y, roll yearly; costs included", "windows": out,
            "out_of_sample_total": {"trades": n, "net_r": round(sum(w["net_r"] for w in oos), 2),
                                    "win_rate": round(sum(w["win_rate"] * w["trades"] for w in oos) / n, 3) if n else None}}

# correlation of daily returns (last 60 days) between all pairs
def rets(sym):
    p = os.path.join(OUT, "daily", sym.replace("/", "") + ".json")
    if not os.path.exists(p):
        return {}
    d = json.load(open(p)); t, c = d["t"][-61:], d["c"][-61:]
    return {datetime.fromtimestamp(t[i], timezone.utc).strftime("%Y-%m-%d"): c[i] / c[i - 1] - 1 for i in range(1, len(c))}
RET = {s: rets(s) for s in pairs}
def corr(a, b):
    ks = sorted(set(RET[a]) & set(RET[b]))
    if len(ks) < 30:
        return None
    x = [RET[a][k] for k in ks]; y = [RET[b][k] for k in ks]
    mx, my = sum(x) / len(x), sum(y) / len(y)
    sx = math.sqrt(sum((v - mx) ** 2 for v in x)); sy = math.sqrt(sum((v - my) ** 2 for v in y))
    return round(sum((x[i] - mx) * (y[i] - my) for i in range(len(x))) / (sx * sy), 2) if sx and sy else None
MAJ = ["EUR/USD", "GBP/USD", "AUD/USD", "NZD/USD", "USD/JPY", "USD/CHF", "USD/CAD", "EUR/JPY", "GBP/JPY", "AUD/JPY", "EUR/GBP", "AUD/NZD"]
MAJ = [m for m in MAJ if m in RET]
json.dump({"generated": int(NOW), "window": "60 daily returns", "pairs": MAJ,
           "matrix": [[1.0 if a == b else corr(a, b) for b in MAJ] for a in MAJ]},
          open(os.path.join(OUT, "correlation.json"), "w"), separators=(",", ":"))

# price alerts set in data/alerts.json; fired ones are written to out/alerts_fired.json (the workflow opens a GitHub issue)
try:
    ALERTS = json.load(open(os.path.join(ROOT, "data", "alerts.json"))).get("alerts", [])
except Exception:
    ALERTS = []
try:
    FIRED_OLD = json.load(open(os.path.join(OUT, "alerts_state.json")))
except Exception:
    FIRED_OLD = {}
fired_now = []
try:
    EVH = json.load(open(os.path.join(OUT, "event_history.json")))["events"]
except Exception:
    try:
        EVH = json.load(open(os.path.join(ROOT, "data", "event_history.json")))["events"]
    except Exception:
        EVH = {}

summary = []; dropped = []
for sym in pairs:
    base, quote = sym.split("/")
    pip = 0.01 if quote == "JPY" else 0.0001
    lp = live["pairs"][sym]
    price = lp["price"]
    snap = {"pair": sym, "generated": int(NOW), "generated_chicago": datetime.fromtimestamp(NOW, CHI).strftime("%Y-%m-%d %H:%M %Z"), "price": price, "price_time": lp.get("time"),
            "change_pct_today": round((price / lp["prevClose"] - 1) * 100, 3) if lp.get("prevClose") else None}
    dpath = os.path.join(OUT, "daily", sym.replace("/", "") + ".json")
    ipath = os.path.join(OUT, "intraday", sym.replace("/", "") + ".json")
    dc_all = candles_from(json.load(open(dpath))) if os.path.exists(dpath) else []
    dc = dc_all[-260:]
    ic = candles_from(json.load(open(ipath))) if os.path.exists(ipath) else []
    # hourly from 15m
    hc2y = load_c("hourly", sym)
    hc = hc2y[-600:] if hc2y else resample(ic, 3600)
    h4 = resample(hc2y[-1200:], 4 * 3600) if hc2y else []
    pass
    cost = costs.get("pairs", {}).get(sym, {})
    spread = cost.get("typical_spread")
    def usd_per(ccy):
        if ccy == "USD": return 1.0
        if f"USD/{ccy}" in live["pairs"]: return 1 / live["pairs"][f"USD/{ccy}"]["price"]
        if f"{ccy}/USD" in live["pairs"]: return live["pairs"][f"{ccy}/USD"]["price"]
        return None
    upq = usd_per(quote)
    if dc:
        closes = [x["c"] for x in dc]
        s20, s50, s200 = sma(closes, 20), sma(closes, 50), sma(closes, 200)
        def trend(cs):
            if len(cs) < 50: return None
            a20, a50 = sma([x["c"] for x in cs], 20), sma([x["c"] for x in cs], 50)
            last = cs[-1]["c"]
            return "up" if last > a20 > a50 else "down" if last < a20 < a50 else "sideways"
        bos, _, highs, lows = structure(dc)
        prev = dc[-2] if len(dc) > 1 else dc[-1]
        P = (prev["h"] + prev["l"] + prev["c"]) / 3
        res_lv = sorted({round(l, 6) for _, l in highs[-12:] if l > price})[:3]
        sup_lv = sorted({round(l, 6) for _, l in lows[-12:] if l < price}, reverse=True)[:3]
        last_bos = bos[-1] if bos else None
        snap.update({
            "trend": {"daily": trend(dc), "4h": trend(h4) if h4 else None, "1h": trend(hc), "15m": trend(ic)},
            "sma": {"20": sig(s20), "50": sig(s50), "200": sig(s200)},
            "rsi14_daily": round(rsi(closes), 1) if rsi(closes) else None,
            "rsi14_1h": round(rsi([x["c"] for x in hc]), 1) if rsi([x["c"] for x in hc]) else None,
            "atr14_pips": {"daily": pips(atr(dc), pip), "1h": pips(atr(hc), pip)},
            "high_52w": max(x["h"] for x in dc[-252:]), "low_52w": min(x["l"] for x in dc[-252:]),
            "pivots_daily": {"P": sig(P), "R1": sig(2 * P - prev["l"]), "S1": sig(2 * P - prev["h"]),
                             "R2": sig(P + prev["h"] - prev["l"]), "S2": sig(P - (prev["h"] - prev["l"]))},
            "resistance": res_lv, "support": sup_lv,
            "last_bos_daily": {"direction": last_bos[0], "date": datetime.fromtimestamp(dc[last_bos[1]]["t"], timezone.utc).strftime("%Y-%m-%d"),
                               "level": sig(last_bos[2])} if last_bos else None,

        })
    rb0, rq0 = mget("rates", base), mget("rates", quote)
    gap = (rb0["rate"] - rq0["rate"]) if rb0 and rq0 else 0
    carry_dir = 1 if gap >= 0.25 else -1 if gap <= -0.25 else 0
    if dc_all:
        _, rt_all, _, _ = structure(dc_all)
        snap["strategies_daily"] = strategies.run_all(dc_all, pip, spread or 0, cost.get("rollover_long"), cost.get("rollover_short"), upq, rt_all, carry_dir)
        snap["best_strategy_now"] = (snap["strategies_daily"] or {}).get("best_strategy_now")
        snap["daily_history_from"] = datetime.fromtimestamp(dc_all[0]["t"], timezone.utc).strftime("%Y-%m-%d")
    # event reactions (1h and 24h after each event, from the 2-year hourly candles)
    if hc2y:
        reac = {}
        tl = [x["t"] for x in hc2y]
        import bisect
        for key, ev in EVH.items():
            if ev["currency"] not in (base, quote):
                continue
            rows = []
            for o in ev["occurrences"][-16:]:
                i0 = bisect.bisect_right(tl, o["time"] - 3600) - 1   # last full hour that closed before the release
                if i0 < 1 or tl[i0] < o["time"] - 4 * 3600:
                    continue
                p0 = hc2y[i0]["c"]
                def after(h):
                    j = bisect.bisect_left(tl, o["time"] + h * 3600)
                    return hc2y[j]["c"] if j < len(hc2y) and tl[j] - (o["time"] + h * 3600) < 4 * 3600 else None
                a1, a24 = after(1), after(24)
                rows.append({"date": datetime.fromtimestamp(o["time"], CHI).strftime("%Y-%m-%d %H:%M CT"), "actual": o["actual"], "forecast": o["forecast"],
                             "vs_forecast": o["vs_forecast"], "move_1h_pips": pips(a1 - p0, pip) if a1 else None,
                             "move_24h_pips": pips(a24 - p0, pip) if a24 else None})
            def avg(rs, f):
                v = [r[f] for r in rs if r[f] is not None]
                return {"n": len(v), "avg_pips": round(sum(v) / len(v), 1) if v else None, "avg_abs_pips": round(sum(abs(x) for x in v) / len(v), 1) if v else None}
            if rows:
                reac[key] = {"label": ev["label"], "events": rows,
                             "summary": {g: {"1h": avg([r for r in rows if r["vs_forecast"] == g], "move_1h_pips"), "24h": avg([r for r in rows if r["vs_forecast"] == g], "move_24h_pips")}
                                         for g in ("above", "below", "as expected")}}
        snap["event_reactions"] = {"note": "Pips moved in " + sym + " from just before the release. 'above' = actual beat forecast (for rate decisions: a bigger hike/smaller cut than expected). Hourly data covers about 2 years, so fewer than 16 events may show.", "events": reac}
    rt = MACRO.get("retail", {}).get("pairs", {}).get(sym)
    snap["retail_sentiment"] = {**rt, "source": MACRO["retail"]["source"]} if rt else None
    if hc2y:
        snap["sessions_1h"] = hourly_stats(hc2y, pip, spread)
    # rates, yields, odds, news, gauges
    rb, rq = mget("rates", base), mget("rates", quote)
    yb, yq = mget("yields_2y", base), mget("yields_2y", quote)
    snap["rates"] = {"policy": {base: rb, quote: rq},
                     "policy_diff": round(rb["rate"] - rq["rate"], 2) if rb and rq else None,
                     "yield_2y": {base: yb["yield"] if yb else None, quote: yq["yield"] if yq else None},
                     "yield_2y_spread": round(yb["yield"] - yq["yield"], 3) if yb and yq else None,
                     "next_meeting_odds": {base: mget("odds", base), quote: mget("odds", quote)},
                     "note": "Positive diff/spread = carry favors " + base + "."}
    nb, nq = mget("news", base), mget("news", quote)
    snap["news_sentiment"] = {c: ({"score": n["score"], "reading": n["reading"], "headlines": n["headlines"][:4]} if n else None)
                              for c, n in ((base, nb), (quote, nq))}
    gv = MACRO.get("gauges", {}).get("values", {}); links = MACRO.get("gauges", {}).get("links", {})
    rel = sorted(set(sum([links.get(c, []) for c in (base, quote)], [])) | {"DXY", "VIX", "SP500_futures", "gold"})
    snap["risk_gauges"] = {k: gv.get(k) for k in rel if gv.get(k)}
    wl = WATCH.get(sym, [])
    snap["watch_levels"] = [{"level": w["level"], "why": w.get("why"), "distance_pips": round((w["level"] - price) / pip, 1)} for w in wl]
    if sym in RET:
        cs = sorted(((o, corr(sym, o)) for o in RET if o != sym), key=lambda x: -abs(x[1] or 0))
        snap["most_correlated_60d"] = [{"pair": o, "corr": c} for o, c in cs[:5] if c is not None and abs(c) >= 0.6]
    # alerts
    for a in ALERTS:
        if a.get("pair") != sym:
            continue
        key = f'{sym}|{a.get("above")}|{a.get("below")}'
        recent = [x for x in ic if x["t"] >= NOW - 3 * 3600]
        hi = max([x["h"] for x in recent] + [price]); lo = min([x["l"] for x in recent] + [price])
        hit = (a.get("above") is not None and hi >= a["above"]) or (a.get("below") is not None and lo <= a["below"])
        if hit and not FIRED_OLD.get(key):
            fired_now.append({"pair": sym, "above": a.get("above"), "below": a.get("below"), "price": price, "note": a.get("note")})
        FIRED_OLD[key] = hit if hit else False
    snap["costs"] = {"typical_spread_pips": spread, "min_spread_pips": cost.get("min_spread"), "rollover_per_10k_long": cost.get("rollover_long"),
                     "rollover_per_10k_short": cost.get("rollover_short"), "as_of": costs.get("as_of"), "source": costs.get("source")}
    cb, cq = COT.get(base), COT.get(quote)
    bias = None
    if cb and cq and cb["cot_index_52w"] is not None and cq["cot_index_52w"] is not None:
        d = cb["cot_index_52w"] - cq["cot_index_52w"]
        bias = {"score": round(d, 1), "reading": ("speculators favor " + base if d > 20 else "speculators favor " + quote if d < -20 else "mixed")}
    snap["positioning"] = {"cot": {base: cb, quote: cq}, "cot_pair_bias": bias,
                           "note": "COT index 0-100 = where this week's net speculative position sits in its 52-week range. Futures data, weekly (Tuesday positions, released Friday)."}
    cur = {base, quote, "CNY" if "CNH" in (base, quote) else base}
    upcoming = [e for e in calendar if e["currency"] in cur and e["time"] >= NOW - 3600 and e["impact"] in ("High", "Medium")]
    snap["next_events"] = upcoming[:5]
    hi = [e for e in calendar if e["currency"] in cur and e["impact"] == "High" and abs(e["time"] - NOW) <= 3600]
    snap["news_lock"] = {"active": bool(hi), "rule": "No new trades within 1 hour of high-impact news",
                         "event": hi[0]["title"] if hi else None}
    json.dump(snap, open(os.path.join(OUT, "snapshot", sym.replace("/", "") + ".json"), "w"), separators=(",", ":"))
    if spread is None or snap.get("trend", {}).get("daily") is None:
        dropped.append(sym)
        continue
    bs = snap.get("best_strategy_now")
    rs_ = snap.get("retail_sentiment")
    summary.append({"pair": sym, "best_strategy": bs["name"] if bs else None, "retail_long_pct": rs_["long_pct"] if rs_ else None, "price": price, "trend_daily": snap.get("trend", {}).get("daily"),
                    "atr_daily_pips": snap.get("atr14_pips", {}).get("daily"), "spread": spread,
                    "cot_bias": bias["score"] if bias else None,
                    "trend_4h": snap.get("trend", {}).get("4h"), "rate_diff": snap["rates"]["policy_diff"],
                    "yield_2y_spread": snap["rates"]["yield_2y_spread"],
                    "news_lock": snap["news_lock"]["active"],
                    "next_high_impact": next((e["title"] + " " + datetime.fromtimestamp(e["time"], timezone.utc).strftime("%a %H:%MZ")
                                              for e in upcoming if e["impact"] == "High"), None)})
json.dump(FIRED_OLD, open(os.path.join(OUT, "alerts_state.json"), "w"))
json.dump({"generated": int(NOW), "fired": fired_now}, open(os.path.join(OUT, "alerts_fired.json"), "w"))
json.dump({"generated": int(NOW), "generated_chicago": datetime.fromtimestamp(NOW, CHI).strftime("%Y-%m-%d %H:%M %Z"),
           "note": "Only pairs FOREX.com offers (with a spread) and with daily trend data. Dropped: " + ", ".join(dropped), "pairs": summary}, open(os.path.join(OUT, "snapshot", "index.json"), "w"), separators=(",", ":"))
print("snapshots:", len(summary))
