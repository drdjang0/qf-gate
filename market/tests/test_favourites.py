"""Favourite coins: like / unlike, pinned on top of the Screener (even past the filters), Find coin, Scanner chips."""

from __future__ import annotations

from unittest import mock

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse

from market.models import FavouriteCoin
from market.services import screener


def row(base, vol, spread=0.1, last=1.0, change=1.0):
    return {"pair": f"{base}_USDT", "base": base, "last": last, "change_pct": change, "volume": vol,
            "spread_pct": spread, "range_pct": 5.0}


ROWS = [row("BTC", 9e8), row("ETH", 5e8), row("SOL", 1e8), row("SOLV", 2e6), row("OBOL", 3e5, spread=0.9), row("DOGE", 5e7)]


class WithFavouritesTests(TestCase):
    def test_pinned_first_even_when_failing_filters(self):
        f = screener.Filters(min_volume=1e6, max_spread_pct=0.5)
        t = screener.with_favourites(ROWS, f, {"OBOL", "SOL", "NOPE"})
        self.assertEqual([r["base"] for r in t["pinned"]], ["SOL", "OBOL"])  # sorted by volume
        self.assertEqual(t["pinned"][1]["outside"], ["below min volume", "spread too wide"])
        self.assertEqual(t["pinned"][0]["outside"], [])
        self.assertEqual([r["base"] for r in t["rows"]], ["BTC", "ETH", "DOGE", "SOLV"])  # no duplicates of pinned
        self.assertEqual(t["missing"], ["NOPE"])  # liked, but this exchange has no such pair

    def test_find_ignores_filters_and_favourites_only(self):
        f = screener.Filters(min_volume=1e9)  # filters hide everything
        t = screener.with_favourites(ROWS, f, {"ETH"}, find="sol")
        self.assertEqual([r["base"] for r in t["rows"]], ["SOL", "SOLV"])
        self.assertEqual(t["pinned"], [])  # ETH does not match the search
        self.assertIn("below min volume", t["rows"][0]["outside"])
        only = screener.with_favourites(ROWS, f, {"ETH"}, favourites_only=True)
        self.assertEqual(([r["base"] for r in only["pinned"]], only["rows"]), (["ETH"], []))

    def test_screen_unchanged(self):
        f = screener.Filters(min_volume=1e6, blacklist=("DOGE",))
        self.assertEqual([r["base"] for r in screener.screen(ROWS, f)], ["BTC", "ETH", "SOL", "SOLV"])


class FavouriteViewTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user("fan", password="not-a-real-pass-123")
        self.client.force_login(self.user)
        self.url = reverse("market:favourite_toggle")

    def test_toggle_json_and_per_user(self):
        r = self.client.post(self.url, {"symbol": "sol", "quote": "usdt"}, HTTP_ACCEPT="application/json")
        self.assertEqual(r.json(), {"symbol": "SOL", "quote": "USDT", "fav": True})
        other = User.objects.create_user("other", password="not-a-real-pass-123")
        FavouriteCoin.objects.create(user=other, symbol="SOL", quote="USDT")
        self.assertEqual(FavouriteCoin.symbols_for(self.user, "USDT"), {"SOL"})
        r = self.client.post(self.url, {"symbol": "SOL", "quote": "USDT"}, HTTP_ACCEPT="application/json")
        self.assertFalse(r.json()["fav"])
        self.assertFalse(FavouriteCoin.objects.filter(user=self.user).exists())
        self.assertTrue(FavouriteCoin.objects.filter(user=other).exists())  # someone else's list is untouched

    def test_form_post_redirects_back_but_only_to_this_site(self):
        r = self.client.post(self.url, {"symbol": "ETH", "action": "add", "next": "/scanner/?symbol=ETH"})
        self.assertRedirects(r, "/scanner/?symbol=ETH", fetch_redirect_response=False)
        r = self.client.post(self.url, {"symbol": "ETH", "action": "add", "next": "https://evil.example/"})
        self.assertRedirects(r, reverse("market:screener"), fetch_redirect_response=False)
        self.assertEqual(FavouriteCoin.objects.filter(user=self.user, symbol="ETH").count(), 1)  # add twice: one row
        self.assertEqual(self.client.get(self.url).status_code, 405)  # POST only
        r = self.client.post(self.url, {"symbol": "<script>"}, HTTP_ACCEPT="application/json")
        self.assertEqual(r.status_code, 400)

    def test_screener_page_pins_and_finds(self):
        FavouriteCoin.objects.create(user=self.user, symbol="OBOL", quote="USDT")
        with mock.patch.object(screener, "all_rows", return_value=[dict(r) for r in ROWS]):
            page = self.client.get(reverse("market:screener")).content.decode()
            self.assertIn('class="fav-row"', page)
            self.assertLess(page.index("<b>OBOL</b>"), page.index("<b>BTC</b>"))  # pinned above the biggest volume
            self.assertIn("below min volume", page)
            self.assertIn("Other pairs", page)
            self.assertIn('name="find"', page)
            page = self.client.get(reverse("market:screener") + "?find=sol&min_volume=1e12").content.decode()
        self.assertIn("<b>SOLV</b>", page)
        self.assertNotIn("<b>BTC</b>", page)
        self.assertIn("Clear search", page)

    def test_scanner_shows_star_and_chips(self):
        FavouriteCoin.objects.create(user=self.user, symbol="ETH", quote="USDT")
        page = self.client.get(reverse("market:scanner")).content.decode()
        self.assertIn("★ ETH", page)
        with mock.patch("market.services.scanner.scan", return_value={"listed": True, "stats": None}), \
                mock.patch("market.services.scanner.where_it_trades", return_value=[]), \
                mock.patch("market.services.extremes.public.candles", return_value=None):
            page = self.client.get(reverse("market:scanner"), {"symbol": "ETH", "quote": "USDT", "embed": "1"}).content.decode()
        self.assertIn("ETH is in your favourites", page)
        self.assertNotIn('class="fav-chip', page)  # inside a tab: the chips live on the tab workspace instead
