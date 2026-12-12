from typing import Any, Protocol

class QuotesIngestService(Protocol):
    """受控的外部群典写入服务。"""

    async def submit_quote(
        self,
        group_id: str,
        *,
        author_id: str,
        author_name: str,
        text: str,
        recorded_by_id: str,
        recorded_by_name: str,
        source_plugin: str,
        tags: list[str] | None = None,
        note: str = "",
        image_paths: list[str] | None = None,
        source_message_id: str | None = None,
        source_sent_at: str | None = None,
    ) -> dict[str, Any]:
        """提交一条普通群典到指定群。"""
