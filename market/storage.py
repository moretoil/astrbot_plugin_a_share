from __future__ import annotations

import asyncio
import json
import os
import tempfile
from pathlib import Path
from typing import Any


class JsonStore:
    """Atomic JSON persistence for user watchlists, alerts, and push targets."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = asyncio.Lock()

    def _read(self) -> dict[str, Any]:
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
            return value if isinstance(value, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _write(self, value: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_path = tempfile.mkstemp(
            prefix="watchlists-", suffix=".tmp", dir=self.path.parent
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(value, stream, ensure_ascii=False, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_path, self.path)
        finally:
            if os.path.exists(temp_path):
                os.unlink(temp_path)

    async def snapshot(self) -> dict[str, Any]:
        async with self._lock:
            return await asyncio.to_thread(self._read)

    async def update(self, mutator) -> Any:
        async with self._lock:
            data = await asyncio.to_thread(self._read)
            result = mutator(data)
            await asyncio.to_thread(self._write, data)
            return result

    async def watchlist(self, user_id: str) -> list[dict[str, str]]:
        data = await self.snapshot()
        return data.get("watchlists", {}).get(user_id, [])

    async def add_watch(
        self, user_id: str, code: str, name: str, max_size: int = 30
    ) -> tuple[bool, str]:
        def apply(data: dict[str, Any]) -> tuple[bool, str]:
            watchlists = data.setdefault("watchlists", {})
            items = watchlists.setdefault(user_id, [])
            if any(item.get("code") == code for item in items):
                return False, "已经在自选里了"
            if len(items) >= max_size:
                return False, f"自选股已达到上限（{max_size} 只）"
            items.append({"code": code, "name": name})
            return True, "已加入"

        return await self.update(apply)

    async def remove_watch(self, user_id: str, code: str) -> bool:
        def apply(data: dict[str, Any]) -> bool:
            watchlists = data.setdefault("watchlists", {})
            items = watchlists.setdefault(user_id, [])
            remaining = [item for item in items if item.get("code") != code]
            removed = len(remaining) != len(items)
            watchlists[user_id] = remaining
            return removed

        return await self.update(apply)

    async def add_alert(
        self, alert: dict[str, Any], max_size: int = 20
    ) -> tuple[bool, str]:
        def apply(data: dict[str, Any]) -> tuple[bool, str]:
            alerts = data.setdefault("alerts", [])
            user_alerts = [
                item for item in alerts if item.get("user_id") == alert["user_id"]
            ]
            if len(user_alerts) >= max_size:
                return False, f"提醒数量已达到上限（{max_size} 条）"
            if any(
                item.get("code") == alert["code"]
                and item.get("kind") == alert["kind"]
                and item.get("threshold") == alert["threshold"]
                for item in user_alerts
            ):
                return False, "相同的提醒已经存在"
            alerts.append(alert)
            return True, "提醒已添加"

        return await self.update(apply)

    async def remove_alert(self, user_id: str, index: int) -> bool:
        def apply(data: dict[str, Any]) -> bool:
            alerts = data.setdefault("alerts", [])
            indexes = [
                i for i, item in enumerate(alerts) if item.get("user_id") == user_id
            ]
            if index < 1 or index > len(indexes):
                return False
            del alerts[indexes[index - 1]]
            return True

        return await self.update(apply)

    async def set_broadcast(
        self, umo: str, topic: str, enabled: bool, user_id: str = ""
    ) -> None:
        def apply(data: dict[str, Any]) -> None:
            targets = data.setdefault("broadcasts", {})
            current = targets.get(umo, [])
            topics = (
                set(current.get("topics", []))
                if isinstance(current, dict)
                else set(current)
            )
            owner = (
                current.get("user_id", user_id)
                if isinstance(current, dict)
                else user_id
            )
            if enabled:
                topics.add(topic)
            else:
                topics.discard(topic)
            if topics:
                targets[umo] = {"topics": sorted(topics), "user_id": owner or user_id}
            else:
                targets.pop(umo, None)

        await self.update(apply)
