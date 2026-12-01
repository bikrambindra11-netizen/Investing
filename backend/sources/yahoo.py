"""Daily closes from Yahoo Finance's public chart endpoint (global indices, currencies, commodities).

Used when FRED is unavailable. Dates are the exchange's local trading dates. Cached for 6 hours."""
import json
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from backend.sources import cache
from backend.sources.http import download

SOURCE = "Yahoo Finance chart API"
URL = "https://query1.finance.yahoo.com/v8/finance/chart/{sym}?range={rng}&interval=1d"
HEADERS = {"User-Agent": "stock-picker-portal/1.0"}


def parse(text: str) -> list[tuple[str, float]]:
    res = json.loads(text)["chart"]["result"][0]
    off = res["meta"].get("gmtoffset", 0)
    ts = res.get("timestamp") or []
    closes = res["indicators"]["quote"][0].get("close") or []
    out = {}
    for t, c in zip(ts, closes):
        if c is None:
            continue
        d = (datetime.fromtimestamp(t, tz=timezone.utc) + timedelta(seconds=off)).date().isoformat()
        out[d] = float(c)
    return sorted(out.items())


def fetch(symbol: str, rng: str = "10y") -> list[tuple[str, float]]:
    def get():
        return parse(download(URL.format(sym=quote(symbol, safe=""), rng=rng), headers=HEADERS, timeout=40).decode())
    data, _ = cache.get_or_fetch(f"yahoo:{symbol}:{rng}", SOURCE, timedelta(hours=6), get)
    return [tuple(x) for x in data]
