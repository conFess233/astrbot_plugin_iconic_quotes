"""提供给 AstrBot 宿主 Agent 的单工具群典查询入口（iconic_quotes）。"""

from __future__ import annotations

from typing import Any

try:
    from astrbot.api import FunctionTool, ToolExecResult
    from astrbot.api.agents import AstrAgentContext, ContextWrapper
except ImportError:  # 兼容旧路径导出
    from astrbot.core.agent.run_context import ContextWrapper
    from astrbot.core.agent.tool import FunctionTool, ToolExecResult
    from astrbot.core.astr_agent_context import AstrAgentContext

from .members import MemberService
from .permissions import PermissionService
from .plugin_services import QuotesQueryServiceImpl
from .settings import SettingsService

TOOL_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "action": {
            "type": "string",
            "enum": [
                "random",
                "search",
                "user",
                "pair",
                "ranking",
                "stats",
                "tags",
                "recent",
            ],
            "description": "查询动作：random随机抽典、search搜正文、user查某人语录与统计、pair查双人同框、ranking看排行、stats看群统计、tags看标签、recent看最新。",
        },
        "keyword": {
            "type": "string",
            "description": "search 或 random 使用的关键词。",
        },
        "target": {
            "type": "string",
            "description": "群成员 QQ 号、群名片或别名；user/pair 省略时默认当前提问者。",
        },
        "target2": {
            "type": "string",
            "description": "pair 查询中的另一名成员 QQ 号、群名片或别名。",
        },
        "tag": {
            "type": "string",
            "description": "标签筛选（可不带 #）。",
        },
        "kind": {
            "type": "string",
            "enum": ["authors", "recorders", "hot"],
            "description": "ranking 榜单维度：authors上典榜、recorders收录榜、hot热门播放榜。",
        },
        "limit": {
            "type": "integer",
            "minimum": 1,
            "maximum": 10,
            "description": "返回条数上限（1-10，默认 5）。",
        },
    },
    "required": ["action"],
}


def _format_quote_line(item: dict[str, Any]) -> str:
    author = (item.get("author") or {}).get("nickname") or "合并转发"
    text = str(item.get("text") or "").replace("\n", " ").strip() or "[图片/媒体]"
    if len(text) > 80:
        text = text[:80] + "…"
    star = "★" if item.get("starred") else ""
    tags = " ".join(f"#{t}" for t in (item.get("tags") or [])[:3])
    suffix = f" {tags}" if tags else ""
    return f"{star}[{author}] {text} (#{item['short_id']}{suffix})"


class IconicQuotesTool(FunctionTool[AstrAgentContext]):
    """面向宿主大模型的单工具群典只读查询，严格限定当前群。"""

    def __init__(
        self,
        *,
        settings: SettingsService,
        query: QuotesQueryServiceImpl,
        members: MemberService,
    ):
        super().__init__(
            name="iconic_quotes",
            description="查询当前 QQ 群的群典语录、成员名言、双人同框、排行榜、标签与统计。",
            parameters=TOOL_PARAMETERS,
        )
        self._settings = settings
        self._query = query
        self._members = members

    async def _resolve_target(
        self,
        event: Any,
        group_id: str,
        raw: str | None,
        values: dict[str, Any],
        *,
        default_self: bool,
    ) -> tuple[str | None, str | None]:
        token = str(raw or "").strip().lstrip("@")
        if not token:
            if default_self:
                return str(event.get_sender_id() or "") or None, None
            return None, None
        if token.isdigit():
            return token, None
        matches = await self._members.find_by_name(event, group_id, token, values)
        if not matches:
            return None, f"未在本群找到昵称匹配“{token}”的成员。"
        if len(matches) > 1:
            preview = "、".join(f"{name}({uid})" for uid, name in matches[:5])
            return None, f"匹配到多名成员：{preview}，请提供更精确的昵称或 QQ 号。"
        return matches[0][0], None

    async def call(
        self, context: ContextWrapper[AstrAgentContext], **kwargs: Any
    ) -> ToolExecResult:
        event = getattr(context.context, "event", None)
        if event is None or event.get_platform_name() != "aiocqhttp":
            return "群典查询仅在 QQ 群聊中可用。"
        group_id = str(event.get_group_id() or "")
        if not group_id:
            return "群典查询仅在 QQ 群聊中可用，私聊不可查询。"
        values = self._settings.for_group(group_id)
        if not values.get("llm_tool_enabled", True):
            return "当前群未启用群典大模型查询工具。"
        sender_id = str(event.get_sender_id() or "")
        if not PermissionService.list_allows(values, group_id, sender_id):
            return "当前群或用户无权使用群典查询。"

        action = str(kwargs.get("action") or "").strip().lower()
        keyword = str(kwargs.get("keyword") or "").strip()
        tag = str(kwargs.get("tag") or "").strip().lstrip("#") or None
        kind = str(kwargs.get("kind") or "authors").strip().lower()
        raw_limit = kwargs.get("limit")
        limit = max(1, min(10, int(raw_limit))) if isinstance(raw_limit, int) else 5

        if action == "stats":
            stats = await self._query.get_group_stats(group_id)
            return (
                f"本群共收录 {stats['total']} 条群典（普通 {stats['messages']} 条、"
                f"合并转发 {stats['forwards']} 条、含图 {stats['with_images']} 条、"
                f"典中典精选 {stats['starred']} 条、标签 {stats['tags_count']} 个）。"
            )

        if action == "tags":
            tags = await self._query.list_tags(group_id)
            if not tags:
                return "本群暂无群典标签。"
            parts = [f"#{row['tag']}({row['count']})" for row in tags[: limit * 2]]
            return "本群热门标签：" + "、".join(parts)

        if action == "ranking":
            if kind not in {"authors", "recorders", "hot"}:
                kind = "authors"
            rows = await self._query.get_ranking(group_id, kind=kind, limit=limit)
            if not rows:
                return "本群暂无排行数据。"
            if kind == "hot":
                lines = [
                    f"{r['rank']}. #{r['short_id']} ({r['send_count']}次) [{r['author']}] {r['text']}"
                    for r in rows
                ]
                return "热门群典榜：\n" + "\n".join(lines)
            title = "最勤快收录榜：" if kind == "recorders" else "群友上典榜："
            lines = [f"{r['rank']}. {r['nickname']}：{r['count']} 条" for r in rows]
            return title + "\n" + "\n".join(lines)

        if action == "recent":
            res = await self._query.search_quotes(
                group_id, tag=tag, sort="recent", limit=limit
            )
            items = res["items"]
            if not items:
                return "本群暂无符合条件的群典。"
            return "最新群典：\n" + "\n".join(_format_quote_line(i) for i in items)

        if action == "random":
            uid, err = await self._resolve_target(
                event, group_id, kwargs.get("target"), values, default_self=False
            )
            if err:
                return err
            items = await self._query.random_quote(
                group_id,
                user_id=uid,
                keyword=keyword,
                tag=tag,
                count=min(limit, 5),
            )
            if not items:
                return "未抽到符合条件的群典。"
            return "\n".join(_format_quote_line(i) for i in items)

        if action == "search":
            uid, err = await self._resolve_target(
                event, group_id, kwargs.get("target"), values, default_self=False
            )
            if err:
                return err
            if not keyword and not tag and not uid:
                return "search 需要提供 keyword、tag 或 target。"
            res = await self._query.search_quotes(
                group_id, keyword=keyword, user_id=uid, tag=tag, limit=limit
            )
            if not res["items"]:
                return "未找到匹配的群典。"
            lines = [_format_quote_line(i) for i in res["items"]]
            return f"共找到 {res['total']} 条（展示 {len(lines)} 条）：\n" + "\n".join(
                lines
            )

        if action == "user":
            uid, err = await self._resolve_target(
                event, group_id, kwargs.get("target"), values, default_self=True
            )
            if err:
                return err
            if not uid:
                return "无法确定目标成员，请提供昵称或 QQ 号。"
            stats = await self._query.get_user_stats(group_id, uid)
            samples = await self._query.random_quote(
                group_id, user_id=uid, count=min(limit, 3)
            )
            if not stats and not samples:
                return "该成员在本群暂无群典记录。"
            header = (
                f"{stats['nickname']}：上典 {stats['total']} 条"
                + (f"（第 {stats['rank']} 名）" if stats["rank"] else "")
                + f"，收录他人 {stats['recorded_count']} 条。"
                if stats
                else ""
            )
            sample_lines = [_format_quote_line(i) for i in samples]
            return "\n".join([line for line in [header, *sample_lines] if line])

        if action == "pair":
            uid1, err1 = await self._resolve_target(
                event, group_id, kwargs.get("target"), values, default_self=True
            )
            if err1:
                return err1
            uid2, err2 = await self._resolve_target(
                event, group_id, kwargs.get("target2"), values, default_self=False
            )
            if err2:
                return err2
            if not uid1 or not uid2:
                return "pair 需要提供两位成员（target 与 target2）。"
            res = await self._query.search_quotes(
                group_id,
                user_id=uid1,
                partner_id=uid2,
                keyword=keyword,
                tag=tag,
                limit=limit,
            )
            if not res["items"]:
                return "未找到这两位成员共同参与的群典。"
            lines = [_format_quote_line(i) for i in res["items"]]
            return f"共找到 {res['total']} 条同框群典：\n" + "\n".join(lines)

        return f"不支持的查询动作：{action}。"
