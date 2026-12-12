"""群典插件间服务契约声明（AstrBot 4.30.4+ 生效，低版本自动降级）。"""

from __future__ import annotations

from typing import Any, Protocol

try:
    from astrbot.api.star import service_contract
except ImportError:  # 兼容 AstrBot 4.30.0–4.30.3

    def service_contract(service_id: str):  # type: ignore[misc]
        def decorate(contract: type) -> type:
            contract.__astrbot_service_id__ = service_id
            return contract

        return decorate


@service_contract("quotes-query")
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
        """按条件分页检索指定群的可用群典。

        Args:
            group_id: 目标 QQ 群号。
            keyword: 关键词（支持空格分隔多词 AND 匹配）。
            user_id: 限定参与或发表该群典的成员 QQ 号。
            partner_id: 与 user_id 共同出现的另一名成员 QQ 号。
            tag: 限定标签名（可不带 # 前缀）。
            only_starred: 仅返回典中典精选记录。
            sort: 排序方式，支持 recent、oldest、source、hot。
            limit: 返回条数上限（1–50）。
            offset: 分页偏移量。

        Returns:
            包含 total（总数）与 items（群典摘要字典列表）的字典。
        """
        ...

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
        """在指定群的可用记录中随机抽取 1–10 条群典详情。

        Args:
            group_id: 目标 QQ 群号。
            user_id: 限定成员 QQ 号。
            partner_id: 另一名同框成员 QQ 号。
            keyword: 关键词筛选。
            tag: 标签筛选。
            only_starred: 仅从典中典精选抽取。
            count: 抽取条数（1–10）。

        Returns:
            群典详情字典列表；无匹配或群受限时返回空列表。
        """
        ...

    async def get_quote(self, group_id: str, record_id: str) -> dict[str, Any] | None:
        """按完整 ID 或 4–32 位前缀读取单条群典详情。

        Args:
            group_id: 目标 QQ 群号。
            record_id: 完整记录 ID 或 4–32 位前缀（允许带 #）。

        Returns:
            匹配唯一有效记录时返回详情字典；不存在、多义、已软删或命中排除作者返回 None。
        """
        ...

    async def get_group_stats(self, group_id: str) -> dict[str, Any]:
        """返回指定群的汇总统计信息。

        Args:
            group_id: 目标 QQ 群号。

        Returns:
            包含总数、普通/转发数、含图数、精选数、最早/最近时间及标签总数的字典。
        """
        ...

    async def get_user_stats(
        self, group_id: str, user_id: str
    ) -> dict[str, Any] | None:
        """返回指定成员在群内的统计与排名。

        Args:
            group_id: 目标 QQ 群号。
            user_id: 成员 QQ 号。

        Returns:
            包含上典数、占比、排名、收录贡献数与最早/最近时间的字典；无数据返回 None。
        """
        ...

    async def get_ranking(
        self, group_id: str, *, kind: str = "authors", limit: int = 10
    ) -> list[dict[str, Any]]:
        """返回指定群的排行榜列表。

        Args:
            group_id: 目标 QQ 群号。
            kind: 榜单维度，支持 authors（上典榜）、recorders（收录榜）、hot（热门记录榜）。
            limit: 返回条数上限（1–30）。

        Returns:
            排行条目字典列表。
        """
        ...

    async def list_tags(self, group_id: str) -> list[dict[str, Any]]:
        """返回群内所有有效群典标签及计数。

        Args:
            group_id: 目标 QQ 群号。

        Returns:
            形如 [{"tag": str, "count": int}] 的列表，按数量降序排列。
        """
        ...


@service_contract("quotes-card")
class QuotesCardService(Protocol):
    """群典卡片渲染服务。

    生成的 PNG 文件位于插件临时目录，默认保留 10 分钟后由后台任务自动清理，
    调用方应只读使用路径并在需要持久化时自行复制。
    """

    async def render_record(
        self,
        group_id: str,
        record_id: str,
        *,
        theme: str | None = None,
        preset: str | None = None,
        show_id: bool | None = None,
    ) -> dict[str, Any]:
        """渲染已存档的普通群典或短合并转发为卡片图片。

        Args:
            group_id: 目标 QQ 群号。
            record_id: 完整记录 ID 或前缀。
            theme: 覆盖主题（light / dark）。
            preset: 覆盖卡片预设（paper / ink / modern / bubble）。
            show_id: 是否在页脚显示记录短 ID。

        Returns:
            形如 {"ok": bool, "paths": list[str], "error": str | None} 的字典。
        """
        ...

    async def render_quote(
        self,
        text: str,
        *,
        author_name: str = "群友",
        author_id: str | None = None,
        recorded_at: str = "",
        reply_author: str = "",
        reply_text: str = "",
        image_paths: list[str] | None = None,
        theme: str | None = None,
        preset: str | None = None,
    ) -> dict[str, Any]:
        """用群典卡片样式渲染任意一段文字、图片或引用内容。

        Args:
            text: 主体文案。
            author_name: 显示昵称。
            author_id: 可选作者 QQ 号，用于拉取缓存头像。
            recorded_at: 可选时间文本（默认当前时间）。
            reply_author: 可选被引用者昵称。
            reply_text: 可选被引用正文摘要。
            image_paths: 可选本地图片路径列表（最多 4 张，超限自动拒绝）。
            theme: 覆盖主题（light / dark）。
            preset: 覆盖卡片预设（paper / ink / modern / bubble）。

        Returns:
            形如 {"ok": bool, "paths": list[str], "error": str | None} 的字典。
        """
        ...


@service_contract("quotes-events")
class QuotesEventsService(Protocol):
    """群典生命周期事件订阅登记服务。

    参照 AstrBot 官方回调登记模式，调用方提供自身服务标识，
    事件发生时插件在后台异步回调订阅方的 on_quote_event(payload) 方法。
    """

    async def subscribe(
        self,
        plugin_id: str,
        service_id: str,
        events: list[str],
    ) -> dict[str, Any]:
        """登记群典生命周期事件回调服务。

        Args:
            plugin_id: 订阅方插件 ID（author/name 格式）。
            service_id: 订阅方接收回调的本地服务 ID（须提供 on_quote_event 异步方法）。
            events: 订阅事件名列表，可选 quote.added、quote.deleted、quote.restored、quote.starred。

        Returns:
            当前生效的登记信息字典；重复登记会覆盖原事件列表。
        """
        ...

    async def unsubscribe(self, plugin_id: str, service_id: str) -> bool:
        """取消指定回调服务的事件订阅。

        Args:
            plugin_id: 订阅方插件 ID。
            service_id: 订阅方服务 ID。

        Returns:
            若之前存在有效登记返回 True，否则返回 False。
        """
        ...


@service_contract("avatar-cache")
class AvatarCacheContract(Protocol):
    """共享 QQ 头像本地缓存服务（160x160 JPEG，带 TTL 刷新与 LRU 容量管理）。"""

    async def get_avatar_path(
        self, user_id: str, *, fetch_if_missing: bool = True
    ) -> str | None:
        """返回指定 QQ 的本地缓存头像绝对路径。

        Args:
            user_id: QQ 号字符串。
            fetch_if_missing: 缓存未命中或过期时是否联网拉取。

        Returns:
            本地 JPEG 绝对路径；无效 QQ、未命中且不拉取或下载失败时返回 None。
        """
        ...

    async def prefetch_avatars(self, user_ids: list[str]) -> dict[str, str | None]:
        """批量预取 QQ 头像到本地缓存（单次最多 30 个）。

        Args:
            user_ids: 待预取的 QQ 号列表。

        Returns:
            以 QQ 号为键、本地绝对路径或 None 为值的字典。
        """
        ...


@service_contract("quotes-ingest")
class QuotesIngestService(Protocol):
    """受控的外部群典写入服务。

    必须在配置中显式开启 service_ingest_enabled（并可配置 service_ingest_allowlist）才允许写入。
    """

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
        """提交一条普通群典到指定群。

        强制校验服务写入开关、来源插件白名单、群名单、禁止收录作者、文本与条数上限、内容去重；
        不自动向群聊发送回执，并在成功写入后派发带 source 标识的 quote.added 事件。

        Args:
            group_id: 目标 QQ 群号。
            author_id: 作者 QQ 号。
            author_name: 作者昵称快照。
            text: 正文文本。
            recorded_by_id: 收录触发者 QQ 号。
            recorded_by_name: 收录触发者昵称。
            source_plugin: 调用方插件标识（建议填 author/name）。
            tags: 可选标签列表。
            note: 可选备注文本。
            image_paths: 可选本地图片路径列表（最多 4 张）。
            source_message_id: 可选原消息 ID。
            source_sent_at: 可选原发表 ISO 时间。

        Returns:
            形如 {"status": "added" | "duplicate" | "rejected", "record_id": str | None, "reason": str | None} 的字典。
        """
        ...
