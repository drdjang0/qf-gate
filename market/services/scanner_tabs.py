"""Scanner tabs: several coins open at once on the Scanner, each with its own settings, plus an overview board.

A tab stores its Scanner query string (exchange, period, zone, highs & lows window). The overview gives one row per
open tab: last price, 24h change, where the price sits in today's range, distance to the previous day's high / low
and the nearest hotspot, flagged when the price is at or past a level.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qsl, urlencode

from django.core.cache import cache
from django.db.models import Max

from ..exchanges import public
from ..exchanges.base import ExchangeError
from ..models import ScannerTab
from . import extremes, scanner

MAX_TABS = 8
KEEP = ("symbol", "quote", "exchange", "days", "width", "hl", "tf", "hlw", "from", "to", "last")
NEAR_PCT = 0.5  # within this distance of the previous day's high / low: "near"
OVERVIEW_CACHE_SECONDS = 30


def clean_query(raw: str) -> dict[str, str]:
    """The tab's own Scanner settings from a query string: known keys only, short values."""
    out = {}
    for k, v in parse_qsl((raw or "").lstrip("?"), keep_blank_values=False):
        if k in KEEP and len(v) <= 40:
            out[k] = v
    return out


def _norm(symbol: str, quote: str, exchange: str) -> tuple[str, str, str]:
    symbol = (symbol or "").strip().upper()[:32]
    quote = (quote or "USDT").strip().upper()[:16]
    exchange = exchange if exchange in public.EXCHANGES else "gate"
    return symbol, quote, exchange


def valid_symbol(symbol: str) -> bool:
    return bool(symbol) and symbol.replace("-", "").replace(".", "").isalnum()


def open_tab(user, symbol: str, quote: str, exchange: str, query: str = "") -> tuple[ScannerTab | None, bool, str]:
    """Open (or find) the tab for this pair on this exchange. Returns (tab, created, error)."""
    symbol, quote, exchange = _norm(symbol, quote, exchange)
    if not valid_symbol(symbol):
        return None, False, "Enter a ticker, e.g. SOL"
    params = clean_query(query)
    params.update(symbol=symbol, quote=quote, exchange=exchange)
    existing = ScannerTab.objects.filter(user=user, symbol=symbol, quote=quote, exchange=exchange).first()
    if existing:
        if query:
            existing.query = urlencode(params)[:500]
            existing.save(update_fields=["query"])
        return existing, False, ""
    if ScannerTab.objects.filter(user=user).count() >= MAX_TABS:
        return None, False, f"You can have {MAX_TABS} coins open at once. Close a tab first."
    pos = (ScannerTab.objects.filter(user=user).aggregate(m=Max("position"))["m"] or 0) + 1
    tab = ScannerTab.objects.create(user=user, symbol=symbol, quote=quote, exchange=exchange,
                                    query=urlencode(params)[:500], position=pos)
    return tab, True, ""


def save_query(tab: ScannerTab, query: str) -> ScannerTab:
    """Remember the settings the tab was last viewed with (its coin stays the same)."""
    params = clean_query(query)
    params.update(symbol=tab.symbol, quote=tab.quote)
    if params.get("exchange") in public.EXCHANGES:
        tab.exchange = params["exchange"]
    params["exchange"] = tab.exchange
    tab.query = urlencode(params)[:500]
    tab.save(update_fields=["query", "exchange"])
    return tab


def reorder(user, ids: list[int]) -> None:
    tabs = {t.id: t for t in ScannerTab.objects.filter(user=user)}
    for pos, i in enumerate(ids, 1):
        if i in tabs and tabs[i].position != pos:
            tabs[i].position = pos
            tabs[i].save(update_fields=["position"])


def _num(params: dict, key: str, default: float) -> float:
    try:
        return float(params.get(key) or default)
    except ValueError:
        return default


def _float(x) -> float | None:
    try:
        return float(x) if x not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _pct(a: float | None, b: float | None) -> float | None:
    return (a / b - 1) * 100 if a and b else None


def overview_row(tab: ScannerTab) -> dict:
    """One line of the overview board. Each piece fails on its own: a missing part shows as a dash."""
    key = f"scan:tabrow:{tab.exchange}:{tab.symbol}:{tab.quote}:{tab.query}"
    hit = cache.get(key)
    if hit is not None:
        return {**hit, "id": tab.id}
    params = clean_query(tab.query)
    width = min(max(_num(params, "width", 1.0), 0.1), 5.0)
    days = int(_num(params, "days", scanner.DEFAULT_DAYS))
    row = {"id": tab.id, "symbol": tab.symbol, "quote": tab.quote, "exchange": tab.exchange,
           "exchange_name": public.EXCHANGES[tab.exchange].name, "errors": []}
    try:
        t = public.ticker(tab.exchange, tab.symbol, tab.quote)
        if t is None:
            row["errors"].append("not listed")
        else:
            row.update(last=_float(t.get("last")), change_pct=_float(t.get("change_pct")))  # tickers give text
    except ExchangeError as exc:
        row["errors"].append(str(exc))
    try:
        today = extremes.analyse(tab.exchange, tab.symbol, tab.quote, "today", "15m", width)
        if today.get("bars"):
            row.update(today_high=today["high"]["level"], today_low=today["low"]["level"], pos_pct=today.get("pos_pct"))
            if not row.get("last"):
                row["last"] = today.get("last")
        pd = extremes.analyse(tab.exchange, tab.symbol, tab.quote, "pd", "1h", width)
        if pd.get("bars"):
            row.update(pdh=pd["high"]["level"], pdl=pd["low"]["level"])
    except (ExchangeError, ValueError) as exc:
        row["errors"].append(str(exc))
    try:
        r = scanner.scan(tab.exchange, tab.symbol, tab.quote, days, width)
        hot = r.get("hotspots") or []
        if hot:
            rank, h = min(enumerate(hot, 1), key=lambda ih: abs(ih[1]["dist"]))
            row["hotspot"] = {"rank": rank, "mid": (h["lower"] + h["upper"]) / 2, "dist": h["dist"], "here": h["here"]}
    except ExchangeError as exc:
        row["errors"].append(str(exc))
    last = row.get("last")
    row["to_pdh_pct"], row["to_pdl_pct"] = _pct(row.get("pdh"), last), _pct(row.get("pdl"), last)
    row["alert"] = alert(last, row.get("pdh"), row.get("pdl"))
    cache.set(key, row, OVERVIEW_CACHE_SECONDS)
    return row


def alert(last: float | None, pdh: float | None, pdl: float | None) -> str:
    """'above PDH' / 'below PDL' / 'near PDH' / 'near PDL' / ''."""
    if not last:
        return ""
    if pdh and last > pdh:
        return "above PDH"
    if pdl and last < pdl:
        return "below PDL"
    if pdh and (pdh / last - 1) * 100 <= NEAR_PCT:
        return "near PDH"
    if pdl and (1 - pdl / last) * 100 <= NEAR_PCT:
        return "near PDL"
    return ""


def overview(user) -> list[dict]:
    tabs = list(ScannerTab.objects.filter(user=user))
    if not tabs:
        return []
    with ThreadPoolExecutor(max_workers=min(len(tabs), MAX_TABS)) as pool:
        return list(pool.map(overview_row, tabs))
