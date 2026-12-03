"""Highs and lows for the Scanner's split view: the high (right) and the low (left) of a chosen window, when they
happened, and how often price came back to them.

Windows (day boundaries in MARKET["DAY_TIMEZONE"], UTC by default):
- 24h    the last 24 hours, rolling
- today  since today's midnight
- pd     the previous whole day: its high is the PDH, its low the PDL
- range  calendar dates you pick (inclusive), up to MAX_RANGE_DAYS

"Occurrence" in the chosen timeframe (candle size):
- when: the candle in which the high / low was made (first one, if equalled later);
- visits: every run of consecutive candles that reached within ±zone % of the level, with its time, how many
  candles it lasted and how it ended (pushed back = closed outside the zone, on the far side from the level);
- after the window (previous day / past dates): candles since then that came back, and whether the level
  held or broke (a close beyond the zone);
- per day (multi-day windows): each day's high and low with the time it was made, and in which hour of the day
  the daily highs / lows were made (hour-of-day counts).
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.cache import cache

from ..exchanges import public

MODES = {"today": "Today so far", "24h": "Last 24 hours", "pd": "Previous day (PDH / PDL)", "range": "Calendar dates"}
TIMEFRAMES = ("15m", "30m", "1h", "4h")
DEFAULT_MODE, DEFAULT_TF = "24h", "15m"
MAX_RANGE_DAYS = 31
AFTER_DAYS = 7  # how long after a past window to look for returns to its high / low
CACHE_SECONDS = 120


def tz():
    return ZoneInfo(settings.MARKET.get("DAY_TIMEZONE") or "UTC")


def window(mode: str, start: date | None, end: date | None, now: datetime) -> tuple[datetime, datetime, str]:
    """(start, end, label) of the window, end exclusive and never after now."""
    z = tz()
    today = now.astimezone(z).date()
    midnight = datetime.combine(today, time.min, tzinfo=z)
    if mode == "today":
        return midnight, now, f"Today ({today:%Y-%m-%d}) so far"
    if mode == "pd":
        y = today - timedelta(days=1)
        return midnight - timedelta(days=1), midnight, f"Previous day {y:%Y-%m-%d}"
    if mode == "range":
        start = start or today - timedelta(days=6)
        end = end or today
        if end < start:
            start, end = end, start
        if (end - start).days + 1 > MAX_RANGE_DAYS:
            raise ValueError(f"Pick at most {MAX_RANGE_DAYS} days")
        s = datetime.combine(start, time.min, tzinfo=z)
        e = min(datetime.combine(end + timedelta(days=1), time.min, tzinfo=z), now)
        if s >= now:
            raise ValueError("The start date is in the future")
        return s, e, f"{start:%Y-%m-%d} to {end:%Y-%m-%d}" if start != end else f"{start:%Y-%m-%d}"
    return now - timedelta(hours=24), now, "Last 24 hours"


def _visits(bars: list[dict], level: float, kind: str, width: float) -> list[dict]:
    """Runs of consecutive candles that reached the zone around `level` (high: from below, low: from above)."""
    lower, upper = level * (1 - width), level * (1 + width)
    out, run = [], None
    for b in bars:
        hit = b["high"] >= lower if kind == "high" else b["low"] <= upper
        if hit:
            if run is None:
                run = {"start": b["dt"], "bars": 0, "best": b["high"] if kind == "high" else b["low"]}
                out.append(run)
            run["bars"] += 1
            run["best"] = max(run["best"], b["high"]) if kind == "high" else min(run["best"], b["low"])
            run["close"] = b["close"]
            run["end"] = b["dt"]
        else:
            run = None
    for v in out:
        if kind == "high":
            v["result"] = "broke" if v["close"] > upper else ("pushed back" if v["close"] < lower else "at the level")
        else:
            v["result"] = "broke" if v["close"] < lower else ("pushed back" if v["close"] > upper else "at the level")
    return out


def _side(bars: list[dict], after: list[dict], kind: str, width: float, last: float) -> dict:
    pick = max if kind == "high" else min
    level = pick(b[kind] for b in bars)
    when = next(b for b in bars if b[kind] == level)
    visits = _visits(bars, level, kind, width)
    later = _visits(after, level, kind, width) if after else []
    broke = next((v for v in later if v["result"] == "broke"), None)
    return {
        "level": level, "when": when["dt"], "when_close": when["close"],
        "lower": level * (1 - width), "upper": level * (1 + width),
        "dist_pct": (level / last - 1) * 100 if last else None,
        "visits": visits, "visit_count": len(visits), "bars_in_zone": sum(v["bars"] for v in visits),
        "after": later, "after_count": len(later),
        "status": ("broken" if broke else ("tested, held" if later else "not tested since")) if after is not None else None,
        "broke_at": broke["end"] if broke else None,
    }


def _clusters(rows: list[dict], width: float) -> None:
    """Daily high (DH) and daily low (DL) clusters: each day's level ± width, and how many days of the window made
    their high (for DH) / low (for DL) inside that range, the day itself included: a level highs keep returning to."""
    n = len(rows)
    for i, r in enumerate(rows):
        r["ago"] = n - 1 - i  # 0 = the latest day
        for k in ("high", "low"):
            lo, hi = r[k] * (1 - width), r[k] * (1 + width)
            r[f"{k}_lo"], r[f"{k}_hi"] = lo, hi
            r[f"{k}_occ"] = sum(1 for d in rows if lo <= d[k] <= hi)


def _per_day(bars: list[dict]) -> tuple[list[dict], dict]:
    days: dict[date, dict] = {}
    for b in bars:
        d = b["dt"].date()
        r = days.get(d)
        if r is None:
            days[d] = {"date": d, "high": b["high"], "high_at": b["dt"], "low": b["low"], "low_at": b["dt"]}
            continue
        if b["high"] > r["high"]:
            r["high"], r["high_at"] = b["high"], b["dt"]
        if b["low"] < r["low"]:
            r["low"], r["low_at"] = b["low"], b["dt"]
    rows = sorted(days.values(), key=lambda r: r["date"])
    for i, r in enumerate(rows):
        r["range_pct"] = (r["high"] / r["low"] - 1) * 100 if r["low"] else None
        prev = rows[i - 1] if i else None
        r["above_prev_high"] = bool(prev and r["high"] > prev["high"])
        r["below_prev_low"] = bool(prev and r["low"] < prev["low"])
    hours = {"high": [0] * 24, "low": [0] * 24}
    for r in rows:
        hours["high"][r["high_at"].hour] += 1
        hours["low"][r["low_at"].hour] += 1
    return rows, hours


def _per_period(bars: list[dict], hours: int) -> list[dict]:
    """Each `hours`-long period's high and low (1 h, or 4 h for 4h candles): the rows of the cluster tables for
    the one-day windows (today / last 24 h / previous day), which have only one daily high and low."""
    periods: dict[datetime, dict] = {}
    for b in bars:
        start = b["dt"].replace(minute=0, second=0, microsecond=0, hour=b["dt"].hour - b["dt"].hour % hours)
        r = periods.get(start)
        if r is None:
            periods[start] = {"date": start, "high": b["high"], "high_at": b["dt"], "low": b["low"], "low_at": b["dt"]}
            continue
        if b["high"] > r["high"]:
            r["high"], r["high_at"] = b["high"], b["dt"]
        if b["low"] < r["low"]:
            r["low"], r["low_at"] = b["low"], b["dt"]
    return sorted(periods.values(), key=lambda r: r["date"])


def analyse(exchange: str, base: str, quote: str, mode: str = DEFAULT_MODE, timeframe: str = DEFAULT_TF,
            width_pct: float = 0.3, start: date | None = None, end: date | None = None,
            now: datetime | None = None) -> dict:
    """Raises ValueError for a bad window and ExchangeError when the exchange can't be reached."""
    mode = mode if mode in MODES else DEFAULT_MODE
    timeframe = timeframe if timeframe in TIMEFRAMES else DEFAULT_TF
    now = now or datetime.now(timezone.utc)
    s, e, label = window(mode, start, end, now)
    key = f"scan:hl:{exchange}:{base}:{quote}:{mode}:{timeframe}:{width_pct}:{s.timestamp():.0f}:{e.timestamp():.0f}"
    hit = cache.get(key) if mode in ("pd", "range") else None  # fixed past windows: cache; rolling ones: always fresh
    if hit is not None:
        return hit
    fetch_end = min(now, e + timedelta(days=AFTER_DAYS)) if mode in ("pd", "range") else e
    raw = public.candles(exchange, base, quote, timeframe, s.astimezone(timezone.utc), fetch_end.astimezone(timezone.utc))
    out = {"mode": mode, "mode_label": MODES[mode], "label": label, "timeframe": timeframe, "width_pct": width_pct,
           "start": s, "end": e, "tz": str(tz()), "listed": raw is not None, "bars": 0}
    if not raw:
        return out
    z = tz()
    allbars = [{"dt": c.open_time.astimezone(z), "ts": int(c.open_time.timestamp()), "open": float(c.open),
                "high": float(c.high), "low": float(c.low), "close": float(c.close)} for c in raw]
    inside = [b for b in allbars if b["dt"] < e]
    after = [b for b in allbars if b["dt"] >= e] if mode in ("pd", "range") and e < now else None
    if not inside:
        return out
    width = width_pct / 100
    last = allbars[-1]["close"]
    hi, lo = _side(inside, after, "high", width, last), _side(inside, after, "low", width, last)
    days, hours = _per_day(inside)
    if mode != "range":  # 24h / today / previous day are one window: a 24h window's two partial days are not daily highs / lows
        days = []
    _clusters(days, width)
    # cluster tables: one row per day for calendar ranges, one per hour (4 h for 4h candles) for the one-day windows
    period_hours = 4 if timeframe == "4h" else 1
    periods = days if mode == "range" else _per_period(inside, period_hours)
    if mode != "range":
        _clusters(periods, width)
    unit = "day" if mode == "range" else ("4 hours" if period_hours == 4 else "hour")
    out.update(
        bars=len(inside), last=last, high=hi, low=lo,
        range_pct=(hi["level"] / lo["level"] - 1) * 100 if lo["level"] else None,
        pos_pct=(last - lo["level"]) / (hi["level"] - lo["level"]) * 100 if hi["level"] > lo["level"] else None,
        high_first=hi["when"] < lo["when"], days=days if len(days) > 1 else [],
        hours=hours if len(days) > 1 else None, after_bars=len(after or []),
        periods=periods if len(periods) > 1 else [], period_unit=unit,
        lines=[{"price": hi["level"], "title": "High"}, {"price": lo["level"], "title": "Low"}],
    )
    if mode in ("pd", "range"):
        cache.set(key, out, CACHE_SECONDS)
    return out
