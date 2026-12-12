"""AstrBot 群典插件入口：注册 Handler、组装服务、插件间契约与生命周期。"""

from __future__ import annotations

import asyncio
import random
import time
from pathlib import Path
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star
from astrbot.api.util import get_astrbot_plugin_data_path

from .services.avatar_cache import AvatarCacheService
from .services.backup import BackupService
from .services.capture import QuoteCapture
from .services.command_parser import (
    COMMAND_EVENT_KEY,
    STAR_TOGGLE_WORDS,
    UNDO_WORDS,
    CallInput,
    call_input,
    capture_source_count,
    is_bot_message,
    is_command_event,
    route_add_command,
    route_keyword,
    route_query_command,
)
from .services.events import QuoteEventBus
from .services.forward_builder import ForwardBuilder
from .services.llm_tools import IconicQuotesTool
from .services.media import MediaStore
from .services.members import MemberService
from .services.onebot import OneBotCapabilities
from .services.operations import QuoteOperations
from .services.permissions import PermissionService
from .services.plugin_services import (
    QuotesQueryServiceImpl,
    build_service_registrations,
)
from .services.proactive import Scheduler, SessionRegistry
from .services.renderer import CardRenderer
from .services.sender import Sender
from .services.settings import GROUP_DATA_KEYS, SettingsService
from .services.storage import QuoteStorage
from .services.t2i import T2IClient
from .services.web_api import WebApi
from .utils.help import is_legacy_default_help
from .utils.timefmt import error_reason
from .utils.validation import match_command_syntax, strip_trailing_punctuation

PLUGIN_NAME = "astrbot_plugin_iconic_quotes"
ORPHAN_GRACE_SECONDS = 86400


class IconicQuotesPlugin(Star):
    """记录、检索、展示与共享 OneBot 11 QQ 群聊金句。"""

    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context, config)
        self.config = config
        self.settings = SettingsService(config)
        plugin_data = Path(get_astrbot_plugin_data_path())
        self.data_root = plugin_data / PLUGIN_NAME
        self.storage = QuoteStorage(self.data_root / "quotes.sqlite3")
        self.media = MediaStore(self.data_root / "media")
        self.members = MemberService()
        self.capabilities = OneBotCapabilities()
        self.events = QuoteEventBus(context)
        self.avatars = AvatarCacheService(self.storage, self.data_root / "avatars")
        self.builder = ForwardBuilder(self.media)
        # 未单独配置文转图服务时走 AstrBot 的 html_render；用 lambda 便于测试替换。
        self.t2i = T2IClient(
            lambda *args, **kwargs: self.html_render(*args, **kwargs),
            self.data_root / "tmp",
        )
        self.cards = CardRenderer(self.t2i, self.media, self.avatars)
        self.operations = QuoteOperations(
            settings=self.settings,
            storage=self.storage,
            media=self.media,
            capture=QuoteCapture(
                self.media,
                self.members,
                self.avatars.reserve,
                capabilities=self.capabilities,
            ),
            members=self.members,
            permissions=PermissionService(self.members),
            avatars=self.avatars,
            builder=self.builder,
            sender=Sender(self.builder, capabilities=self.capabilities),
            cards=self.cards,
            events=self.events,
        )
        self.backups = BackupService(
            self.storage, self.media, self.data_root / "backups"
        )
        self.sessions = SessionRegistry(self.storage)
        self.scheduler = Scheduler(
            context=context,
            settings=self.settings,
            storage=self.storage,
            operations=self.operations,
            backups=self.backups,
            sessions=self.sessions,
            plugin_name=PLUGIN_NAME,
        )
        self.registered_services: list[str] = []
        self.web = WebApi(
            config=config,
            settings=self.settings,
            storage=self.storage,
            media=self.media,
            avatars=self.avatars,
            members=self.members,
            backups=self.backups,
            cards=self.cards,
            operations=self.operations,
            data_root=self.data_root,
            context=context,
            sessions=self.sessions,
            capabilities=self.capabilities,
            events=self.events,
            registered_services=lambda: list(self.registered_services),
        )
        self.llm_tool = IconicQuotesTool(
            settings=self.settings,
            query=QuotesQueryServiceImpl(self.settings, self.storage, self.media),
            members=self.members,
        )
        if hasattr(self.context, "add_llm_tools"):
            self.context.add_llm_tools(self.llm_tool)
        legacy_subdir = str(config.get("storage_subdir") or "iconic_quotes").strip(
            "/\\"
        )
        self._legacy_roots = [
            self.data_root / legacy_subdir,
            plugin_data / legacy_subdir,
        ]
        for route, handler, methods, description in self.web.routes():
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/{route}", handler, methods, description
            )

    async def initialize(self) -> None:
        """打开数据库、按需迁移旧数据、载入群级配置并注册插件间服务。"""
        self.media.ensure()
        await self.storage.open()
        if not await self.storage.meta("legacy_v1_migrated"):
            from .services.legacy_import import LegacyMigrator

            await LegacyMigrator(
                self.storage, self.media, self.avatars.directory
            ).migrate(self._legacy_roots)
        await self._load_group_settings()
        await self._clean_legacy_help_template()
        await self.avatars.initialize()
        await self._sweep_orphan_media()
        await asyncio.to_thread(self.backups.sweep)
        await asyncio.to_thread(self.t2i.sweep)
        await asyncio.to_thread(self.t2i.sweep_service_cards, 0)
        await self.sessions.load()
        self.scheduler.start()
        self._register_plugin_services()
        logger.info("群典：初始化完成")

    def _register_plugin_services(self) -> None:
        """向 AstrBot 4.30.4+ 注册五项插件间服务；4.30.0–4.30.3 自动降级跳过。"""
        registry = getattr(self.context, "service", None)
        if registry is None or not hasattr(registry, "provide"):
            self.registered_services = []
            return
        registrations = build_service_registrations(
            settings=self.settings,
            storage=self.storage,
            media=self.media,
            avatars=self.avatars,
            cards=self.cards,
            operations=self.operations,
            events=self.events,
        )
        registry.provide(*registrations)
        self.registered_services = [
            str(getattr(contract, "__astrbot_service_id__", ""))
            for contract, _ in registrations
        ]
        logger.info("群典：已注册插件服务 %s", "、".join(self.registered_services))

    async def _load_group_settings(self) -> None:
        """群级覆盖与别名以 SQLite 为准；1.x 存在宿主配置中的旧值迁入后清空。"""
        overrides, aliases = await self.storage.group_settings()
        legacy = {key: self.config.get(key) for key in GROUP_DATA_KEYS}
        if any(legacy.values()):
            if overrides or aliases:
                logger.warning("群典：宿主配置与数据库都有群级配置，以数据库为准")
            else:
                probe = SettingsService(self.config)
                probe.attach_group_data(
                    legacy["group_overrides"] or {}, legacy["author_aliases"] or {}
                )
                values = probe.global_settings()
                overrides, aliases = values["group_overrides"], values["author_aliases"]
                await self.storage.save_group_settings(overrides, aliases)
                logger.info("群典：群级覆盖与作者别名已迁入数据库")
            for key in GROUP_DATA_KEYS:
                self.config[key] = {}
            try:
                await asyncio.to_thread(self.config.save_config)
            except Exception as exc:  # noqa: BLE001 - 数据已入库，清理宿主旧值失败只影响冗余。
                logger.warning("群典：清理宿主旧配置失败，原因=%s", error_reason(exc))
        self.settings.attach_group_data(overrides, aliases)

    async def _clean_legacy_help_template(self) -> None:
        """仅当帮助模板严格等于旧版内置默认文案时自动清空，让 3.0 新帮助生效。"""
        current = str(self.config.get("help_overview_template") or "")
        if not current or not is_legacy_default_help(current):
            return
        self.config["help_overview_template"] = ""
        self.settings.invalidate()
        try:
            await asyncio.to_thread(self.config.save_config)
            logger.info("群典：已自动将旧版默认帮助模板升级为 3.0 内置帮助")
        except Exception as exc:  # noqa: BLE001
            logger.warning("群典：保存升级后的帮助模板失败，原因=%s", error_reason(exc))

    async def _sweep_orphan_media(self) -> None:
        """删除磁盘上未登记且超过一天的媒体文件（收录中断留下的孤儿）。"""
        registered = await self.storage.media_rows()

        def sweep() -> int:
            removed = 0
            cutoff = time.time() - ORPHAN_GRACE_SECONDS
            for sha256, path in self.media.files():
                if sha256 not in registered and path.stat().st_mtime < cutoff:
                    path.unlink(missing_ok=True)
                    removed += 1
            return removed

        if removed := await asyncio.to_thread(sweep):
            logger.info("群典：已清理 %s 个未引用的媒体文件", removed)

    async def terminate(self) -> None:
        """停用或重载时释放待确认状态、猜猜看、事件总线、网络资源与数据库连接。"""
        self.operations.pending_deletions.clear()
        await self.operations.guess_game.close()
        await self.events.close()
        await self.scheduler.stop()
        await self.web.close()
        await self.avatars.close()
        await self.t2i.close()
        await self.storage.close()
        logger.info("群典：已停止")

    # 指令 -------------------------------------------------------------

    def _wake_prefixes(self, event: AstrMessageEvent) -> Any:
        # 4.30 起框架记录本次实际消费的唤醒前缀，并支持按会话覆盖前缀，优先用它。
        consumed = event.get_extra("_consumed_wake_prefix")
        if isinstance(consumed, str) and consumed:
            return [consumed]
        try:
            return self.context.get_config(
                getattr(event, "unified_msg_origin", None)
            ).get("wake_prefix", ["/"])
        except Exception:  # noqa: BLE001 - 兼容不同 AstrBot 配置代理实现。
            return ["/"]

    def _call(self, event: AstrMessageEvent) -> CallInput:
        """指令处理器用：正文已去掉当前会话配置的唤醒前缀。"""
        return call_input(event, self._wake_prefixes(event))

    def _values(self, event: AstrMessageEvent) -> dict[str, Any]:
        group_id = str(event.get_group_id() or "")
        return (
            self.settings.for_group(group_id)
            if group_id
            else self.settings.global_settings()
        )

    @filter.command("添加群典")
    async def add_quote(self, event: AstrMessageEvent, argument: str = ""):
        """收录当前消息引用的一条消息、连录上下文或合并转发。"""
        call = self._call(event)
        route = route_add_command(call)
        if route is None:
            return
        event.set_extra(COMMAND_EVENT_KEY, True)
        await self._run_route(event, "add", route.argument, "command", call=call)

    @filter.command("群典")
    async def query_quote(self, event: AstrMessageEvent, argument: str = ""):
        """随机发送群典，或执行 info/排行/搜/最新/热门/精选/猜猜/月报/图/查/help 子命令。"""
        call = self._call(event)
        route = route_query_command(call, self._values(event))
        if route is None:
            return
        event.set_extra(COMMAND_EVENT_KEY, True)
        await self._run_route(
            event, route.operation, route.argument, "command", call=call
        )

    @filter.command("爆典")
    async def burst_quote(self, event: AstrMessageEvent, argument: str = ""):
        """分页获取当前群中指定成员参与的全部群典记录。"""
        call = self._call(event)
        matched, page = match_command_syntax(call.text, ["爆典"])
        if not matched:
            return
        event.set_extra(COMMAND_EVENT_KEY, True)
        await self._run_route(event, "burst", page, "command", call=call)

    @filter.command("删除群典")
    async def delete_quote(self, event: AstrMessageEvent, keyword: str = ""):
        """预览正文或 ID 匹配的记录，并创建删除确认。"""
        call = self._call(event)
        matched, search = match_command_syntax(call.text, ["删除群典"])
        if not matched:
            return
        event.set_extra(COMMAND_EVENT_KEY, True)
        await self.operations.run(
            event,
            "delete",
            lambda current, ctx: self.operations.prepare_delete(
                current, ctx, search or ""
            ),
            trigger_source="command",
            call=call,
        )

    @filter.command("确认删除")
    async def confirm_delete(self, event: AstrMessageEvent):
        """在 60 秒内确认当前用户最近一次删除预览。"""
        call = self._call(event)
        if strip_trailing_punctuation(call.text) not in {"确认删除", "/确认删除"}:
            return
        event.set_extra(COMMAND_EVENT_KEY, True)
        await self.operations.run(
            event,
            "delete",
            self.operations.confirm_delete,
            trigger_source="command",
            call=call,
        )

    @filter.event_message_type(filter.EventMessageType.ALL, priority=50)
    async def keyword_listener(self, event: AstrMessageEvent):
        """处理无前缀关键词、猜猜看抢答、引用回执快捷操作、戳一戳与表情投票。"""
        await self._note_session(event)
        raw = getattr(event.message_obj, "raw_message", None)
        if isinstance(raw, dict) and raw.get("post_type") == "notice":
            if raw.get("notice_type") == "group_msg_emoji_like":
                await self._handle_reaction(event, raw)
            else:
                await self._handle_poke(event, raw)
            return
        if is_command_event(event, self._wake_prefixes(event)) or is_bot_message(event):
            return
        call = call_input(event)
        if await self.operations.handle_guess_message(event, call):
            event.should_call_llm(False)
            event.stop_event()
            return
        if not call.text:
            return
        has_source = capture_source_count(event) > 0
        replied_bot_link = False
        stripped = strip_trailing_punctuation(call.text)
        if (
            has_source
            and not call.targets
            and (stripped in UNDO_WORDS or stripped in STAR_TOGGLE_WORDS)
        ):
            replied_bot_link = (
                await self.operations.lookup_replied_link(event)
            ) is not None
        route = route_keyword(
            call,
            self._values(event),
            has_source=has_source,
            replied_bot_link=replied_bot_link,
        )
        if route is None:
            return
        event.stop_event()
        await self._run_route(
            event, route.operation, route.argument, "keyword", call=call
        )

    async def _run_route(
        self,
        event: AstrMessageEvent,
        operation: str,
        argument: str | None,
        source: str,
        *,
        call: CallInput | None = None,
    ) -> None:
        ops = self.operations
        actions = {
            "add": lambda current, ctx: ops.add(current, ctx, argument),
            "info": ops.info,
            "help": ops.help,
            "rank": ops.rank,
            "query": lambda current, ctx: ops.query(current, ctx, argument),
            "burst": lambda current, ctx: ops.burst(current, ctx, argument),
            "search_list": lambda current, ctx: ops.search_list(current, ctx, argument),
            "recent": lambda current, ctx: ops.recent(current, ctx, argument),
            "hot": lambda current, ctx: ops.hot(current, ctx, argument),
            "starred": lambda current, ctx: ops.query(
                current, ctx, argument, only_starred=True
            ),
            "guess": ops.start_guess,
            "guess_rank": ops.guess_rank,
            "report": lambda current, ctx: ops.report(current, ctx, argument),
            "chat_card": lambda current, ctx: ops.render_chat_card(
                current, ctx, argument
            ),
            "lookup_user": lambda current, ctx: ops.lookup_user_query(
                current, ctx, argument
            ),
            "undo": ops.undo_by_reply,
            "star_toggle": ops.toggle_star_by_reply,
        }
        permission_map = {
            "rank": "info",
            "report": "info",
            "search_list": "query",
            "recent": "query",
            "hot": "query",
            "starred": "query",
            "guess": "query",
            "guess_rank": "query",
            "chat_card": "query",
            "lookup_user": "query",
            "undo": "undo",
            "star_toggle": "add",
        }
        permission = permission_map.get(operation, operation)
        await ops.run(
            event,
            operation,
            actions[operation],
            trigger_source=source,
            permission=permission,
            call=call,
        )

    async def _note_session(self, event: AstrMessageEvent) -> None:
        """记住群会话供定时推送使用；失败不能影响消息处理。"""
        try:
            await self.sessions.note(event)
        except Exception as exc:  # noqa: BLE001 - 这只是辅助信息。
            logger.debug("群典：记录群会话失败，原因=%s", error_reason(exc))

    async def _handle_reaction(self, event: AstrMessageEvent, raw: dict) -> None:
        """NapCat 的群表情回应通知：机器人自己的回应不计票。"""
        if (
            event.get_platform_name() != "aiocqhttp"
            or not event.get_group_id()
            or not raw.get("user_id")
            or str(raw["user_id"]) == str(event.get_self_id())
        ):
            return
        await self.operations.reaction(event, raw)

    async def _handle_poke(self, event: AstrMessageEvent, raw: dict) -> None:
        """消费当前群成员戳机器人的通知，支持触发概率与事件透传控制。"""
        if (
            event.get_platform_name() != "aiocqhttp"
            or raw.get("notice_type") != "notify"
            or raw.get("sub_type") != "poke"
            or not event.get_group_id()
            or str(raw.get("target_id", "")) != str(event.get_self_id())
            or not raw.get("user_id")
            or str(raw["user_id"]) == str(event.get_self_id())
        ):
            return
        values = self.settings.for_group(str(event.get_group_id()))
        if not values["poke_enabled"]:
            return
        prob = int(values.get("poke_probability", 100))
        if prob <= 0 or (prob < 100 and random.randint(1, 100) > prob):
            return
        if values.get("poke_stop_event", True):
            event.stop_event()
        await self.operations.run(
            event, "query", self.operations.poke, trigger_source="poke"
        )
