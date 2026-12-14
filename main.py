from __future__ import annotations

import asyncio
import re
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star
from astrbot.api.util import get_astrbot_data_path
from market.eastmoney import EastmoneyClient, MarketDataError
from market.formatting import (
    CN_TZ,
    change_label,
    format_market_summary,
    format_sector_detail,
    format_sectors,
    format_stocks,
    format_watchlist,
    money_amount,
)
from market.models import StockQuote
from market.storage import JsonStore

NATURAL_ADD_PATTERNS = (
    re.compile(
        r"^(?:请)?(?:把|将)?(.+?)(?:加到|加入|添加到|添加进)(?:我的)?自选(?:股)?[。！!？?]?$"
    ),
    re.compile(
        r"^(?:请)?(?:在)?(?:我的)?自选(?:股)?(?:里|中)(?:加上|添加|加入)(.+?)[。！!？?]?$"
    ),
)


def extract_natural_add(text: str) -> str | None:
    """Return a stock phrase only for explicit watchlist-add requests."""
    value = text.strip()
    for pattern in NATURAL_ADD_PATTERNS:
        match = pattern.fullmatch(value)
        if match:
            symbol = re.sub(r"^(?:股票|证券)\s*", "", match.group(1))
            symbol = re.sub(r"^[\s，,。！!？?]+|[\s，,。！!？?]+$", "", symbol)
            if symbol and len(symbol) <= 24:
                return symbol
    return None


def parse_alert_request(text: str) -> tuple[str, str, float] | None:
    """Parse deterministic reminder forms. Values are expressed as percent/price."""
    text = text.strip()
    natural_patterns = (
        (r"^(.+?)(?:涨幅超过|涨超)([\d.]+)%?(?:时)?提醒我$", "pct_above", 1),
        (r"^(.+?)(?:跌幅超过|跌超)([\d.]+)%?(?:时)?提醒我$", "pct_below", -1),
        (r"^(.+?)(?:跌破|低于)([\d.]+)元?(?:时)?提醒我$", "price_below", 1),
        (r"^(.+?)(?:涨到|突破)([\d.]+)元?(?:时)?提醒我$", "price_above", 1),
    )
    for pattern, kind, sign in natural_patterns:
        match = re.fullmatch(pattern, text)
        if match:
            try:
                value = float(match.group(2)) * sign
            except ValueError:
                return None
            return match.group(1).strip(), kind, value
    patterns = (
        (r"^(.+?)\s+(?:涨幅|涨超|上涨超过)\s*([\d.]+)\s*%?$", "pct_above", 1),
        (r"^(.+?)\s+(?:跌幅|跌超|下跌超过)\s*([\d.]+)\s*%?$", "pct_below", -1),
        (r"^(.+?)\s+(?:涨到|突破|高于)\s*([\d.]+)\s*元?$", "price_above", 1),
        (r"^(.+?)\s+(?:跌破|低于)\s*([\d.]+)\s*元?$", "price_below", 1),
    )
    for pattern, kind, sign in patterns:
        match = re.fullmatch(pattern, text)
        if match:
            try:
                value = float(match.group(2)) * sign
            except ValueError:
                return None
            if (
                value > 0
                if "above" in kind
                else value < 0
                if kind == "pct_below"
                else value > 0
            ):
                return match.group(1).strip(), kind, value
    return None


def _human_command(message: str) -> list[str] | None:
    text = message.strip()
    if not re.match(r"^[/!！]?股市(?:\s|$)", text):
        return None
    text = re.sub(r"^[/!！]?股市\s*", "", text, count=1).strip()
    return text.split() if text else ["帮助"]


def _is_trading_time(now: datetime) -> bool:
    if now.weekday() >= 5:
        return False
    current = now.time()
    return time(9, 30) <= current <= time(11, 30) or time(13, 0) <= current <= time(
        15, 0
    )


def _amount_text(amount: float) -> str:
    return money_amount(amount)


class Main(Star):
    """A-share market assistant plugin for AstrBot."""

    def __init__(self, context: Context, config: Any = None) -> None:
        super().__init__(context)
        self.config = config or {}
        data_root = (
            Path(get_astrbot_data_path()) / "plugin_data" / "astrbot_plugin_a_share"
        )
        self.store = JsonStore(data_root / "state.json")
        self.market = EastmoneyClient(
            timeout=float(self.config.get("request_timeout", 8)),
            cache_seconds=int(self.config.get("quote_cache_seconds", 15)),
        )
        self._scheduler_task: asyncio.Task | None = None
        self._sent_summaries: set[str] = set()
        self._alert_last_sent: dict[str, datetime] = {}

    async def initialize(self) -> None:
        self._scheduler_task = asyncio.create_task(
            self._scheduler(), name="a-share-scheduler"
        )
        logger.info("A股行情助手已启动")

    async def terminate(self) -> None:
        if self._scheduler_task:
            self._scheduler_task.cancel()
            try:
                await self._scheduler_task
            except asyncio.CancelledError:
                pass
        await self.market.close()

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_message(self, event: AstrMessageEvent):
        """Handle the plugin's explicit commands and narrowly matched natural requests."""
        message = (event.message_str or "").strip()
        user_id = str(event.get_sender_id())
        natural_symbol = extract_natural_add(message)
        if natural_symbol:
            try:
                result = await self._add_symbol(user_id, natural_symbol)
            except MarketDataError as exc:
                result = f"行情数据暂时不可用。{exc}"
            event.stop_event()
            yield event.plain_result(result)
            return

        natural_alert = parse_alert_request(message)
        if natural_alert and message.endswith("提醒我"):
            try:
                result = await self._create_alert(event, user_id, *natural_alert)
            except MarketDataError as exc:
                result = f"行情数据暂时不可用。{exc}"
            event.stop_event()
            yield event.plain_result(result)
            return

        parts = _human_command(message)
        if parts is None:
            return
        try:
            result = await self._dispatch(event, user_id, parts)
        except MarketDataError as exc:
            logger.warning("行情接口请求失败：%s", exc)
            result = f"行情数据暂时不可用。{exc}"
        except (KeyError, TypeError, ValueError, RuntimeError, OSError) as exc:
            logger.exception("处理 A股助手指令失败")
            result = f"处理失败，请稍后重试。({type(exc).__name__})"
        event.stop_event()
        yield event.plain_result(result)

    async def _dispatch(
        self, event: AstrMessageEvent, user_id: str, parts: list[str]
    ) -> str:
        action = parts[0].lower()
        args = parts[1:]
        if action in {"帮助", "help", "?"}:
            return self._help()
        if action in {"大盘", "指数", "行情"}:
            indices, stocks = await self.market.summary()
            return format_market_summary(indices, stocks)
        if action in {"自选", "自选股"}:
            items = await self.store.watchlist(user_id)
            return await self._watchlist_text(items)
        if action in {"添加", "加自选", "add"}:
            return await self._add_from_args(user_id, args)
        if action in {"删除", "移除", "remove"}:
            return await self._remove_from_args(user_id, args)
        if action in {"涨跌榜", "榜", "排行"}:
            return await self._watchlist_ranking(user_id, args)
        if action in {"热门板块", "板块"}:
            return await self._sector_command(args)
        if action in {"涨停", "跌停"}:
            return await self._limit_command("up" if action == "涨停" else "down")
        if action in {"提醒", "预警"}:
            return await self._alert_command(event, user_id, args)
        if action in {"早报", "收盘"}:
            return await self._broadcast_command(event, user_id, action, args)
        if action == "推送":
            if not args:
                return "用法：/股市 推送 早报 开启 或 /股市 推送 收盘 关闭"
            return await self._broadcast_command(event, user_id, args[0], args[1:])
        return self._help()

    async def _add_symbol(self, user_id: str, symbol: str) -> str:
        matches = await self.market.resolve_matches(symbol)
        if not matches:
            return f"没有找到“{symbol}”。可以试试股票代码，例如 600519。"
        if len(matches) > 1 and matches[0].name != symbol and matches[0].code != symbol:
            choices = "、".join(
                f"{stock.name}（{stock.code}）" for stock in matches[:5]
            )
            return f"“{symbol}”可能对应多个标的，请用代码指定：{choices}。"
        stock = matches[0]
        added, message = await self.store.add_watch(
            user_id,
            stock.code,
            stock.name,
            max_size=int(self.config.get("max_watchlist_size", 30)),
        )
        if not added:
            return f"{message}：{stock.name}（{stock.code}）"
        return f"{message}：{stock.name}（{stock.code}）"

    async def _add_from_args(self, user_id: str, args: list[str]) -> str:
        if not args:
            return "用法：/股市 添加 贵州茅台 或 直接说“把贵州茅台加到自选”。"
        return await self._add_symbol(user_id, " ".join(args))

    async def _remove_from_args(self, user_id: str, args: list[str]) -> str:
        if not args:
            return "用法：/股市 删除 贵州茅台"
        key = " ".join(args).strip().upper()
        items = await self.store.watchlist(user_id)
        target = next(
            (
                item
                for item in items
                if item.get("code", "").upper() == key
                or item.get("name", "").upper() == key
            ),
            None,
        )
        if target is None:
            target = next(
                (item for item in items if key in item.get("name", "").upper()), None
            )
        if target is None:
            return f"自选清单里没有“{key}”。"
        await self.store.remove_watch(user_id, target["code"])
        return f"已从自选移除：{target['name']}（{target['code']}）"

    async def _watchlist_text(self, items: list[dict[str, str]]) -> str:
        if not items:
            return "你的自选清单还是空的。可以说“把贵州茅台加到自选”。"
        quote_map = {stock.code: stock for stock in await self.market.stocks()}
        quotes = [
            quote_map[item["code"]] for item in items if item.get("code") in quote_map
        ]
        missing = [
            item.get("name", item.get("code", ""))
            for item in items
            if item.get("code") not in quote_map
        ]
        return format_watchlist(quotes, missing)

    async def _watchlist_ranking(self, user_id: str, args: list[str]) -> str:
        items = await self.store.watchlist(user_id)
        if not items:
            return "自选清单为空。先添加几只股票再看涨跌榜。"
        quote_map = {stock.code: stock for stock in await self.market.stocks()}
        quotes = [
            quote_map[item["code"]] for item in items if item.get("code") in quote_map
        ]
        mode = args[0] if args else "全部"
        if mode in {"上涨", "涨幅", "涨"}:
            quotes = [quote for quote in quotes if quote.change_pct > 0]
            quotes.sort(key=lambda quote: quote.change_pct, reverse=True)
            title = "📈 自选股上涨榜"
        elif mode in {"下跌", "跌幅", "跌"}:
            quotes = [quote for quote in quotes if quote.change_pct < 0]
            quotes.sort(key=lambda quote: quote.change_pct)
            title = "📉 自选股下跌榜"
        elif mode in {"异动", "成交额"}:
            quotes.sort(key=lambda quote: quote.amount, reverse=True)
            title = "⚡ 自选股成交额榜（异动观察）"
        else:
            quotes.sort(key=lambda quote: quote.change_pct, reverse=True)
            title = "⭐ 自选股涨跌榜"
        return format_stocks(quotes, title)

    async def _sector_command(self, args: list[str]) -> str:
        sectors = await self.market.sectors()
        if not args:
            ordered = sorted(
                sectors, key=lambda sector: sector.change_pct, reverse=True
            )
            return format_sectors(ordered)
        keyword = " ".join(args)
        sector = await self.market.board_by_name(keyword)
        if sector is None:
            candidates = [item for item in sectors if keyword in item.name][:5]
            if candidates:
                return "板块名称不唯一，请选择：" + "、".join(
                    item.name for item in candidates
                )
            return f"没有找到板块“{keyword}”。"
        constituents = await self.market.sector_constituents(sector.code)
        return format_sector_detail(sector, constituents)

    async def _limit_command(self, direction: str) -> str:
        stocks = await self.market.close_to_limit(direction)
        title = (
            "🚀 涨停候选（涨幅 ≥ 9.5%）"
            if direction == "up"
            else "🧊 跌停候选（跌幅 ≤ -9.5%）"
        )
        return format_stocks(stocks, title)

    async def _alert_command(
        self, event: AstrMessageEvent, user_id: str, args: list[str]
    ) -> str:
        if not args or args[0] in {"列表", "查看"}:
            state = await self.store.snapshot()
            alerts = [
                item
                for item in state.get("alerts", [])
                if item.get("user_id") == user_id
            ]
            if not alerts:
                return "你还没有设置提醒。示例：/股市 提醒 贵州茅台 涨幅 3"
            lines = ["🔔 我的提醒"]
            for i, alert in enumerate(alerts, 1):
                lines.append(
                    f"{i}. {alert['name']}（{alert['code']}）{self._alert_description(alert)}"
                )
            lines.append("用 /股市 提醒 删除 序号 移除提醒。")
            return "\n".join(lines)
        if args[0] in {"删除", "移除"} and len(args) >= 2 and args[1].isdigit():
            removed = await self.store.remove_alert(user_id, int(args[1]))
            return "提醒已删除。" if removed else "提醒序号无效。"
        parsed = parse_alert_request(" ".join(args))
        if not parsed:
            return "用法：/股市 提醒 贵州茅台 涨幅 3、/股市 提醒 宁德时代 跌破 180"
        symbol, kind, threshold = parsed
        return await self._create_alert(event, user_id, symbol, kind, threshold)

    async def _create_alert(
        self,
        event: AstrMessageEvent,
        user_id: str,
        symbol: str,
        kind: str,
        threshold: float,
    ) -> str:
        stock = await self.market.resolve_stock(symbol)
        if stock is None:
            matches = await self.market.resolve_matches(symbol)
            if len(matches) > 1:
                choices = "、".join(f"{s.name}（{s.code}）" for s in matches[:5])
                return f"标的名称不唯一，请使用代码：{choices}"
            return f"没有找到“{symbol}”。"
        alert = {
            "user_id": user_id,
            "umo": event.unified_msg_origin,
            "code": stock.code,
            "name": stock.name,
            "kind": kind,
            "threshold": threshold,
            "cooldown_minutes": int(self.config.get("alert_cooldown_minutes", 30)),
            "last_sent": "",
        }
        _added, message = await self.store.add_alert(alert)
        return f"{message}：{stock.name} {self._alert_description(alert)}，冷却 {alert['cooldown_minutes']} 分钟。"

    @staticmethod
    def _alert_description(alert: dict[str, Any]) -> str:
        threshold = float(alert["threshold"])
        kind = alert["kind"]
        if kind == "pct_above":
            return f"涨幅达到 {threshold:g}%"
        if kind == "pct_below":
            return f"跌幅达到 {abs(threshold):g}%"
        if kind == "price_above":
            return f"价格达到 {threshold:g} 元"
        return f"价格跌破 {threshold:g} 元"

    async def _broadcast_command(
        self, event: AstrMessageEvent, user_id: str, topic: str, args: list[str]
    ) -> str:
        normalized = {"早报": "morning", "收盘": "close"}.get(topic)
        if not normalized:
            return "主题应为早报或收盘。"
        if not args or args[0] not in {"开启", "打开", "关闭", "停用"}:
            return f"用法：/股市 {topic} 开启 或 /股市 {topic} 关闭（交易日 09:20 / 15:10 推送）"
        enabled = args[0] in {"开启", "打开"}
        await self.store.set_broadcast(
            event.unified_msg_origin, normalized, enabled, user_id=user_id
        )
        return f"已{'开启' if enabled else '关闭'}本会话的{topic}推送。"

    async def _scheduler(self) -> None:
        while True:
            now = datetime.now(CN_TZ)
            try:
                if now.weekday() < 5:
                    await self._run_daily_summaries(now)
                    if _is_trading_time(now) and now.minute % 1 == 0:
                        await self._check_alerts(now)
            except asyncio.CancelledError:
                raise
            except (MarketDataError, OSError, RuntimeError, ValueError, TypeError):
                logger.exception("A股助手定时轮询失败")
            await asyncio.sleep(
                max(5, int(self.config.get("scheduler_interval_seconds", 30)))
            )

    async def _run_daily_summaries(self, now: datetime) -> None:
        state = await self.store.snapshot()
        targets = state.get("broadcasts", {})
        if not targets:
            return
        due: list[tuple[str, str, str]] = []
        for umo, target in targets.items():
            if isinstance(target, dict):
                topics = target.get("topics", [])
                user_id = str(target.get("user_id", ""))
            else:
                topics = target
                user_id = ""
            for topic, due_time in (("morning", time(9, 20)), ("close", time(15, 10))):
                key = f"{now.date()}:{topic}:{umo}"
                window_end = (
                    datetime.combine(now.date(), due_time) + timedelta(minutes=5)
                ).time()
                if (
                    topic in topics
                    and due_time <= now.time() < window_end
                    and key not in self._sent_summaries
                ):
                    due.append((umo, topic, user_id))
                elif now.time() >= window_end:
                    self._sent_summaries.add(key)
        if not due:
            return
        data_available = True
        stocks: list[StockQuote] = []
        try:
            indices, stocks = await self.market.summary()
            sectors = sorted(
                await self.market.sectors(),
                key=lambda item: item.change_pct,
                reverse=True,
            )
            title = "🌅 A股早报" if due[0][1] == "morning" else "🌇 A股收盘总结"
            text = format_market_summary(indices, stocks).replace(
                "A股大盘速览", title, 1
            )
            text += "\n\n" + format_sectors(sectors[:5], "今日热门板块")
            if due[0][1] == "morning":
                text += "\n\n早报在开盘前生成，行情数字为最近可用数据，热门板块为最近交易日排名。"
            else:
                text += "\n\n涨停/跌停榜：使用 /股市 涨停 或 /股市 跌停 查看候选列表。"
        except MarketDataError as exc:
            data_available = False
            text = f"A股定时简报生成失败，行情服务暂不可用。{exc}"
        stock_map = {stock.code: stock for stock in stocks}
        for umo, topic, user_id in due:
            try:
                watch_items = await self.store.watchlist(user_id) if user_id else []
                watch_quotes = [
                    stock_map[item["code"]]
                    for item in watch_items
                    if item.get("code") in stock_map
                ]
                personalized = text
                if watch_items and data_available:
                    heading = (
                        "昨日自选股表现" if topic == "morning" else "自选股收盘表现"
                    )
                    personalized += "\n\n" + format_watchlist(watch_quotes).replace(
                        "⭐ 我的自选股", f"⭐ {heading}", 1
                    )
                await self.context.send_message(umo, self._message_chain(personalized))
                self._sent_summaries.add(f"{now.date()}:{topic}:{umo}")
            except (RuntimeError, OSError, ValueError, TypeError):
                logger.exception("定时推送发送失败：%s", topic)

    async def _check_alerts(self, now: datetime) -> None:
        state = await self.store.snapshot()
        alerts = state.get("alerts", [])
        if not alerts:
            return
        codes = list(dict.fromkeys(alert.get("code", "") for alert in alerts))
        quote_map = {
            stock.code: stock for stock in await self.market.quotes_by_codes(codes)
        }
        updates: list[tuple[dict[str, Any], StockQuote]] = []
        for alert in alerts:
            quote = quote_map.get(alert.get("code", ""))
            if not quote or not self._alert_triggered(alert, quote):
                continue
            last = alert.get("last_sent")
            try:
                last_dt = datetime.fromisoformat(last) if last else None
            except ValueError:
                last_dt = None
            cooldown = timedelta(minutes=int(alert.get("cooldown_minutes", 30)))
            if last_dt and now - last_dt < cooldown:
                continue
            updates.append((alert, quote))
        for alert, quote in updates:
            text = (
                f"🔔 自选提醒：{quote.name}（{quote.code}）现价 {quote.price:.2f} 元，"
                f"今日涨跌 {change_label(quote.change_pct)}。触发条件：{self._alert_description(alert)}。"
            )
            try:
                await self.context.send_message(alert["umo"], self._message_chain(text))
                alert["last_sent"] = now.isoformat()
                self._alert_last_sent[alert["code"]] = now
            except (RuntimeError, OSError, ValueError, TypeError):
                logger.exception("发送股票提醒失败：%s", alert.get("code"))
        if updates:

            def update_state(data: dict[str, Any]) -> None:
                current = data.get("alerts", [])
                sent_at = {
                    (
                        alert["user_id"],
                        alert["code"],
                        alert["kind"],
                        alert["threshold"],
                    ): alert["last_sent"]
                    for alert, _ in updates
                    if alert.get("last_sent")
                }
                for alert in current:
                    key = (
                        alert.get("user_id"),
                        alert.get("code"),
                        alert.get("kind"),
                        alert.get("threshold"),
                    )
                    if key in sent_at:
                        alert["last_sent"] = sent_at[key]

            await self.store.update(update_state)

    @staticmethod
    def _alert_triggered(alert: dict[str, Any], quote: StockQuote) -> bool:
        threshold = float(alert.get("threshold", 0))
        kind = alert.get("kind")
        if kind == "pct_above":
            return quote.change_pct >= threshold
        if kind == "pct_below":
            return quote.change_pct <= threshold
        if kind == "price_above":
            return quote.price >= threshold
        if kind == "price_below":
            return quote.price <= threshold
        return False

    @staticmethod
    def _message_chain(text: str):
        from astrbot.api import MessageChain

        return MessageChain().message(text)

    @staticmethod
    def _help() -> str:
        return (
            "📈 A股行情助手\n"
            "/股市 大盘 — 指数、涨跌家数和两市成交额\n"
            "/股市 添加 贵州茅台 — 添加自选，也支持“把茅台加到自选”\n"
            "/股市 自选 — 查看自选股；/股市 删除 茅台 — 移除\n"
            "/股市 涨跌榜 [上涨|下跌|异动] — 自选股排序\n"
            "/股市 热门板块 [板块名] — 热门板块或板块成分详情\n"
            "/股市 涨停、/股市 跌停 — 涨跌停候选\n"
            "/股市 提醒 茅台 涨幅 3 — 设置涨幅提醒\n"
            "/股市 提醒 宁德时代 跌破 180 — 设置价格提醒\n"
            "/股市 提醒 列表、/股市 提醒 删除 1 — 管理提醒\n"
            "/股市 早报 开启、/股市 收盘 开启 — 本会话定时简报\n"
            "注：公开行情可能延迟；涨跌停列表根据涨跌幅筛选，不代表交易所最终封板状态。"
        )
