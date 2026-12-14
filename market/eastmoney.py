from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx

from .models import IndexQuote, SectorQuote, StockQuote

API = "https://push2.eastmoney.com/api/qt/clist/get"
ULIST_API = "https://push2.eastmoney.com/api/qt/ulist.np/get"
FIELDS = "f2,f3,f4,f5,f6,f12,f14,f15,f16,f17,f18,f104,f105"
STOCK_MARKETS = "m:1+t:2,m:1+t:23,m:0+t:6,m:0+t:80,m:0+t:81"
INDEX_MARKETS = "i:1+i:0"
SECTOR_MARKETS = "m:90+t:2"


class MarketDataError(RuntimeError):
    """Raised when the upstream market data cannot be decoded or fetched."""


class EastmoneyClient:
    """Small asynchronous client for Eastmoney's public quote endpoints."""

    def __init__(self, timeout: float = 8.0, cache_seconds: int = 15) -> None:
        self._client = httpx.AsyncClient(
            timeout=timeout,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126 Safari/537.36",
                "Referer": "https://quote.eastmoney.com/",
            },
        )
        self._cache_seconds = cache_seconds
        self._cache: dict[str, tuple[float, Any]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def close(self) -> None:
        await self._client.aclose()

    async def _fetch_rows(
        self, fs: str, *, page_size: int = 5000, fid: str = "f3"
    ) -> list[dict[str, Any]]:
        cache_key = f"{fs}:{page_size}:{fid}"
        cached = self._cache.get(cache_key)
        if cached and time.monotonic() - cached[0] < self._cache_seconds:
            return cached[1]
        lock = self._locks.setdefault(cache_key, asyncio.Lock())
        async with lock:
            cached = self._cache.get(cache_key)
            if cached and time.monotonic() - cached[0] < self._cache_seconds:
                return cached[1]
            params = {
                "pn": 1,
                "pz": page_size,
                "po": 1,
                "np": 1,
                "fltt": 2,
                "invt": 2,
                "fid": fid,
                "fs": fs,
                "fields": FIELDS,
            }
            try:
                response = await self._client.get(API, params=params)
                response.raise_for_status()
                payload = response.json()
            except (httpx.HTTPError, ValueError) as exc:
                raise MarketDataError(f"行情接口暂不可用：{exc}") from exc
            data = payload.get("data") if isinstance(payload, dict) else None
            diff = data.get("diff") if isinstance(data, dict) else None
            if not isinstance(diff, list):
                raise MarketDataError("行情接口返回了无法识别的数据")
            rows = [row for row in diff if isinstance(row, dict)]
            self._cache[cache_key] = (time.monotonic(), rows)
            return rows

    async def stocks(self) -> list[StockQuote]:
        rows = await self._fetch_rows(STOCK_MARKETS, page_size=15000)
        return [quote for row in rows if (quote := StockQuote.from_eastmoney(row))]

    async def quotes_by_codes(self, codes: list[str]) -> list[StockQuote]:
        """Fetch only requested stocks, keeping scheduled alert traffic small."""
        market_codes = []
        for code in dict.fromkeys(codes):
            if code.startswith(("6", "9")):
                market_codes.append(f"1.{code}")
            elif code.startswith(("0", "2", "3")):
                market_codes.append(f"0.{code}")
            else:
                continue
        if not market_codes:
            return []
        try:
            response = await self._client.get(
                ULIST_API,
                params={"fltt": 2, "secids": ",".join(market_codes), "fields": FIELDS},
            )
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise MarketDataError(f"行情接口暂不可用：{exc}") from exc
        data = payload.get("data") if isinstance(payload, dict) else None
        diff = data.get("diff") if isinstance(data, dict) else None
        if not isinstance(diff, list):
            raise MarketDataError("行情接口返回了无法识别的数据")
        return [
            quote
            for row in diff
            if isinstance(row, dict)
            if (quote := StockQuote.from_eastmoney(row))
        ]

    async def indices(self) -> list[IndexQuote]:
        rows = await self._fetch_rows(INDEX_MARKETS, page_size=100)
        quotes = [quote for row in rows if (quote := IndexQuote.from_eastmoney(row))]
        preferred = ("上证指数", "深证成指", "创业板指", "科创50")
        return sorted(
            quotes,
            key=lambda quote: next(
                (i for i, name in enumerate(preferred) if name in quote.name),
                len(preferred),
            ),
        )

    async def sectors(self) -> list[SectorQuote]:
        rows = await self._fetch_rows(SECTOR_MARKETS, page_size=300, fid="f62")
        return [quote for row in rows if (quote := SectorQuote.from_eastmoney(row))]

    async def sector_constituents(self, board_code: str) -> list[StockQuote]:
        rows = await self._fetch_rows(f"b:{board_code}", page_size=200)
        return [quote for row in rows if (quote := StockQuote.from_eastmoney(row))]

    async def resolve_stock(self, keyword: str) -> StockQuote | None:
        keyword = keyword.strip().upper()
        stocks = await self.stocks()
        exact_code = [stock for stock in stocks if stock.code.upper() == keyword]
        if exact_code:
            return exact_code[0]
        exact_name = [stock for stock in stocks if stock.name == keyword]
        if exact_name:
            return exact_name[0]
        matches = [stock for stock in stocks if keyword in stock.name.upper()]
        if len(matches) == 1:
            return matches[0]
        return None

    async def resolve_matches(self, keyword: str, limit: int = 5) -> list[StockQuote]:
        keyword = keyword.strip().upper()
        stocks = await self.stocks()
        exact = [
            stock
            for stock in stocks
            if stock.code.upper() == keyword or stock.name == keyword
        ]
        if exact:
            return exact[:limit]
        return [stock for stock in stocks if keyword in stock.name.upper()][:limit]

    async def board_by_name(self, keyword: str) -> SectorQuote | None:
        sectors = await self.sectors()
        exact = [sector for sector in sectors if sector.name == keyword]
        if exact:
            return exact[0]
        matches = [sector for sector in sectors if keyword in sector.name]
        return matches[0] if len(matches) == 1 else None

    async def close_to_limit(self, direction: str, limit: int = 20) -> list[StockQuote]:
        stocks = await self.stocks()
        threshold = 9.5
        if direction == "up":
            matches = [stock for stock in stocks if stock.change_pct >= threshold]
            return sorted(matches, key=lambda stock: stock.change_pct, reverse=True)[
                :limit
            ]
        matches = [stock for stock in stocks if stock.change_pct <= -threshold]
        return sorted(matches, key=lambda stock: stock.change_pct)[:limit]

    async def summary(self) -> tuple[list[IndexQuote], list[StockQuote]]:
        indices, stocks = await asyncio.gather(self.indices(), self.stocks())
        return indices, stocks
