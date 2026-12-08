"""Past results of the big scheduled events (actual vs forecast), from Investing.com event pages.

Writes out/event_history.json (refreshed weekly; on failure keeps the last copy, falling back to data/event_history.json).
"""
import json, os, re, time, urllib.request
from datetime import datetime, timezone, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "out")
NOW = time.time()
EVENTS = {  # key: (investing slug, currency, label)
    "FED": ("interest-rate-decision-168", "USD", "Fed rate decision"),
    "ECB": ("interest-rate-decision-164", "EUR", "ECB rate decision"),
    "RBA": ("rba-interest-rate-decision-171", "AUD", "RBA rate decision"),
    "SNB": ("snb-interest-rate-decision-169", "CHF", "SNB rate decision"),
    "BOJ": ("boj-interest-rate-decision-165", "JPY", "BOJ rate decision"),
    "US_CPI": ("cpi-733", "USD", "US CPI y/y"),
    "US_CORE_CPI": ("core-cpi-56", "USD", "US core CPI m/m"),
    "US_NFP": ("nonfarm-payrolls-227", "USD", "US nonfarm payrolls"),
}
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36", "Accept-Language": "en-US"}

def parse_time(s):
    try:
        return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())
    except Exception:
        m = re.search(r"(\d{4}-\d\d-\d\d) (\d{1,2}):(\d\d) (AM|PM).*UTC([+-])(\d\d):(\d\d)", s)
        if not m:
            return None
        h = int(m.group(2)) % 12 + (12 if m.group(4) == "PM" else 0)
        off = timedelta(hours=int(m.group(6)), minutes=int(m.group(7))) * (1 if m.group(5) == "+" else -1)
        dt = datetime.strptime(m.group(1), "%Y-%m-%d").replace(hour=h, minute=int(m.group(3)), tzinfo=timezone(off))
        return int(dt.timestamp())

def occurrences(slug):
    s = urllib.request.urlopen(urllib.request.Request("https://www.investing.com/economic-calendar/" + slug, headers=UA), timeout=30).read().decode("utf-8", "ignore")
    i = s.find('"occurrences":[')
    if i < 0:
        raise RuntimeError("no occurrences")
    j = i + len('"occurrences":'); d = 0
    for k in range(j, len(s)):
        if s[k] == "[": d += 1
        elif s[k] == "]":
            d -= 1
            if d == 0: break
    out = []
    for o in json.loads(s[j:k + 1]):
        if o.get("actual") is None:
            continue
        t = parse_time(o.get("occurrence_time", ""))
        if t is None:
            continue
        a, f = o.get("actual"), o.get("forecast")
        out.append({"time": t, "actual": a, "forecast": f, "previous": o.get("previous"), "unit": o.get("unit"),
                    "vs_forecast": None if f is None else ("above" if a > f else "below" if a < f else "as expected")})
    return sorted(out, key=lambda x: x["time"])[-24:]

def main():
    path = os.path.join(OUT, "event_history.json")
    try:
        hist = json.load(open(path))
    except Exception:
        try:
            hist = json.load(open(os.path.join(ROOT, "data", "event_history.json")))
        except Exception:
            hist = {"events": {}}
    if NOW - hist.get("updated", 0) < 6 * 86400 and len(hist.get("events", {})) == len(EVENTS):
        return
    got = 0
    for key, (slug, ccy, label) in EVENTS.items():
        for attempt in range(2):
            try:
                hist["events"][key] = {"currency": ccy, "label": label, "occurrences": occurrences(slug)}
                got += 1
                break
            except Exception as e:
                print("event history failed", key, e)
                time.sleep(20)
        time.sleep(4)
    if got:
        hist["updated"] = int(NOW)
        hist["source"] = "Investing.com economic calendar (actual vs forecast)"
    json.dump(hist, open(path, "w"), separators=(",", ":"))

if __name__ == "__main__":
    os.makedirs(OUT, exist_ok=True)
    main()
