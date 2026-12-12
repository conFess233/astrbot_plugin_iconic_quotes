"""群典内部事件总线与 quotes-events 外部回调订阅分发。"""

from __future__ import annotations

import asyncio
from typing import Any

from astrbot.api import logger

from ..utils.timefmt import error_reason, now_iso

SUPPORTED_EVENTS = frozenset(
    {"quote.added", "quote.deleted", "quote.restored", "quote.starred"}
)
CALLBACK_TIMEOUT_SECONDS = 5.0


class QuoteEventBus:
    """维护外部插件的事件订阅登记，并异步隔离派发回调。"""

    def __init__(self, context: Any):
        self._context = context
        # (plugin_id, service_id) -> set[event_name]
        self._subscribers: dict[tuple[str, str], set[str]] = {}
        self._tasks: set[asyncio.Task[None]] = set()

    def subscribe(
        self, plugin_id: str, service_id: str, events: list[str]
    ) -> dict[str, Any]:
        pid = str(plugin_id or "").strip().lower()
        sid = str(service_id or "").strip().lower()
        if not pid or "/" not in pid or not sid:
            raise ValueError("plugin_id 必须为 author/name 格式且 service_id 不能为空")
        valid = {str(e).strip() for e in events if str(e).strip() in SUPPORTED_EVENTS}
        if not valid:
            raise ValueError(
                "events 至少包含一项有效事件：" + "、".join(sorted(SUPPORTED_EVENTS))
            )
        self._subscribers[(pid, sid)] = valid
        return {"plugin_id": pid, "service_id": sid, "events": sorted(valid)}

    def unsubscribe(self, plugin_id: str, service_id: str) -> bool:
        key = (
            str(plugin_id or "").strip().lower(),
            str(service_id or "").strip().lower(),
        )
        return self._subscribers.pop(key, None) is not None

    def subscriber_count(self) -> int:
        return len(self._subscribers)

    def emit(
        self,
        event_name: str,
        *,
        group_id: str,
        record_id: str,
        record_type: str = "message",
        author_id: str | None = None,
        participant_ids: list[str] | None = None,
        operator_id: str = "",
        source: str = "",
        tags: list[str] | None = None,
        text_preview: str = "",
    ) -> None:
        """非阻塞派发事件给所有匹配订阅方；不影响主业务流程。"""
        if event_name not in SUPPORTED_EVENTS or not self._subscribers:
            return
        registry = getattr(self._context, "service", None)
        if registry is None or not hasattr(registry, "require"):
            return
        targets = [
            (pid, sid)
            for (pid, sid), wanted in list(self._subscribers.items())
            if event_name in wanted
        ]
        if not targets:
            return
        payload = {
            "event": event_name,
            "group_id": str(group_id),
            "record_id": str(record_id),
            "short_id": str(record_id)[:8],
            "type": record_type,
            "author_id": author_id,
            "participant_ids": list(participant_ids or []),
            "operator_id": str(operator_id),
            "source": str(source),
            "tags": list(tags or []),
            "text_preview": str(text_preview or "")[:120],
            "timestamp": now_iso(),
        }
        for pid, sid in targets:
            task = asyncio.create_task(self._dispatch(registry, pid, sid, payload))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def _dispatch(
        self,
        registry: Any,
        plugin_id: str,
        service_id: str,
        payload: dict[str, Any],
    ) -> None:
        try:
            handle = await registry.require(
                plugin_id=plugin_id, service_id=service_id, timeout=0
            )
            await asyncio.wait_for(
                handle.on_quote_event(payload), timeout=CALLBACK_TIMEOUT_SECONDS
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 外部回调失败只写日志，不能波及群典主流程。
            logger.warning(
                "群典：事件回调失败；目标=%s:%s，事件=%s，原因=%s",
                plugin_id,
                service_id,
                payload["event"],
                error_reason(exc),
            )

    async def close(self) -> None:
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        self._subscribers.clear()
