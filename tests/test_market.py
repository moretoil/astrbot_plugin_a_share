from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from main import _is_trading_time, extract_natural_add, parse_alert_request
from market.eastmoney import EastmoneyClient
from market.formatting import format_market_summary, money_amount
from market.models import IndexQuote, SectorQuote, StockQuote
from market.storage import JsonStore


class ModelTests(unittest.TestCase):
    def test_stock_quote_parses_eastmoney_fields(self):
        quote = StockQuote.from_eastmoney(
            {
                "f2": "1688.50",
                "f3": "1.25",
                "f4": "20.85",
                "f5": "123456",
                "f6": "9876543210",
                "f12": "600519",
                "f14": "贵州茅台",
                "f15": "1700",
                "f16": "1660",
                "f17": "1670",
                "f18": "1667.65",
            }
        )
        self.assertIsNotNone(quote)
        assert quote is not None
        self.assertEqual(quote.code, "600519")
        self.assertEqual(quote.name, "贵州茅台")
        self.assertAlmostEqual(quote.change_pct, 1.25)

    def test_malformed_quote_is_ignored(self):
        self.assertIsNone(StockQuote.from_eastmoney({"f2": "-"}))
        self.assertIsNone(IndexQuote.from_eastmoney({"f2": "-"}))
        self.assertIsNone(SectorQuote.from_eastmoney({"f14": ""}))

    def test_sector_counts_accept_missing_markers(self):
        sector = SectorQuote.from_eastmoney(
            {
                "f12": "BK001",
                "f14": "测试板块",
                "f3": 1.2,
                "f6": 100,
                "f104": "-",
                "f105": "-",
            }
        )
        self.assertIsNotNone(sector)
        assert sector is not None
        self.assertEqual((sector.up_count, sector.down_count), (0, 0))

    def test_market_summary_has_breadth_and_amount(self):
        indices = [IndexQuote("000001", "上证指数", 3000, 1, 30, 10_000_000)]
        stocks = [
            StockQuote("1", "A", 10, 1, 0.1, 1, 1000, 10, 9, 9, 9),
            StockQuote("2", "B", 10, -1, -0.1, 1, 2000, 10, 9, 9, 9),
            StockQuote("3", "C", 10, 0, 0, 1, 3000, 10, 9, 9, 9),
        ]
        result = format_market_summary(indices, stocks)
        self.assertIn("上涨 1 只", result)
        self.assertIn("下跌 1 只", result)
        self.assertIn("平盘 1 只", result)
        self.assertIn("成交额", result)

    def test_amount_format(self):
        self.assertEqual(money_amount(123_000_000), "1.23亿")
        self.assertEqual(money_amount(120_000), "12万")

    def test_board_by_name_uses_amount_ranking_order(self):
        rows = [
            {
                "f12": "low",
                "f14": "弱势板块",
                "f3": 2.0,
                "f6": 10,
                "f104": 1,
                "f105": 1,
            },
            {
                "f12": "high",
                "f14": "强势板块",
                "f3": 1.0,
                "f6": 200,
                "f104": 1,
                "f105": 1,
            },
        ]
        client = EastmoneyClient.__new__(EastmoneyClient)
        client.sectors = lambda: self._async_value(
            [SectorQuote.from_eastmoney(row) for row in rows]
        )
        found = __import__("asyncio").run(client.board_by_name("板块"))
        self.assertIsNone(found)
        found = __import__("asyncio").run(client.board_by_name("强势"))
        self.assertEqual(found.name, "强势板块")

    @staticmethod
    async def _async_value(value):
        return value


class ParserTests(unittest.TestCase):
    def test_natural_watchlist_add_requires_explicit_language(self):
        self.assertEqual(extract_natural_add("把贵州茅台加到自选"), "贵州茅台")
        self.assertEqual(
            extract_natural_add("请将宁德时代加入我的自选股！"), "宁德时代"
        )
        self.assertIsNone(extract_natural_add("今天茅台表现怎么样"))

    def test_alert_parser(self):
        self.assertEqual(
            parse_alert_request("贵州茅台 涨幅 3"), ("贵州茅台", "pct_above", 3.0)
        )
        self.assertEqual(
            parse_alert_request("宁德时代 跌破 180"),
            ("宁德时代", "price_below", 180.0),
        )
        self.assertEqual(
            parse_alert_request("平安银行 跌幅 4"),
            ("平安银行", "pct_below", -4.0),
        )
        self.assertEqual(
            parse_alert_request("茅台涨幅超过3%时提醒我"),
            ("茅台", "pct_above", 3.0),
        )
        self.assertEqual(
            parse_alert_request("宁德时代跌破180元时提醒我"),
            ("宁德时代", "price_below", 180.0),
        )
        self.assertIsNone(parse_alert_request("茅台涨了多少"))

    def test_trading_hours(self):
        tz = ZoneInfo("Asia/Shanghai")
        self.assertTrue(_is_trading_time(datetime(2026, 12, 14, 10, 0, tzinfo=tz)))
        self.assertFalse(_is_trading_time(datetime(2026, 12, 13, 10, 0, tzinfo=tz)))
        self.assertFalse(_is_trading_time(datetime(2026, 12, 14, 12, 0, tzinfo=tz)))


class StorageTests(unittest.IsolatedAsyncioTestCase):
    async def test_watchlist_is_user_scoped_and_persistent(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            store = JsonStore(path)
            added, _ = await store.add_watch("u1", "600519", "贵州茅台")
            self.assertTrue(added)
            duplicate, message = await store.add_watch("u1", "600519", "贵州茅台")
            self.assertFalse(duplicate)
            self.assertIn("已经", message)
            self.assertEqual(await store.watchlist("u2"), [])
            reloaded = JsonStore(path)
            self.assertEqual((await reloaded.watchlist("u1"))[0]["code"], "600519")

    async def test_alert_add_remove_and_cooldown_state(self):
        with tempfile.TemporaryDirectory() as directory:
            store = JsonStore(Path(directory) / "state.json")
            alert = {
                "user_id": "u1",
                "umo": "session",
                "code": "600519",
                "name": "贵州茅台",
                "kind": "pct_above",
                "threshold": 3,
                "cooldown_minutes": 30,
                "last_sent": "",
            }
            added, _ = await store.add_alert(alert)
            self.assertTrue(added)
            duplicate, _ = await store.add_alert(alert)
            self.assertFalse(duplicate)
            self.assertTrue(await store.remove_alert("u1", 1))
            self.assertFalse(await store.remove_alert("u1", 1))

    async def test_broadcast_topics_toggle_independently(self):
        with tempfile.TemporaryDirectory() as directory:
            store = JsonStore(Path(directory) / "state.json")
            await store.set_broadcast("session", "morning", True, user_id="u1")
            await store.set_broadcast("session", "close", True, user_id="u1")
            await store.set_broadcast("session", "morning", False, user_id="u1")
            state = await store.snapshot()
            self.assertEqual(state["broadcasts"]["session"]["topics"], ["close"])
            self.assertEqual(state["broadcasts"]["session"]["user_id"], "u1")
            json.loads(Path(directory, "state.json").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
