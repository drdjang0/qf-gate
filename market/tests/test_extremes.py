"""Scanner split view: the window's high and low, when they happened and the visits."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse

from market.exchanges.base import CandleData
from market.services import extremes

NOW = datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc)
D = Decimal


def candle(t, o, h, lo, c):
    return CandleData(t, D(str(o)), D(str(h)), D(str(lo)), D(str(c)), D(1), D(1), True)


def series(start, rows, step=timedelta(hours=1)):
    return [candle(start + i * step, *r) for i, r in enumerate(rows)]


class WindowTests(TestCase):
    def test_windows(self):
        s, e, _ = extremes.window("24h", None, None, NOW)
        self.assertEqual((s, e), (NOW - timedelta(hours=24), NOW))
        s, e, label = extremes.window("pd", None, None, NOW)
        self.assertEqual((s.isoformat()[:10], e.isoformat()[:10]), ("2026-12-01", "2026-12-02"))
        self.assertIn("2026-12-01", label)
        s, e, _ = extremes.window("today", None, None, NOW)
        self.assertEqual(s.isoformat()[:10], "2026-12-02")
        s, e, _ = extremes.window("range", date(2026, 11, 28), date(2026, 11, 29), NOW)
        self.assertEqual(((e - s).days), 2)
        with self.assertRaises(ValueError):
            extremes.window("range", date(2026, 1, 1), date(2026, 3, 1), NOW)


class AnalyseTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_previous_day_high_low_visits_and_after(self):
        pd_start = datetime(2026, 12, 1, tzinfo=timezone.utc)
        rows = [(100, 101, 99, 100)] * 24
        rows[3] = (100, 110, 100, 105)   # the high, 03:00
        rows[4] = (105, 109.9, 104, 105)  # still in the zone: same visit
        rows[10] = (100, 109.8, 100, 101)  # second visit, pushed back
        rows[15] = (100, 100, 90, 95)     # the low, 15:00
        after = [(100, 110.5, 100, 111), (111, 112, 110, 111)]  # today: breaks the PDH
        data = series(pd_start, rows + after)
        with mock.patch("market.services.extremes.public.candles", return_value=data):
            r = extremes.analyse("gate", "BTC", "USDT", "pd", "1h", 0.5, now=NOW)
        hi, lo = r["high"], r["low"]
        self.assertEqual((hi["level"], hi["when"].hour), (110, 3))
        self.assertEqual((lo["level"], lo["when"].hour), (90, 15))
        self.assertEqual(hi["visit_count"], 2)
        self.assertEqual([v["bars"] for v in hi["visits"]], [2, 1])
        self.assertEqual(hi["visits"][1]["result"], "pushed back")
        self.assertEqual(hi["status"], "broken")
        self.assertEqual(lo["status"], "not tested since")
        self.assertTrue(r["high_first"])
        self.assertEqual(r["bars"], 24)

    def test_calendar_range_per_day_and_hours(self):
        start = datetime(2026, 11, 28, tzinfo=timezone.utc)
        rows = []
        for d in range(3):
            day = [(100, 101, 99, 100)] * 24
            day[8 + d] = (100, 105 + d, 100, 100)  # each day's high at 08:00, 09:00, 10:00
            day[20] = (100, 100, 95 - d, 100)       # each day's low at 20:00, falling
            rows += day
        with mock.patch("market.services.extremes.public.candles", return_value=series(start, rows)):
            r = extremes.analyse("gate", "BTC", "USDT", "range", "1h", 0.3, date(2026, 11, 28), date(2026, 11, 30), now=NOW)
        self.assertEqual(len(r["days"]), 3)
        self.assertEqual([d["high_at"].hour for d in r["days"]], [8, 9, 10])
        self.assertEqual([d["below_prev_low"] for d in r["days"]], [False, True, True])
        self.assertEqual(r["hours"]["low"][20], 3)
        self.assertEqual(r["high"]["level"], 107)
        # DH / DL clusters: day 0's high 105 ±0.3% = 104.685..105.315: only day 0 reached it
        d0, d2 = r["days"][0], r["days"][2]
        self.assertEqual((d0["ago"], d2["ago"]), (2, 0))
        self.assertAlmostEqual(d0["high_lo"], 104.685)
        self.assertEqual(d0["high_occ"], 1)
        # the lows 95 / 94 / 93 are more than 0.3% apart: each cluster holds only its own day's low
        self.assertEqual([d["low_occ"] for d in r["days"]], [1, 1, 1])
        with mock.patch("market.services.extremes.public.candles", return_value=series(start, rows)):
            wide = extremes.analyse("gate", "BTC", "USDT", "range", "1h", 1.1, date(2026, 11, 28), date(2026, 11, 30), now=NOW)
        self.assertEqual([d["low_occ"] for d in wide["days"]], [2, 3, 2])  # ±1.1%: 94 catches 95 and 93

    def test_one_day_windows_get_hourly_clusters(self):
        pd_start = datetime(2026, 12, 1, tzinfo=timezone.utc)
        rows = [(100, 101, 99, 100)] * 24
        rows[3] = (100, 110, 100, 105)    # 03:00 high 110
        rows[10] = (100, 109.8, 100, 101)  # 10:00 high 109.8: same ±0.5% cluster as 110
        data = series(pd_start, rows, step=timedelta(minutes=30))  # 30m candles: 2 per hour -> 12 hours
        with mock.patch("market.services.extremes.public.candles", return_value=data):
            r = extremes.analyse("gate", "BTC", "USDT", "pd", "30m", 0.5, now=NOW)
        self.assertEqual(r["period_unit"], "hour")
        self.assertEqual(len(r["periods"]), 12)
        self.assertEqual(r["days"], [])
        top = max(r["periods"], key=lambda p: p["high"])
        self.assertEqual((top["high"], top["date"].hour, top["high_occ"]), (110, 1, 2))  # 03:00 bar is in hour 01
        with mock.patch("market.services.extremes.public.candles", return_value=series(pd_start, [(100, 101, 99, 100)] * 24)):
            r4 = extremes.analyse("gate", "BTC", "USDT", "pd", "4h", 0.5, now=NOW)
        self.assertEqual(r4["period_unit"], "4 hours")

    def test_not_listed(self):
        with mock.patch("market.services.extremes.public.candles", return_value=None):
            r = extremes.analyse("gate", "NOPE", "USDT", "24h", "15m", 0.3, now=NOW)
        self.assertFalse(r["listed"])
        self.assertEqual(r["bars"], 0)


class PageTests(TestCase):
    def test_split_view_renders(self):
        cache.clear()
        self.client.force_login(User.objects.create_user("s", password="not-a-real-pass-123"))
        start = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0) - timedelta(hours=20)
        data = series(start, [(100, 101 + (i == 5) * 9, 99 - (i == 12) * 9, 100) for i in range(20)])
        with mock.patch("market.services.extremes.public.candles", return_value=data), \
                mock.patch("market.services.scanner.scan", return_value={"listed": True, "stats": None}), \
                mock.patch("market.services.scanner.where_it_trades", return_value=[]):
            r = self.client.get(reverse("market:scanner"), {"symbol": "BTC", "hl": "24h", "tf": "1h", "embed": "1"})
        self.assertEqual(r.status_code, 200)
        page = r.content.decode()
        self.assertIn('class="hl-col low"', page)
        self.assertIn('class="hl-col high"', page)
        self.assertLess(page.index('class="hl-col high"'), page.index('class="hl-col low"'))  # high left, low right
        self.assertIn("Occurrences in the window", page)
        self.assertNotIn("Daily highs (DH)", page)  # 24h is one window like today / previous day: no per-day tables
        self.assertIn("Hourly highs", page)  # ... but per-hour HH / HL cluster tables instead
        self.assertIn("What these tables show", page)
        self.assertLess(page.index("Today so far</a>"), page.index("Last 24 hours</a>"))  # today left of 24h
