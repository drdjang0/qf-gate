"""Scanner tabs: open / switch / close / reorder / remember settings, the embedded single-coin view and the overview."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse

from market.exchanges.base import CandleData
from market.models import FavouriteCoin, ScannerTab
from market.services import scanner_tabs


def candles(n=48, step=timedelta(hours=1)):
    start = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0) - n * step
    return [CandleData(start + i * step, Decimal(100), Decimal(101 + (i == 5) * 9), Decimal(99 - (i == 12) * 9),
                       Decimal(100), Decimal(1), Decimal(1), True) for i in range(n)]


class ServiceTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("t", password="not-a-real-pass-123")

    def test_open_find_limit_and_reorder(self):
        a, created, err = scanner_tabs.open_tab(self.user, "sol", "usdt", "binance", "days=7&width=0.5&evil=1&embed=1")
        self.assertTrue(created)
        self.assertEqual((a.symbol, a.quote, a.exchange), ("SOL", "USDT", "binance"))
        self.assertEqual(scanner_tabs.clean_query(a.query),
                         {"days": "7", "width": "0.5", "symbol": "SOL", "quote": "USDT", "exchange": "binance"})
        again, created, _ = scanner_tabs.open_tab(self.user, "SOL", "USDT", "binance")
        self.assertEqual((again.id, created), (a.id, False))  # already open: switch to it
        self.assertEqual(scanner_tabs.open_tab(self.user, "<x>", "USDT", "gate")[2], "Enter a ticker, e.g. SOL")
        for s in "ABCDEFG":
            scanner_tabs.open_tab(self.user, s, "USDT", "gate")
        tab, _c, err = scanner_tabs.open_tab(self.user, "NINE", "USDT", "gate")
        self.assertIsNone(tab)
        self.assertIn("8 coins", err)
        ids = list(ScannerTab.objects.filter(user=self.user).values_list("id", flat=True))
        scanner_tabs.reorder(self.user, ids[::-1])
        self.assertEqual(list(ScannerTab.objects.filter(user=self.user).values_list("id", flat=True)), ids[::-1])

    def test_save_keeps_the_coin(self):
        tab, _c, _e = scanner_tabs.open_tab(self.user, "ETH", "USDT", "gate")
        scanner_tabs.save_query(tab, "symbol=BTC&exchange=okx&days=60&hl=pd")
        tab.refresh_from_db()
        q = scanner_tabs.clean_query(tab.query)
        self.assertEqual((tab.symbol, tab.exchange, q["symbol"], q["days"], q["hl"]), ("ETH", "okx", "ETH", "60", "pd"))

    def test_alert(self):
        self.assertEqual(scanner_tabs.alert(100, 100.3, 90), "near PDH")
        self.assertEqual(scanner_tabs.alert(101, 100, 90), "above PDH")
        self.assertEqual(scanner_tabs.alert(89, 100, 90), "below PDL")
        self.assertEqual(scanner_tabs.alert(90.2, 100, 90), "near PDL")
        self.assertEqual(scanner_tabs.alert(95, 100, 90), "")
        self.assertEqual(scanner_tabs.alert(None, 100, 90), "")


class PageTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user("p", password="not-a-real-pass-123")
        self.client.force_login(self.user)

    def test_symbol_link_opens_a_tab_and_workspace_lists_it(self):
        url = reverse("market:scanner")
        r = self.client.get(url, {"symbol": "SOL", "exchange": "binance", "days": "7", "from": "screener"})
        tab = ScannerTab.objects.get(user=self.user)
        self.assertRedirects(r, f"{url}?tab={tab.id}", fetch_redirect_response=False)
        FavouriteCoin.objects.create(user=self.user, symbol="ETH", quote="USDT")
        page = self.client.get(url, {"tab": tab.id}).content.decode()
        self.assertIn(f'data-tab="{tab.id}"', page)
        self.assertIn("?embed=1&amp;", page)  # the tab's own Scanner, loaded in a frame on first view
        self.assertIn("days=7", page)
        self.assertIn("Open a favourite", page)
        self.assertIn('data-open="ETH"', page)
        self.assertIn("What this board shows", page)
        self.assertNotIn("<header>", self.client.get(url, {"embed": "1"}).content.decode())  # no site header in a tab

    def test_embed_allows_same_origin_frames(self):
        r = self.client.get(reverse("market:scanner"), {"embed": "1"})
        self.assertEqual(r.headers.get("X-Frame-Options"), "SAMEORIGIN")
        with mock.patch("market.services.scanner.scan", return_value={"listed": True, "stats": None}), \
                mock.patch("market.services.scanner.where_it_trades", return_value=[]), \
                mock.patch("market.services.extremes.public.candles", return_value=None):
            r = self.client.get(reverse("market:scanner"), {"symbol": "ETH"}, HTTP_SEC_FETCH_DEST="iframe")
        self.assertEqual(r.status_code, 200)  # a link followed inside a tab stays a single-coin page
        self.assertFalse(ScannerTab.objects.exists())

    def test_json_endpoints(self):
        r = self.client.post(reverse("market:scanner_tab_open"), {"symbol": "eth", "quote": "USDT"})
        tid = r.json()["id"]
        self.assertTrue(r.json()["created"])
        self.assertIn("embed=1", r.json()["src"])
        r = self.client.post(reverse("market:scanner_tab_save", args=[tid]), {"query": "symbol=ETH&days=90&embed=1"})
        self.assertIn("days=90", r.json()["src"])
        other = User.objects.create_user("o", password="not-a-real-pass-123")
        foreign = ScannerTab.objects.create(user=other, symbol="X")
        self.assertEqual(self.client.post(reverse("market:scanner_tab_save", args=[foreign.id]), {}).status_code, 404)
        self.client.post(reverse("market:scanner_tab_close", args=[foreign.id]))
        self.assertTrue(ScannerTab.objects.filter(id=foreign.id).exists())  # someone else's tab is untouched
        self.assertEqual(self.client.post(reverse("market:scanner_tab_open"), {"symbol": ""}).status_code, 400)
        self.client.post(reverse("market:scanner_tab_close", args=[tid]))
        self.assertFalse(ScannerTab.objects.filter(user=self.user).exists())
        self.assertEqual(self.client.get(reverse("market:scanner_tab_open")).status_code, 405)

    def test_overview(self):
        scanner_tabs.open_tab(self.user, "BTC", "USDT", "gate")
        with mock.patch("market.services.scanner_tabs.public.ticker", return_value={"last": "100.0", "change_pct": "2.5"}), \
                mock.patch("market.services.extremes.public.candles", return_value=candles()), \
                mock.patch("market.services.scanner.public.candles", return_value=candles(24 * 30)):
            rows = self.client.get(reverse("market:scanner_overview")).json()["rows"]
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual((row["symbol"], row["last"], row["change_pct"]), ("BTC", 100.0, 2.5))
        self.assertIn("pdh", row)
        self.assertIn("to_pdl_pct", row)
        self.assertIn(row["alert"], ("", "near PDH", "near PDL", "above PDH", "below PDL"))
