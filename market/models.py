from __future__ import annotations

from dataclasses import dataclass


def _safe_int(value: object) -> int:
    try:
        return int(float(value or 0))
    except (TypeError, ValueError):
        return 0


@dataclass(frozen=True, slots=True)
class StockQuote:
    code: str
    name: str
    price: float
    change_pct: float
    change: float
    volume: int
    amount: float
    high: float
    low: float
    open: float
    previous_close: float
    market: str = "A股"
    board: str = ""

    @classmethod
    def from_eastmoney(cls, row: dict) -> StockQuote | None:
        try:
            code = str(row.get("f12") or "").strip()
            name = str(row.get("f14") or "").strip()
            price = float(row.get("f2") or 0)
            previous = float(row.get("f18") or 0)
            pct = float(row.get("f3") or 0)
            change = float(row.get("f4") or 0)
            if not code or not name or price <= 0:
                return None
            return cls(
                code=code,
                name=name,
                price=price,
                change_pct=pct,
                change=change,
                volume=int(float(row.get("f5") or 0)),
                amount=float(row.get("f6") or 0),
                high=float(row.get("f15") or 0),
                low=float(row.get("f16") or 0),
                open=float(row.get("f17") or 0),
                previous_close=previous,
                market="A股",
            )
        except (TypeError, ValueError):
            return None


@dataclass(frozen=True, slots=True)
class IndexQuote:
    code: str
    name: str
    price: float
    change_pct: float
    change: float
    amount: float

    @classmethod
    def from_eastmoney(cls, row: dict) -> IndexQuote | None:
        try:
            price = float(row.get("f2") or 0)
            if price <= 0:
                return None
            return cls(
                code=str(row.get("f12") or ""),
                name=str(row.get("f14") or ""),
                price=price,
                change_pct=float(row.get("f3") or 0),
                change=float(row.get("f4") or 0),
                amount=float(row.get("f6") or 0),
            )
        except (TypeError, ValueError):
            return None


@dataclass(frozen=True, slots=True)
class SectorQuote:
    code: str
    name: str
    change_pct: float
    amount: float
    up_count: int
    down_count: int

    @classmethod
    def from_eastmoney(cls, row: dict) -> SectorQuote | None:
        try:
            code = str(row.get("f12") or "")
            name = str(row.get("f14") or "")
            if not code or not name:
                return None
            return cls(
                code=code,
                name=name,
                change_pct=float(row.get("f3") or 0),
                amount=float(row.get("f6") or 0),
                up_count=_safe_int(row.get("f104")),
                down_count=_safe_int(row.get("f105")),
            )
        except (TypeError, ValueError):
            return None
