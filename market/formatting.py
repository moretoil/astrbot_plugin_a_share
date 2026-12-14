from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from .models import IndexQuote, SectorQuote, StockQuote

CN_TZ = ZoneInfo("Asia/Shanghai")


def money_amount(value: float) -> str:
    if value >= 100_000_000:
        return f"{value / 100_000_000:.2f}亿"
    if value >= 10_000:
        return f"{value / 10_000:.0f}万"
    return f"{value:.0f}元"


def change_label(value: float) -> str:
    sign = "+" if value > 0 else ""
    return f"{sign}{value:.2f}%"


def format_market_summary(indices: list[IndexQuote], stocks: list[StockQuote]) -> str:
    if not indices and not stocks:
        return "暂时没有取得行情数据。"
    up = sum(stock.change_pct > 0 for stock in stocks)
    down = sum(stock.change_pct < 0 for stock in stocks)
    flat = len(stocks) - up - down
    total_amount = sum(stock.amount for stock in stocks)
    stamp = datetime.now(CN_TZ).strftime("%Y-%m-%d %H:%M")
    lines = [f"📊 A股大盘速览（{stamp}）"]
    for index in indices[:8]:
        lines.append(
            f"{index.name}  {index.price:.2f}  {change_label(index.change_pct)}"
        )
    lines.extend(
        [
            f"\n上涨 {up} 只 · 下跌 {down} 只 · 平盘 {flat} 只",
            f"两市成交额约 {money_amount(total_amount)}",
            "数据源：东方财富公开行情。非交易时段显示最近可用行情。",
        ]
    )
    return "\n".join(lines)


def format_stocks(stocks: list[StockQuote], title: str, limit: int = 20) -> str:
    if not stocks:
        return f"{title}\n暂无符合条件的股票。"
    lines = [title]
    for rank, stock in enumerate(stocks[:limit], start=1):
        lines.append(
            f"{rank:>2}. {stock.name}（{stock.code}） {stock.price:.2f}"
            f"  {change_label(stock.change_pct)}  成交额 {money_amount(stock.amount)}"
        )
    return "\n".join(lines)


def format_watchlist(quotes: list[StockQuote], missing: list[str] | None = None) -> str:
    if not quotes:
        return "你的自选清单还是空的。可以说“把贵州茅台加到自选”。"
    lines = ["⭐ 我的自选股"]
    lines.extend(
        f"{quote.name}（{quote.code}） {quote.price:.2f}  {change_label(quote.change_pct)}"
        f"  成交额 {money_amount(quote.amount)}"
        for quote in sorted(quotes, key=lambda item: item.change_pct, reverse=True)
    )
    if missing:
        lines.append("暂未取得行情：" + "、".join(missing))
    return "\n".join(lines)


def format_sectors(sectors: list[SectorQuote], title: str = "🔥 热门板块") -> str:
    if not sectors:
        return f"{title}\n暂时没有取得板块数据。"
    lines = [title]
    for index, sector in enumerate(sectors[:10], start=1):
        lines.append(
            f"{index}. {sector.name}  {change_label(sector.change_pct)}"
            f"  涨 {sector.up_count} / 跌 {sector.down_count}"
            f"  成交额 {money_amount(sector.amount)}"
        )
    return "\n".join(lines)


def format_sector_detail(sector: SectorQuote, stocks: list[StockQuote]) -> str:
    leaders = sorted(stocks, key=lambda item: item.change_pct, reverse=True)[:8]
    volume_leaders = sorted(stocks, key=lambda item: item.amount, reverse=True)[:5]
    lines = [
        f"📈 {sector.name}（{change_label(sector.change_pct)}）",
        f"上涨 {sector.up_count} 只 / 下跌 {sector.down_count} 只 · 成交额 {money_amount(sector.amount)}",
        "\n领涨股",
    ]
    lines.extend(f"{s.name} {change_label(s.change_pct)}（{s.code}）" for s in leaders)
    lines.append("\n成交额靠前")
    lines.extend(
        f"{s.name} {money_amount(s.amount)}（{s.code}）" for s in volume_leaders
    )
    return "\n".join(lines)
