from typing import Any, Protocol

class QuotesEventsService(Protocol):
    """群典生命周期事件订阅登记服务。"""

    async def subscribe(
        self,
        plugin_id: str,
        service_id: str,
        events: list[str],
    ) -> dict[str, Any]:
        """登记群典生命周期事件回调服务。"""

    async def unsubscribe(self, plugin_id: str, service_id: str) -> bool:
        """取消指定回调服务的事件订阅。"""
