"""Fetch 15-minute FX candles (last 5 days) for every pair listed in index.html.

Writes out/live.json (latest price per pair) and out/intraday/<PAIR>.json.
Source: Yahoo Finance chart API (no key needed). Run by .github/workflows/update_fx.yml.
"""
import json, os, re, time, urllib.request
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "out")
os.makedirs(os.path.join(OUT, "intraday"), exist_ok=True)

html = open(os.path.join(ROOT, "index.html"), encoding="utf-8").read()
block = html[html.index("const RAW_PAIRS"):html.index("const ALL_PAIRS")]
pairs = sorted(set(re.findall(r'"([A-Z]{3}/[A-Z]{3})"', block)))

def sig(x):
    if x is None:
        return None
    return float(f"{x:.6g}")

def fetch(sym):
    raw = sym.replace("/", "")
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{raw}=X?interval=15m&range=5d"
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            d = json.load(urllib.request.urlopen(req, timeout=20))["chart"]["result"][0]
            q = d["indicators"]["quote"][0]
            rows = [(t, o, h, l, c) for t, o, h, l, c in zip(d["timestamp"], q["open"], q["high"], q["low"], q["close"])
                    if None not in (o, h, l, c)]
            m = d["meta"]
            data = {
                "symbol": sym,
                "t": [r[0] for r in rows],
                "o": [sig(r[1]) for r in rows],
                "h": [sig(r[2]) for r in rows],
                "l": [sig(r[3]) for r in rows],
                "c": [sig(r[4]) for r in rows],
            }
            with open(os.path.join(OUT, "intraday", raw + ".json"), "w") as f:
                json.dump(data, f, separators=(",", ":"))
            return sym, {"price": sig(m.get("regularMarketPrice")), "time": m.get("regularMarketTime"),
                         "prevClose": sig(m.get("previousClose") or m.get("chartPreviousClose"))}
        except Exception as e:
            err = str(e)
            time.sleep(2 + attempt * 3)
    print("FAILED", sym, err)
    return sym, None

with ThreadPoolExecutor(max_workers=6) as ex:
    results = dict(ex.map(fetch, pairs))

live = {k: v for k, v in results.items() if v}
json.dump({"updated": int(time.time()), "source": "Yahoo Finance", "pairs": live},
          open(os.path.join(OUT, "live.json"), "w"), separators=(",", ":"))
print(f"{len(live)}/{len(pairs)} pairs updated")
if len(live) < len(pairs) * 0.5:
    raise SystemExit("too many failures")
