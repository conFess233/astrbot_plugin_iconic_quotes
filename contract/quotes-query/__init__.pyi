from typing import Any, Protocol

class QuotesQueryService(Protocol):
    """群典只读查询与统计服务。

    所有查询自动按群隔离并遵守本插件的群黑白名单、软删除过滤与禁止收录作者名单；
    参数与返回值均为纯 JSON 可序列化数据。
    """

    async def search_quotes(
        self,
        group_id: str,
        *,
        keyword: str = "",
        user_id: str | None = None,
        partner_id: str | None = None,
        tag: str | None = None,
        only_starred: bool = False,
        sort: str = "recent",
        limit: int = 20,
        offset: int = 0,
    ) -> dict[str, Any]:
        """按条件分页检索指定群的可用群典。"""

    async def random_quote(
        self,
        group_id: str,
        *,
        user_id: str | None = None,
        partner_id: str | None = None,
        keyword: str = "",
        tag: str | None = None,
        only_starred: bool = False,
        count: int = 1,
    ) -> list[dict[str, Any]]:
        """在指定群的可用记录中随机抽取 1–10 条群典详情。"""

    async def get_quote(self, group_id: str, record_id: str) -> dict[str, Any] | None:
        """按完整 ID 或 4–32 位前缀读取单条群典详情。"""

    async def get_group_stats(self, group_id: str) -> dict[str, Any]:
        """返回指定群的汇总统计信息。"""

    async def get_user_stats(
        self, group_id: str, user_id: str
    ) -> dict[str, Any] | None:
        """返回指定成员在群内的统计与排名。"""

    async def get_ranking(
        self, group_id: str, *, kind: str = "authors", limit: int = 10
    ) -> list[dict[str, Any]]:
        """返回指定群的排行榜列表。"""

    async def list_tags(self, group_id: str) -> list[dict[str, Any]]:
        """返回群内所有有效群典标签及计数。"""
