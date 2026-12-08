"""Macro and cross-market data for the snapshots (run before build_snapshot.py).

Writes out/macro.json:
  rates      central bank policy rates (global-rates.com, refreshed every 6h)
  yields_2y  2-year government yields (CNBC quote feed, every run)
  odds       next-meeting rate odds from Polymarket (all 8 banks) and Kalshi (Fed), every hour
  gauges     DXY, VIX, S&P 500 futures, gold, copper, iron ore, WTI oil (Yahoo, every run)
  news       recent headlines per currency with a simple tone score (Google News RSS, every 2h)
Also out/hourly/<PAIR>.json: 2 years of 1-hour candles for the 28 G10 pairs (refreshed every 6h).
"""
import json, os, re, time, html, urllib.request, urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import xml.etree.ElementTree as ET

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "out")
os.makedirs(os.path.join(OUT, "hourly"), exist_ok=True)
NOW = time.time()
UA = {"User-Agent": "Mozilla/5.0"}
G8 = ["USD", "EUR", "GBP", "JPY", "CHF", "AUD", "NZD", "CAD"]

def get(url, timeout=25):
    return urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout).read().decode("utf-8", "ignore")

def get_json(url, timeout=25):
    return json.loads(get(url, timeout))

def sig(x):
    return None if x is None else float(f"{x:.6g}")

mpath = os.path.join(OUT, "macro.json")
try:
    macro = json.load(open(mpath))
except Exception:
    macro = {}
stamps = macro.setdefault("stamps", {})

def due(key, secs):
    return NOW - stamps.get(key, 0) > secs

# ---------- policy rates ----------
BANK_ROW = {"United States": "USD", "Europe": "EUR", "United Kingdom": "GBP", "Japan": "JPY", "Switzerland": "CHF",
            "Australia": "AUD", "New Zealand": "NZD", "Canada": "CAD", "Mexico": "MXN", "South Africa": "ZAR",
            "Norway": "NOK", "Sweden": "SEK", "Poland": "PLN", "Hungary": "HUF", "Czech Republic": "CZK", "Türkiye": "TRY",
            "China": "CNY", "South Korea": "KRW", "India": "INR", "Israel": "ILS", "Denmark": "DKK", "Saudi Arabia": "SAR", "Chile": "CLP", "Brazil": "BRL"}
if due("rates", 6 * 3600):
    try:
        t = re.sub(r"<[^>]+>", "|", get("https://www.global-rates.com/en/interest-rates/central-banks/"))
        t = re.sub(r"(\s*\|\s*)+", "|", html.unescape(t))
        rates = {}
        for country, ccy in BANK_ROW.items():
            m = re.search(r"\|" + re.escape(country) + r"\|([\d.]+) %\|([\d.]+) %\|(\d\d-\d\d-\d{4})", t)
            if m:
                mm, dd, yy = m.group(3).split("-")
                rates[ccy] = {"rate": float(m.group(1)), "previous": float(m.group(2)), "last_change": f"{yy}-{mm}-{dd}"}
        if len(rates) >= 6:
            macro["rates"] = {"source": "global-rates.com", "as_of": int(NOW), "currencies": rates}
            stamps["rates"] = int(NOW)
    except Exception as e:
        print("rates failed", e)

# ---------- 2-year yields ----------
try:
    syms = {"USD": "US2Y", "EUR": "DE2Y", "GBP": "GB2Y", "JPY": "JP2Y", "CHF": "CH2Y", "AUD": "AU2Y", "NZD": "NZ2Y", "CAD": "CA2Y"}
    d = get_json("https://quote.cnbc.com/quote-html-webservice/restQuote/symbolType/symbol?symbols=" +
                 "%7C".join(syms.values()) + "&requestMethod=itv&noform=1&partnerId=2&fund=1&exthrs=1&output=json&events=1")
    back = {v: k for k, v in syms.items()}
    ys = {}
    for q in d["FormattedQuoteResult"]["FormattedQuote"]:
        try:
            ys[back[q["symbol"]]] = {"yield": float(q["last"].rstrip("%")), "change": q.get("change"), "time": q.get("last_time")}
        except Exception:
            pass
    if ys:
        macro["yields_2y"] = {"source": "CNBC (EUR uses German 2-year)", "as_of": int(NOW), "currencies": ys}
except Exception as e:
    print("yields failed", e)

# ---------- rate odds ----------
BANKS = {"USD": ("Fed decision", "fed-decision-in-"), "EUR": ("ECB interest rates", "ecb-interest-rates-"),
         "GBP": ("Bank of England decision", "bank-of-england-decision-in-"), "JPY": ("Bank of Japan decision", "bank-of-japan-decision-in-"),
         "CHF": ("Swiss National Bank decision", "swiss-national-bank-decision-in-"), "AUD": ("Reserve Bank of Australia decision", "reserve-bank-of-australia-decision-in-"),
         "NZD": ("Reserve Bank of New Zealand decision", "reserve-bank-of-new-zealand-decision-in-"), "CAD": ("Bank of Canada decision", "bank-of-canada-decision-in-")}
if due("odds", 3600):
    odds = {}
    for ccy, (q, prefix) in BANKS.items():
        try:
            d = get_json("https://gamma-api.polymarket.com/public-search?" + urllib.parse.urlencode({"q": q, "limit_per_type": 10, "events_status": "active"}))
            evs = []
            for e in d.get("events", []):
                if e.get("closed") or not e.get("slug", "").startswith(prefix):
                    continue
                end = datetime.fromisoformat(e["endDate"].replace("Z", "+00:00")).timestamp()
                if end > NOW:
                    evs.append((end, e))
            if not evs:
                continue
            end, e = min(evs, key=lambda x: x[0])
            outs = {}
            for m in e.get("markets", []):
                try:
                    outs[(m.get("groupItemTitle") or m.get("question")).strip()] = round(float(json.loads(m["outcomePrices"])[0]) * 100, 1)
                except Exception:
                    pass
            odds[ccy] = {"meeting": e.get("title"), "resolves": int(end), "polymarket_pct": outs,
                         "url": "https://polymarket.com/event/" + e["slug"]}
        except Exception as ex:
            print("polymarket failed", ccy, ex)
    try:
        d = get_json("https://api.elections.kalshi.com/trade-api/v2/events?series_ticker=KXFEDDECISION&status=open&with_nested_markets=true")
        ev = sorted(d.get("events", []), key=lambda e: e.get("strike_date") or "")[0]
        k = {}
        for m in ev.get("markets", []):
            p = m.get("last_price_dollars") or m.get("yes_bid_dollars")
            if p is not None:
                k[m.get("yes_sub_title")] = round(float(p) * 100, 1)
        odds.setdefault("USD", {})["kalshi_pct"] = k
        odds["USD"]["kalshi_event"] = ev.get("title")
    except Exception as ex:
        print("kalshi failed", ex)
    if odds:
        macro["odds"] = {"as_of": int(NOW), "note": "Market-implied odds for each bank's next decision, in percent. CME FedWatch has no free feed; Polymarket/Kalshi used.", "currencies": odds}
        stamps["odds"] = int(NOW)

# ---------- risk gauges ----------
GAUGES = {"DXY": "DX-Y.NYB", "VIX": "^VIX", "SP500_futures": "ES=F", "gold": "GC=F", "copper": "HG=F", "iron_ore": "TIO=F", "wti_oil": "CL=F"}
def gauge(item):
    name, sym = item
    try:
        d = get_json(f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(sym)}?interval=1d&range=3mo")["chart"]["result"][0]
        closes = [c for c in d["indicators"]["quote"][0]["close"] if c is not None]
        m = d["meta"]; last = m.get("regularMarketPrice") or closes[-1]
        prev = closes[-2] if len(closes) > 1 else None
        if prev and abs(last / prev - 1) > 0.2:   # thin series (iron ore) can have gaps
            prev = None
        return name, {"symbol": sym, "last": sig(last), "change_pct_1d": round((last / prev - 1) * 100, 2) if prev else None,
                      "change_pct_20d": round((last / closes[-21] - 1) * 100, 2) if len(closes) > 21 and abs(last / closes[-21] - 1) < 0.4 else None}
    except Exception as e:
        print("gauge failed", name, e); return name, None
with ThreadPoolExecutor(max_workers=7) as ex:
    g = {k: v for k, v in ex.map(gauge, GAUGES.items()) if v}
if g:
    macro["gauges"] = {"as_of": int(NOW), "source": "Yahoo Finance", "values": g,
                       "links": {"AUD": ["copper", "iron_ore"], "NZD": ["copper"], "CAD": ["wti_oil"], "JPY": ["VIX"], "CHF": ["VIX", "gold"], "USD": ["DXY"]}}

# ---------- news headlines + tone ----------
NAMES = {"USD": '"US dollar" OR "Fed" OR "greenback"', "EUR": '"euro" OR "ECB"', "GBP": '"sterling" OR "British pound" OR "Bank of England"',
         "JPY": '"yen" OR "Bank of Japan"', "CHF": '"Swiss franc" OR "SNB"', "AUD": '"Australian dollar" OR "Aussie dollar" OR "RBA"',
         "NZD": '"New Zealand dollar" OR "kiwi dollar" OR "RBNZ"', "CAD": '"Canadian dollar" OR "loonie" OR "Bank of Canada"'}
SELF = {"USD": ["dollar", "greenback", "fed", "usd"], "EUR": ["euro", "ecb", "eur"], "GBP": ["sterling", "pound", "boe", "gbp"],
        "JPY": ["yen", "boj", "jpy"], "CHF": ["franc", "snb", "chf"], "AUD": ["aussie", "australian", "rba", "aud"],
        "NZD": ["kiwi", "zealand", "rbnz", "nzd"], "CAD": ["loonie", "canadian", "boc", "cad"]}
POS = ["rise", "rises", "rising", "rose", "gain", "gains", "jumps", "jump", "climbs", "climb", "surges", "surge", "rallies", "rally", "firm", "firms",
       "strengthens", "strong", "stronger", "higher", "hawkish", "hike", "hikes", "beats", "upbeat", "recovers", "rebounds", "boost", "boosts", "high"]
NEG = ["falls", "fall", "fell", "drops", "drop", "slips", "slip", "slides", "slide", "tumbles", "slumps", "slump", "weakens", "weak", "weaker",
       "lower", "dovish", "cut", "cuts", "misses", "plunges", "sinks", "eases", "pressure", "low", "losses", "declines", "decline", "retreats"]
def tone(title, ccy):
    w = re.findall(r"[a-z]+", title.lower())
    if not any(s in w for s in SELF[ccy]):
        return 0
    return sum(1 for x in w if x in POS) - sum(1 for x in w if x in NEG)
if due("news", 2 * 3600):
    news = {}
    for ccy, q in NAMES.items():
        try:
            x = get("https://news.google.com/rss/search?" + urllib.parse.urlencode({"q": q + " when:2d", "hl": "en-US", "gl": "US", "ceid": "US:en"}))
            items = []
            for it in ET.fromstring(x).iter("item"):
                t = it.findtext("title") or ""
                try:
                    ts = int(datetime.strptime(it.findtext("pubDate"), "%a, %d %b %Y %H:%M:%S %Z").replace(tzinfo=timezone.utc).timestamp())
                except Exception:
                    ts = None
                items.append({"title": t, "url": it.findtext("link"), "time": ts, "tone": tone(t, ccy)})
            items.sort(key=lambda i: -(i["time"] or 0))
            items = items[:15]
            scored = [i["tone"] for i in items if i["tone"]]
            score = round(sum(max(-2, min(2, s)) for s in scored) / (2 * len(items)) * 100) if items else None
            news[ccy] = {"score": score, "headlines": items[:8],
                         "reading": None if score is None else "positive" if score >= 15 else "negative" if score <= -15 else "neutral"}
            time.sleep(1)
        except Exception as e:
            print("news failed", ccy, e)
    if news:
        macro["news"] = {"as_of": int(NOW), "source": "Google News headlines, last 48h",
                         "note": "Score -100..+100 from words in headlines that name the currency (rises/hawkish = +, falls/dovish = -). Rough guide only.",
                         "currencies": news}
        stamps["news"] = int(NOW)

# ---------- retail sentiment (FXSSI quick-sentiment board: average across ~9 retail brokers incl. Myfxbook, OANDA, Dukascopy) ----------
if due("retail", 1800):
    try:
        page = get("https://fxssi.com/tools/current-ratio")
        ret = {}
        for m in re.finditer(r'class="symbol">([A-Z]{6})</div>\s*<div class="ratio">\s*<div class="ratio-bar-left"\s*style="width:\s*([\d.]+)%', page):
            sym = m.group(1)[:3] + "/" + m.group(1)[3:]
            if sym not in ret:
                lp = float(m.group(2))
                ret[sym] = {"long_pct": lp, "short_pct": round(100 - lp, 1),
                            "contrarian": "sell" if lp >= 60 else "buy" if lp <= 40 else "none"}
        if ret:
            macro["retail"] = {"as_of": int(NOW), "source": "FXSSI (average of retail brokers)",
                               "note": "Contrarian: crowd 60%+ long = bearish lean, 60%+ short = bullish lean.", "pairs": ret}
            stamps["retail"] = int(NOW)
    except Exception as e:
        print("retail failed", e)

macro["updated"] = int(NOW)
json.dump(macro, open(mpath, "w"), separators=(",", ":"))

# ---------- hourly candles, 2 years, G10 pairs ----------
live = json.load(open(os.path.join(OUT, "live.json")))["pairs"]
g10 = [p for p in live if p[:3] in G8 and p[4:] in G8]
def fetch_hourly(sym):
    raw = sym.replace("/", "")
    path = os.path.join(OUT, "hourly", raw + ".json")
    try:
        if NOW - json.load(open(path)).get("fetched", 0) < 6 * 3600:
            return
    except Exception:
        pass
    try:
        d = get_json(f"https://query1.finance.yahoo.com/v8/finance/chart/{raw}=X?interval=1h&range=730d", 40)["chart"]["result"][0]
        q = d["indicators"]["quote"][0]
        rows = [(t, o, h, l, c) for t, o, h, l, c in zip(d["timestamp"], q["open"], q["high"], q["low"], q["close"]) if None not in (o, h, l, c)]
        json.dump({"fetched": int(NOW), "t": [r[0] for r in rows], "o": [sig(r[1]) for r in rows], "h": [sig(r[2]) for r in rows],
                   "l": [sig(r[3]) for r in rows], "c": [sig(r[4]) for r in rows]}, open(path, "w"), separators=(",", ":"))
    except Exception as e:
        print("hourly failed", sym, e)
with ThreadPoolExecutor(max_workers=5) as ex:
    list(ex.map(fetch_hourly, g10))
print("macro ok:", [k for k in macro if k not in ("stamps",)], "hourly pairs:", len(g10))
