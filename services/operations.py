"""聊天侧业务流程：分通道冷却、收录/连录/撤回、多维检索、爆典、猜猜看、月报、投票与删除。"""

from __future__ import annotations

import asyncio
import contextlib
import math
import random
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import astrbot.api.message_components as Comp
from astrbot.api import logger

from ..models import QuoteRecord
from ..utils.hashing import (
    calculate_record_hash,
    normalize_search,
    split_search_terms,
)
from ..utils.help import build_help_text, operation_usage
from ..utils.randomization import resolve_send_count
from ..utils.timefmt import display_record_time, error_reason, local_time
from ..utils.validation import extract_tags, parse_record_id
from .avatar_cache import AvatarCacheService
from .capture import CaptureError, CaptureSession, QuoteCapture
from .command_parser import CallInput, call_input, capture_source_count, parse_add_tail
from .cooldown import GroupCooldown, channel_for
from .events import QuoteEventBus
from .forward_builder import BurstHeader, ForwardBuilder, missing_reply_warning
from .guess_game import GuessGameService, GuessSession
from .insights import build_report_data, compute, ranking_text, user_text
from .media import MediaStore
from .members import MemberService, RoleLookupError
from .onebot import raw_reply_data
from .permissions import PermissionService
from .reactions import ReactionTracker
from .renderer import CardRenderer
from .sender import AmbiguousSendError, OperationContext, Sender
from .settings import SettingsService
from .storage import DuplicateQuoteError, QuoteStorage, StorageError

Action = Callable[[Any, OperationContext], Awaitable[None]]

OPERATION_LABELS = {
    "add": "添加",
    "query": "查询",
    "burst": "爆典发送",
    "info": "统计查询",
    "delete": "删除",
    "help": "帮助",
    "undo": "撤回",
    "star": "精选",
    "guess": "猜猜看",
    "report": "月报",
    "search_list": "列表搜索",
}
RESULT_LABELS = {
    "success": "成功",
    "cooldown": "被冷却",
    "unsupported_platform_or_session": "平台不支持",
    "list_blocked": "被名单拦截",
    "permission_lookup_failed": "权限检查失败",
    "permission_denied": "权限不足",
    "duplicate": "重复记录",
    "operation_failed": "失败",
    "usage_error": "参数错误",
}
DELETE_CONFIRM_SECONDS = 60
RANKING_LIMIT = 10
RANDOM_BATCH = 20
SEARCH_LIST_LIMIT = 8


class UsageError(ValueError):
    """已识别插件操作，但调用参数或来源格式不完整。"""

    def __init__(self, message: str, operation: str):
        super().__init__(message)
        self.operation = operation


@dataclass(slots=True)
class PendingDeletion:
    """锁定一次群聊删除确认所需的不可变信息。"""

    expires_at: float
    record_hashes: dict[str, str]


def format_bytes(value: int) -> str:
    number = float(value)
    for unit in ("B", "KB", "MB"):
        if number < 1024:
            return f"{number:.1f} {unit}"
        number /= 1024
    return f"{number:.1f} GB"


def _excerpt(record: QuoteRecord, limit: int = 36) -> str:
    text = record.searchable_text().replace("\n", " ").strip()
    if not text:
        text = (
            f"[图片×{len(record.image_segments())}]"
            if record.image_segments()
            else "[消息]"
        )
    return text if len(text) <= limit else f"{text[:limit]}…"


class QuoteOperations:
    """聊天指令、关键词、戳一戳与定时推送共用的业务入口。"""

    def __init__(
        self,
        *,
        settings: SettingsService,
        storage: QuoteStorage,
        media: MediaStore,
        capture: QuoteCapture,
        members: MemberService,
        permissions: PermissionService,
        avatars: AvatarCacheService,
        builder: ForwardBuilder,
        sender: Sender,
        cards: CardRenderer,
        events: QuoteEventBus | None = None,
    ):
        self.settings = settings
        self.storage = storage
        self.media = media
        self.capture = capture
        self.members = members
        self.permissions = permissions
        self.avatars = avatars
        self.builder = builder
        self.sender = sender
        self.cards = cards
        self.events = events
        self.cooldown = GroupCooldown()
        self.media_lock = asyncio.Lock()
        self.pending_deletions: dict[tuple[str, str], PendingDeletion] = {}
        self.reactions = ReactionTracker(storage)
        self.guess_game = GuessGameService(storage)
        self._starting_guess: set[str] = set()

    def _emit_record(
        self,
        event_name: str,
        record: QuoteRecord,
        *,
        operator_id: str,
        source: str,
    ) -> None:
        if self.events is None:
            return
        participants = sorted({a.user_id for a in record.iter_authors() if a.user_id})
        self.events.emit(
            event_name,
            group_id=record.group_id,
            record_id=record.id,
            record_type=record.type,
            author_id=record.author.user_id if record.author else None,
            participant_ids=participants,
            operator_id=operator_id,
            source=source,
            tags=list(record.tags),
            text_preview=_excerpt(record, 80),
        )

    @staticmethod
    def _targets(event: Any, ctx: OperationContext) -> list[str]:
        if isinstance(ctx.call, CallInput):
            return ctx.call.targets
        return call_input(event).targets

    # 准入与异常边界 ---------------------------------------------------

    async def run(
        self,
        event: Any,
        operation: str,
        action: Action,
        *,
        trigger_source: str,
        permission: str | None = None,
        call: CallInput | None = None,
    ) -> None:
        """统一执行平台、名单、分通道冷却、角色权限和异常反馈。"""
        event.should_call_llm(False)
        platform = event.get_platform_name()
        group_id = str(event.get_group_id() or "")
        user_id = str(event.get_sender_id() or "")
        perm_op = permission or operation
        channel = channel_for(operation)
        label = (
            "戳一戳发送"
            if trigger_source == "poke"
            else OPERATION_LABELS.get(operation, "操作")
        )
        ctx: OperationContext | None = None
        failure: str | None = None

        def log(result: str) -> None:
            if result == "success" and ctx is not None:
                if ctx.error_logged:
                    return
                if ctx.log_override:
                    logger.info("群典：%s", ctx.log_override)
                    return
            text = RESULT_LABELS.get(result, result)
            if failure:
                logger.warning("群典：%s%s，原因=%s", label, text, failure)
            else:
                logger.info("群典：%s%s", label, text)

        try:
            values = (
                self.settings.for_group(group_id)
                if platform == "aiocqhttp" and group_id
                else self.settings.global_settings()
            )
        except Exception:  # noqa: BLE001
            logger.exception("群典：配置读取失败")
            await self.sender.notice(event, "群典插件配置无效，请联系管理员。")
            return
        if platform != "aiocqhttp" or not group_id:
            await self.sender.notice(event, "当前平台或会话不支持群典功能。")
            log("unsupported_platform_or_session")
            return
        if not self.permissions.list_allows(values, group_id, user_id):
            log("list_blocked")
            return
        if perm_op in {"add", "query", "burst", "info", "delete", "help"}:
            try:
                allowed = await self.permissions.allows(event, values, perm_op)
            except RoleLookupError as exc:
                failure = error_reason(exc)
                if self.cooldown.allow_notice(
                    group_id, user_id, values["global_cooldown_ms"]
                ):
                    await self.sender.notice(event, "暂时无法验证群权限。")
                log("permission_lookup_failed")
                return
            if not allowed:
                if self.cooldown.allow_notice(
                    group_id, user_id, values["global_cooldown_ms"]
                ):
                    await self.sender.notice(event, "你没有执行此操作的权限。")
                log("permission_denied")
                return
        decision = await self.cooldown.try_enter(
            group_id, quiet=trigger_source == "poke", channel=channel
        )
        if not decision.accepted:
            if decision.should_notify:
                await self.sender.notice(event, values["cooldown_message"])
            log("cooldown")
            return
        ctx = OperationContext(values, call=call)
        result = "success"
        try:
            await action(event, ctx)
        except DuplicateQuoteError as exc:
            result = "duplicate"
            await self.sender.text(
                event, ctx, f"该群典已存在。\n记录 ID：{exc.record.id[:8]}"
            )
        except AmbiguousSendError as exc:
            result, failure = "operation_failed", error_reason(exc)
            with contextlib.suppress(Exception):
                await self.sender.text(
                    event, ctx, "消息发送结果未知，已停止重试和降级，请先检查群聊。"
                )
        except UsageError as exc:
            result, failure = "usage_error", error_reason(exc)
            usage = operation_usage(values, exc.operation)
            message = str(exc)
            if values["help_enabled"] and usage:
                message += f"\n\n用法：{usage}"
            await self.sender.text(event, ctx, message)
        except (CaptureError, StorageError, ValueError) as exc:
            result, failure = "operation_failed", error_reason(exc)
            await self.sender.text(event, ctx, f"操作失败：{exc}")
        except Exception as exc:  # noqa: BLE001
            result = "unexpected_error"
            logger.exception("群典：%s失败，原因=%s", label, error_reason(exc))
            with contextlib.suppress(Exception):
                await self.sender.text(event, ctx, "操作失败，请稍后重试。")
        finally:
            if result != "unexpected_error":
                log(result)
            await self.cooldown.leave(
                group_id,
                values["global_cooldown_ms"],
                sent_message=ctx.sent,
                channel=channel,
            )

    # 添加与连录 -------------------------------------------------------

    async def add(
        self, event: Any, ctx: OperationContext, argument: str | None = None
    ) -> None:
        values = ctx.values
        sources = capture_source_count(event)
        if sources != 1:
            raise UsageError(
                "请引用一条消息或携带一个合并转发。"
                if sources == 0
                else "一次只能添加一个引用或合并转发来源。",
                "add",
            )
        opts = parse_add_tail(argument)
        if opts is None:
            raise UsageError("添加参数格式无效，支持 +N / -N [同人] 或 #标签。", "add")
        session = CaptureSession(values)
        if opts.offset != 0:
            extract = lambda current, sess: self.capture.extract_context_window(
                current, sess, offset=opts.offset, same_author=opts.same_author
            )
            note = f"（连录 {abs(opts.offset) + 1} 条）"
        else:
            extract = self.capture.extract
            note = ""
        record, reply_text = await self._capture_and_store(
            event,
            values,
            session,
            extract,
            note=note,
            tags=list(opts.tags),
            source="chat",
        )
        mode = values.get("add_reply_mode", "compact")
        if mode == "reaction":
            target_mid = record.source_message_id or str(
                raw_reply_data(event).get("id") or ""
            )
            if target_mid and await self.sender.react_message(
                event, target_mid, str(values.get("add_reply_emoji_id") or "76")
            ):
                ctx.log_override = f"添加成功（表情确认 #{record.id[:8]}）"
                return
        mid = await self.sender.text(event, ctx, reply_text)
        if mid:
            await self.storage.link_sent_message(
                record.group_id,
                mid,
                record.id,
                kind="add_receipt",
                operator_id=str(event.get_sender_id() or ""),
            )

    async def _capture_and_store(
        self,
        event: Any,
        values: dict[str, Any],
        session: CaptureSession,
        extract: Callable[[Any, CaptureSession], Awaitable[QuoteRecord]],
        *,
        note: str = "",
        tags: list[str] | None = None,
        source: str = "chat",
    ) -> tuple[QuoteRecord, str]:
        """收录并落盘，返回 (记录, 回执文本)；失败时清理本次新写入的媒体。"""
        async with self.media_lock:
            return await self._capture_locked(
                event, values, session, extract, note, tags or [], source
            )

    async def _capture_locked(
        self,
        event: Any,
        values: dict[str, Any],
        session: CaptureSession,
        extract: Callable[[Any, CaptureSession], Awaitable[QuoteRecord]],
        note: str,
        tags: list[str],
        source: str,
    ) -> tuple[QuoteRecord, str]:
        try:
            record = await extract(event, session)
            if tags:
                record.tags = list(dict.fromkeys([*record.tags, *tags]))[:12]
            resolution = await self.members.resolve_records(
                event, record.group_id, [record], values
            )
            record = resolution.records[0]
            record.content_hash = calculate_record_hash(record)
            await self.storage.add(
                record, values["max_records_per_group"], session.media.values()
            )
        except BaseException:
            await self._discard_new_media(session)
            raise
        if record.type == "message" and record.author:
            await self.avatars.prefetch(record.author.user_id, values)
        total = await self.storage.count(record.group_id)
        author = (
            record.author.nickname or record.author.user_id or "未知用户"
            if record.type == "message" and record.author
            else "合并转发"
        )
        tag_part = (
            f"｜标签：{' '.join('#' + t for t in record.tags)}" if record.tags else ""
        )
        reply_warn = missing_reply_warning([record])
        mode = values.get("add_reply_mode", "compact")
        if mode == "full":
            warning = (
                f"；已忽略 {session.ignored_segments} 个不支持的消息段"
                if session.ignored_segments
                else ""
            )
            reply_text = (
                f"已收录 {author} 的群典{note}，当前共 {total} 条。"
                f"\n记录 ID：{record.id[:8]}{tag_part}{warning}"
            )
        else:
            reply_text = (
                f"已收录 {author} 的群典{note}，当前共 {total} 条。"
                f"记录 ID：{record.id[:8]}{tag_part}"
            )
        if reply_warn:
            reply_text = f"{reply_text}\n{reply_warn}"
        self._emit_record(
            "quote.added",
            record,
            operator_id=str(event.get_sender_id() or ""),
            source=source,
        )
        return record, reply_text

    # 引用回执快捷撤回 / 加星 ------------------------------------------

    async def lookup_replied_link(self, event: Any) -> dict[str, Any] | None:
        group_id = str(event.get_group_id() or "")
        if not group_id:
            return None
        reply_id = str(raw_reply_data(event).get("id") or "")
        if not reply_id:
            comp = next(
                (item for item in event.get_messages() if isinstance(item, Comp.Reply)),
                None,
            )
            reply_id = str(getattr(comp, "id", "") or "")
        if not reply_id:
            return None
        return await self.storage.lookup_sent_message(group_id, reply_id)

    async def undo_by_reply(self, event: Any, ctx: OperationContext) -> None:
        """引用机器人发出的回执或群典消息直接撤回入典。"""
        link = await self.lookup_replied_link(event)
        if link is None:
            return
        group_id = str(event.get_group_id())
        sender_id = str(event.get_sender_id())
        values = ctx.values
        is_admin = False
        with contextlib.suppress(RoleLookupError):
            is_admin = await self.permissions.allows(event, values, "delete")
        window = int(values.get("undo_window_seconds", 180))
        is_recent_owner = (
            link.get("operator_id") == sender_id
            and window > 0
            and time.time() - float(link.get("created_at") or 0) <= window
        )
        if not is_admin and not is_recent_owner:
            await self.sender.text(
                event, ctx, "已超过收录者快捷撤回时限，请联系管理员删除。"
            )
            return
        record = await self.storage.get(group_id, link["record_id"])
        if record is None:
            await self.sender.text(event, ctx, "该群典已被删除。")
            return
        soft = int(values.get("trash_retention_days", 14)) > 0
        async with self.media_lock:
            deleted, orphans = await self.storage.delete_records(
                group_id,
                {record.id},
                deleted_by=sender_id,
                source="undo",
                audit_limit=values["audit_limit"],
                soft=soft,
            )
            await self.delete_files(orphans)
        if deleted:
            self._emit_record(
                "quote.deleted", record, operator_id=sender_id, source="undo"
            )
            await self.sender.text(event, ctx, f"已撤回群典 #{record.id[:8]}。")

    async def toggle_star_by_reply(self, event: Any, ctx: OperationContext) -> None:
        """引用机器人发出的群典或回执切换“典中典”精选标记。"""
        link = await self.lookup_replied_link(event)
        if link is None:
            return
        group_id = str(event.get_group_id())
        record = await self.storage.get(group_id, link["record_id"])
        if record is None:
            await self.sender.text(event, ctx, "该群典不存在或已删除。")
            return
        updated = await self.storage.update_record_meta(
            group_id, record.id, starred=not record.starred
        )
        self._emit_record(
            "quote.starred",
            updated,
            operator_id=str(event.get_sender_id()),
            source="chat",
        )
        msg = (
            f"已将 #{updated.id[:8]} 加入典中典精选。"
            if updated.starred
            else f"已取消 #{updated.id[:8]} 的精选标记。"
        )
        await self.sender.text(event, ctx, msg)

    # 表情回应投票 -----------------------------------------------------

    async def reaction(self, event: Any, raw: dict[str, Any]) -> None:
        """成员的表情回应达到阈值时收录该消息；票数持久化且不阻塞等待聊天锁。"""
        group_id = str(event.get_group_id())
        user_id = str(event.get_sender_id())
        message_id = str(raw.get("message_id") or "")
        values = self.settings.for_group(group_id)
        if (
            not values["reaction_capture_enabled"]
            or not message_id
            or not self.permissions.list_allows(values, group_id, user_id)
        ):
            return
        allowed = set(values["reaction_capture_emoji_ids"])
        likes = [item for item in (raw.get("likes") or []) if isinstance(item, dict)]
        emojis: set[str] = set()
        max_event_count = 0
        for item in likes:
            eid = item.get("emoji_id")
            if eid in (None, ""):
                continue
            eid_str = str(eid)
            if allowed and eid_str not in allowed:
                continue
            emojis.add(eid_str)
            cnt = item.get("count")
            if isinstance(cnt, int) and cnt > max_event_count:
                max_event_count = cnt
        if not emojis:
            return
        added = raw.get("is_add", True) is not False
        if added:
            try:
                if not await self.permissions.allows(event, values, "add"):
                    self.reactions.note_event(
                        group_id=group_id,
                        message_id=message_id,
                        user_id=user_id,
                        emojis=emojis,
                        added=added,
                        event_count=max_event_count,
                        outcome="permission_denied",
                    )
                    return
            except RoleLookupError:
                return
        votes = await self.reactions.apply(
            group_id,
            message_id,
            user_id,
            emojis,
            added=added,
            threshold=values["reaction_capture_threshold"],
            event_count=max_event_count,
            count_mode=str(values.get("reaction_count_mode", "unique_voters")),
        )
        self.reactions.note_event(
            group_id=group_id,
            message_id=message_id,
            user_id=user_id,
            emojis=emojis,
            added=added,
            event_count=max_event_count,
            outcome=f"triggered({votes})" if votes is not None else "counted",
        )
        if votes is None:
            return
        ctx = OperationContext(values)
        try:
            record, reply_text = await self._capture_and_store(
                event,
                values,
                CaptureSession(values),
                lambda current, session: self.capture.extract_message(
                    current, message_id, session
                ),
                note=f"（{votes} 人表情回应）",
                source="reaction",
            )
            mid = await self.sender.text(event, ctx, reply_text)
            if mid:
                await self.storage.link_sent_message(
                    group_id, mid, record.id, kind="add_receipt", operator_id=user_id
                )
            logger.info("群典：表情投票收录成功")
        except DuplicateQuoteError:
            logger.debug("群典：表情投票命中已收录的消息")
        except Exception as exc:  # noqa: BLE001
            logger.warning("群典：表情投票收录失败，原因=%s", error_reason(exc))

    async def _discard_new_media(self, session: CaptureSession) -> None:
        if not session.created:
            return
        with contextlib.suppress(Exception):
            registered = await self.storage.media_rows(
                info.sha256 for info in session.created
            )
            for info in session.created:
                if info.sha256 not in registered:
                    await asyncio.to_thread(self.media.delete, info.sha256, info.mime)

    # 媒体健康 ---------------------------------------------------------

    async def media_missing(self, records: list[QuoteRecord]) -> frozenset[str]:
        segments = {
            s.sha256: s for r in records for s in r.image_segments() if s.sha256
        }
        if not segments:
            return frozenset()
        rows = await self.storage.media_rows(segments)

        def check() -> dict[str, bool]:
            return {
                sha: not self.media.quick_ok(sha, row["mime"], row["size"])
                for sha, row in rows.items()
            }

        states = await asyncio.to_thread(check)
        changed = {
            sha: missing
            for sha, missing in states.items()
            if bool(rows[sha]["missing"]) != missing
        }
        await self.storage.set_media_state(changed)
        missing = {sha for sha, value in states.items() if value}
        missing.update(sha for sha in segments if sha not in rows)
        return frozenset(missing)

    # 多维查询 ---------------------------------------------------------

    async def query(
        self,
        event: Any,
        ctx: OperationContext,
        keyword: str | None = None,
        *,
        only_starred: bool = False,
        forced_targets: list[str] | None = None,
    ) -> None:
        values = ctx.values
        targets = (
            forced_targets if forced_targets is not None else self._targets(event, ctx)
        )
        if len(targets) > 2:
            raise UsageError("一次最多指定两名用户。", "query")
        target = targets[0] if targets else None
        partner = targets[1] if len(targets) == 2 else None
        raw_kw = (keyword or "").strip()
        if len(raw_kw) > values["max_query_keyword_chars"]:
            raise UsageError(
                f"查询关键词不能超过 {values['max_query_keyword_chars']} 个字符。",
                "query",
            )
        group_id = str(event.get_group_id())
        if not target and not only_starred and (prefix := parse_record_id(raw_kw)):
            matches = await self.storage.find_by_prefix(group_id, prefix)
            if len(matches) > 1:
                await self.sender.text(
                    event, ctx, "匹配到多条记录，请提供更长的记录 ID。"
                )
                return
            if matches:
                await self._send_by_id(event, ctx, matches[0])
                return
        # 提取 #标签（纯 hex ID 已被上方分支保留）。
        clean_kw, parsed_tags = extract_tags(raw_kw)
        tag = parsed_tags[0] if parsed_tags else ""
        count = resolve_send_count(values["send_count"], values["random_send_count"])
        if target:
            names = await self.members.candidate_names(event, group_id, target, values)
            p_names = (
                await self.members.candidate_names(event, group_id, partner, values)
                if partner
                else set()
            )
            ids, broken = await self.storage.candidates(
                group_id,
                user_id=target,
                partner_id=partner,
                names=names,
                partner_names=p_names,
                tag=tag,
                only_starred=only_starred,
            )
            resolution = await self.members.resolve_records(
                event, group_id, await self.storage.load(ids), values
            )
            terms = split_search_terms(clean_kw)
            pool: dict[str, QuoteRecord] = {}
            for record in resolution.records:
                if self._is_hidden(record, values):
                    continue
                if partner:
                    if not record.involves_pair(target, partner):
                        continue
                    haystack = normalize_search(
                        record.searchable_text() + "\n" + record.note
                    )
                    if terms and not all(t in haystack for t in terms):
                        continue
                else:
                    if terms:
                        authored = normalize_search(
                            record.authored_text(target) + "\n" + record.note
                        )
                        if not all(t in authored for t in terms):
                            continue
                    elif not record.involves_user(target):
                        continue
                pool[record.id] = record
            order = await self._fresh_order(group_id, list(pool), values)
            records, newly_broken = await self._sample_healthy(
                [pool[item] for item in order], count
            )
            broken += newly_broken
        else:
            records, broken = await self._pick_random(
                event,
                group_id,
                values,
                count,
                needle=clean_kw,
                tag=tag,
                only_starred=only_starred,
            )
        if not records:
            shown = raw_kw if len(raw_kw) <= 30 else f"{raw_kw[:30]}…"
            if partner:
                message = "未找到这两位成员共同参与的群典。"
            elif only_starred:
                message = "当前群还没有符合条件的典中典精选。"
            elif tag and not clean_kw:
                message = f"未找到标签 #{tag} 的可用群典。"
            elif target and raw_kw:
                message = f"未找到该用户包含“{shown}”的可用群典。"
            elif raw_kw:
                message = f"未找到包含“{shown}”的可用群典。"
            elif broken:
                message = "暂无可用群典，请联系 Bot 管理员检查存储。"
            elif target:
                message = "该用户在当前群暂无可用群典。"
            else:
                message = "当前群还没有群典。"
            await self.sender.text(event, ctx, message)
            return
        await self._send_and_mark(event, ctx, records)

    async def lookup_user_query(
        self, event: Any, ctx: OperationContext, argument: str | None
    ) -> None:
        """按昵称/别名查人：/群典 查 <昵称> [关键词]。"""
        raw = (argument or "").strip()
        if not raw:
            raise UsageError("请提供要查询的成员昵称或别名。", "query")
        name_token, _, rest = raw.partition(" ")
        group_id = str(event.get_group_id())
        matches = await self.members.find_by_name(
            event, group_id, name_token, ctx.values
        )
        if not matches:
            await self.sender.text(
                event, ctx, f"未找到昵称匹配“{name_token}”的群成员。"
            )
            return
        if len(matches) > 1:
            preview = "、".join(f"{n}({uid})" for uid, n in matches[:6])
            await self.sender.text(
                event,
                ctx,
                f"匹配到多名成员：{preview}，请使用更精确的昵称或直接 @ 对方。",
            )
            return
        await self.query(
            event, ctx, rest.strip() or None, forced_targets=[matches[0][0]]
        )

    async def search_list(
        self, event: Any, ctx: OperationContext, keyword: str | None
    ) -> None:
        """列出多条匹配摘要与短 ID：/群典 搜 <关键词>。"""
        needle = (keyword or "").strip()
        if not needle:
            raise UsageError("请提供要搜索的关键词。", "query")
        group_id = str(event.get_group_id())
        values = ctx.values
        clean_kw, tags = extract_tags(needle)
        rows, total = await self.storage.page(
            group_id,
            needle=clean_kw,
            tag=tags[0] if tags else "",
            healthy=True,
            page=1,
            page_size=SEARCH_LIST_LIMIT,
        )
        visible = [rec for rec, _ in rows if not self._is_hidden(rec, values)]
        if not visible:
            await self.sender.text(event, ctx, f"未找到包含“{needle[:30]}”的群典。")
            return
        lines = [f"共找到 {total} 条（显示最新 {len(visible)} 条）："]
        for idx, rec in enumerate(visible, start=1):
            who = (
                rec.author.display_name
                if rec.type == "message" and rec.author
                else f"转发×{sum(1 for _ in rec.iter_nodes())}"
            )
            star = "★" if rec.starred else ""
            lines.append(f"{idx}. {star}#{rec.id[:8]} [{who}] {_excerpt(rec, 34)}")
        lines.append("发送 /群典 #ID 可查看完整记录。")
        await self.sender.text(event, ctx, "\n".join(lines))

    async def recent(
        self, event: Any, ctx: OperationContext, argument: str | None
    ) -> None:
        """查看最新收录的 N 条（1–5）。"""
        limit = 1
        if argument and argument.strip().isdigit():
            limit = max(1, min(5, int(argument.strip())))
        group_id = str(event.get_group_id())
        records = await self.storage.recent_records(
            group_id, limit=limit, excluded=ctx.values["excluded_author_ids"]
        )
        records = [r for r in records if not self._is_hidden(r, ctx.values)]
        if not records:
            await self.sender.text(event, ctx, "当前群还没有群典。")
            return
        await self.send_records(event, ctx, records)

    async def hot(
        self, event: Any, ctx: OperationContext, argument: str | None
    ) -> None:
        """查看被随机抽到次数最多的热门群典。"""
        limit = 5
        if argument and argument.strip().isdigit():
            limit = max(1, min(10, int(argument.strip())))
        group_id = str(event.get_group_id())
        records = await self.storage.hot_records(
            group_id, limit=limit, excluded=ctx.values["excluded_author_ids"]
        )
        records = [r for r in records if not self._is_hidden(r, ctx.values)]
        if not records:
            await self.sender.text(event, ctx, "当前群还没有热门播放记录。")
            return
        if limit == 1:
            await self.send_records(event, ctx, records)
            return
        lines = ["热门群典排行："]
        for idx, rec in enumerate(records, start=1):
            who = rec.author.display_name if rec.author else "合并转发"
            lines.append(
                f"{idx}. #{rec.id[:8]}（{rec.send_count} 次）[{who}] {_excerpt(rec, 32)}"
            )
        lines.append("发送 /群典 #ID 可直接播放。")
        await self.sender.text(event, ctx, "\n".join(lines))

    async def render_chat_card(
        self, event: Any, ctx: OperationContext, argument: str | None
    ) -> None:
        """将指定记录按图片卡片/聊天长图形式发送：/群典 图 #ID。"""
        prefix = parse_record_id(argument)
        if not prefix:
            raise UsageError("请提供 #记录ID，例如 /群典 图 #abcd1234。", "query")
        group_id = str(event.get_group_id())
        matches = await self.storage.find_by_prefix(group_id, prefix)
        if not matches:
            await self.sender.text(event, ctx, "未找到对应的群典记录。")
            return
        if len(matches) > 1:
            await self.sender.text(event, ctx, "匹配到多条记录，请提供更长的记录 ID。")
            return
        record = matches[0]
        if self._is_hidden(record, ctx.values):
            await self.sender.text(event, ctx, "这条群典涉及禁止收录的用户，无法发送。")
            return
        await self.members.refresh_names(event, group_id, [record])
        if record.type == "message":
            await self._send_card(event, ctx, record)
            return
        path: str | None = None
        try:
            path = await self.cards.chat_card_path(record, ctx.values)
            mid = await self.sender.chain(event, ctx, [Comp.Image.fromFileSystem(path)])
            if mid:
                await self.storage.link_sent_message(
                    group_id, mid, record.id, kind="quote"
                )
        finally:
            if path:
                with contextlib.suppress(OSError):
                    Path(path).unlink(missing_ok=True)

    # 猜猜看（谁说的） -------------------------------------------------

    async def start_guess(self, event: Any, ctx: OperationContext) -> None:
        values = ctx.values
        if not values.get("guess_game_enabled", True):
            await self.sender.text(event, ctx, "当前群未启用群典猜猜看。")
            return
        group_id = str(event.get_group_id())
        if self.guess_game.has_active(group_id) or group_id in self._starting_guess:
            await self.sender.text(
                event,
                ctx,
                "当前群正在进行一局猜猜看，请直接 @ 成员或回复昵称抢答（发“提示”可获得线索）。",
            )
            return
        self._starting_guess.add(group_id)
        try:
            ids, _ = await self.storage.candidates(
                group_id, excluded=values["excluded_author_ids"]
            )
            if not ids:
                await self.sender.text(event, ctx, "当前群还没有可用于猜猜看的群典。")
                return
            sample_ids = random.sample(ids, min(len(ids), 40))
            loaded = await self.storage.load(sample_ids)
            eligible = [
                rec
                for rec in loaded
                if rec.type == "message"
                and rec.author
                and rec.author.user_id
                and not self._is_hidden(rec, values)
                and len(rec.searchable_text().strip()) >= 4
            ]
            if not eligible:
                await self.sender.text(
                    event, ctx, "没有找到足够有辨识度的单人文字群典。"
                )
                return
            chosen = random.choice(eligible)
            assert chosen.author is not None and chosen.author.user_id is not None
            await self.members.refresh_names(event, group_id, [chosen])
            answer_id = chosen.author.user_id
            answer_name = chosen.author.display_name
            candidate_names = await self.members.candidate_names(
                event, group_id, answer_id, values
            )
            candidate_names.add(answer_name)
            timeout_s = int(values.get("guess_timeout_seconds", 30))

            async def on_timeout(session: GuessSession) -> None:
                tctx = OperationContext(session.values)
                with contextlib.suppress(Exception):
                    await self.sender.text(
                        session.event,
                        tctx,
                        f"时间到！无人猜中，这句群典的作者是【{session.answer_name}】（#{session.record.id[:8]}）。",
                    )

            # 先发出题目再起算倒计时，避免渲染耗时挤占答题时间并记录出题消息 ID。
            prompt_msg_id: str | None = None
            paths: list[str] = []
            try:
                paths = await self.cards.card_paths(chosen, values, anonymous=True)
                prompt_msg_id = await self.sender.chain(
                    event,
                    ctx,
                    [
                        Comp.Plain(
                            f"猜猜这句话是谁说的？（限时 {timeout_s} 秒，直接 @ 成员或回复昵称抢答，发送“提示”看线索）"
                        ),
                        *[Comp.Image.fromFileSystem(p) for p in paths],
                    ],
                )
            except Exception:  # noqa: BLE001 - 渲染失败降级为纯文本出题。
                prompt_msg_id = await self.sender.text(
                    event,
                    ctx,
                    f"猜猜这句话是谁说的？（限时 {timeout_s} 秒，直接 @ 成员或发昵称抢答）\n“{chosen.searchable_text().strip()[:200]}”",
                )
            finally:
                for p in paths:
                    with contextlib.suppress(OSError):
                        Path(p).unlink(missing_ok=True)
            self.guess_game.start(
                group_id=group_id,
                record=chosen,
                answer_id=answer_id,
                answer_name=answer_name,
                candidate_names=candidate_names,
                timeout_seconds=timeout_s,
                event=event,
                values=values,
                on_timeout=on_timeout,
                prompt_message_id=prompt_msg_id,
            )
        finally:
            self._starting_guess.discard(group_id)

    @staticmethod
    def _reply_component_info(event: Any) -> tuple[str, bool]:
        """提取当前消息引用的消息 ID，以及是否明显引用了群典猜猜看出题消息。"""
        reply_id = str(raw_reply_data(event).get("id") or "")
        replied_guess_text = False
        bot_id = str(event.get_self_id() or "")
        for item in event.get_messages():
            if isinstance(item, Comp.Reply):
                if not reply_id:
                    reply_id = str(getattr(item, "id", "") or "")
                sender = str(getattr(item, "sender_id", "") or "")
                parts = [
                    str(getattr(item, "message_str", "") or ""),
                    str(getattr(item, "text", "") or ""),
                ]
                for sub in getattr(item, "chain", None) or ():
                    if isinstance(sub, Comp.Plain) and sub.text:
                        parts.append(sub.text)
                text_hint = " ".join(parts)
                if (not bot_id or not sender or sender == bot_id) and (
                    "猜猜这句话是谁说的" in text_hint
                ):
                    replied_guess_text = True
                break
        return reply_id, replied_guess_text

    @staticmethod
    def _guess_payload(event: Any, call: CallInput) -> tuple[str, list[str]]:
        """当用户引用出题消息并混带 @Bot 或多个段时，兜底直接从组件中提取作答文本与 @ 目标。"""
        if call.text or call.targets:
            return call.text, call.targets
        bot_id = str(event.get_self_id() or "")
        texts: list[str] = []
        targets: list[str] = []
        for item in event.get_messages():
            if isinstance(item, Comp.Plain):
                if item.text.strip():
                    texts.append(item.text.strip())
            elif isinstance(item, Comp.At):
                qq = str(getattr(item, "qq", "") or "")
                if qq and qq != "all" and qq != bot_id and qq not in targets:
                    targets.append(qq)
        return " ".join(texts).strip(), targets

    async def handle_guess_message(self, event: Any, call: CallInput) -> bool:
        """若当前群有进行中的猜猜看或用户引用了出题消息，处理作答并阻断 LLM；消费返回 True。"""
        group_id = str(event.get_group_id() or "")
        if not group_id:
            return False
        reply_id, replied_guess_text = self._reply_component_info(event)
        prompt_state, ended_answer = self.guess_game.prompt_reply_state(
            group_id, reply_id
        )
        if not self.guess_game.has_active(group_id):
            recent_answer = (
                ended_answer
                if prompt_state == "ended"
                else self.guess_game.recent_ended_answer(group_id)
                if replied_guess_text
                else None
            )
            if prompt_state == "ended" or recent_answer is not None:
                event.should_call_llm(False)
                values = self.settings.for_group(group_id)
                ctx = OperationContext(values)
                suffix = f"，答案是【{recent_answer}】" if recent_answer else ""
                await self.sender.text(event, ctx, f"这局猜猜看已经结束啦{suffix}。")
                return True
            return False
        replied_prompt = prompt_state == "active" or replied_guess_text
        guess_text, guess_targets = (
            self._guess_payload(event, call)
            if replied_prompt
            else (call.text, call.targets)
        )
        sender_id = str(event.get_sender_id() or "")
        status, session, score = await self.guess_game.check_guess(
            group_id,
            sender_id,
            text=guess_text,
            targets=guess_targets,
            replied_prompt=replied_prompt,
        )
        if session is None:
            return False
        ctx = OperationContext(session.values)
        if status == "hint":
            event.should_call_llm(False)
            shown, _ = display_record_time(
                session.record.source_sent_at, session.record.recorded_at, "%Y年%m月"
            )
            clue = f"线索：作者名字共 {len(session.answer_name)} 个字"
            if shown:
                clue += f"，发言于 {shown}"
            await self.sender.text(event, ctx, clue + "。")
            return True
        if status == "correct" and score is not None:
            event.should_call_llm(False)
            guesser = event.get_sender_name() or sender_id
            await self.sender.text(
                event,
                ctx,
                f"恭喜 {guesser} 猜中！作者正是【{session.answer_name}】（#{session.record.id[:8]}）\n"
                f"当前战绩：猜中 {score['correct']} 次｜连胜 {score['streak']} 局（最高 {score['best_streak']}）",
            )
            return True
        if status == "wrong":
            if replied_prompt:
                event.should_call_llm(False)
                hint_tip = "（发“提示”可看线索）" if not session.hinted else ""
                await self.sender.text(event, ctx, f"不对哦，再猜猜~{hint_tip}")
                return True
            return False
        if replied_prompt:
            # 引用出题消息重复要提示或发空内容时也拦截，避免误唤醒 LLM 对话。
            event.should_call_llm(False)
            return True
        return False

    async def guess_rank(self, event: Any, ctx: OperationContext) -> None:
        group_id = str(event.get_group_id())
        rows = await self.storage.guess_ranking(group_id, limit=10)
        if not rows:
            await self.sender.text(
                event, ctx, "当前群还没有猜猜看战绩，发送 /群典 猜猜 来一局吧。"
            )
            return
        lines = ["鉴典大师排行："]
        for idx, row in enumerate(rows, start=1):
            uid = row["user_id"]
            name = (await self.members.profile(event, group_id, uid)).name or uid
            lines.append(
                f"{idx}. {name}：猜中 {row['correct']} / {row['played']} 次（最高连胜 {row['best_streak']}）"
            )
        await self.sender.text(event, ctx, "\n".join(lines))

    # 月度典报 ---------------------------------------------------------

    async def report(
        self, event: Any, ctx: OperationContext, argument: str | None = None
    ) -> None:
        group_id = str(event.get_group_id())
        values = ctx.values
        targets = self._targets(event, ctx)
        target = targets[0] if targets else None
        raw_month = (argument or "").strip()
        if raw_month and not re.fullmatch(r"\d{4}-\d{2}", raw_month):
            raise UsageError("月份格式应为 YYYY-MM，例如 /群典 月报 2026-11。", "info")
        month = raw_month or datetime.now().astimezone().strftime("%Y-%m")
        await self._send_month_report(event, ctx, group_id, values, month, target)

    async def _send_month_report(
        self,
        event: Any,
        ctx: OperationContext,
        group_id: str,
        values: dict[str, Any],
        month: str,
        target: str | None = None,
    ) -> None:
        records = await self.storage.group_records(group_id)
        await self.members.resolve_in_place(event, group_id, records, values)
        visible = [r for r in records if not self._is_hidden(r, values)]
        names: dict[str, str] = {}
        with contextlib.suppress(Exception):
            directory = await self.members.directory(event, group_id)
            names.update(directory.display_by_id)
        target_name = (
            names.get(target)
            or (await self.members.profile(event, group_id, target)).name
            or target
            if target
            else ""
        )
        data = build_report_data(
            visible, names, month=month, target_user=target, target_name=target_name
        )
        if data["total"] == 0:
            await self.sender.text(event, ctx, f"{month} 暂无收录记录。")
            return
        path: str | None = None
        try:
            path = await self.cards.report_card_path(data, values)
            await self.sender.chain(event, ctx, [Comp.Image.fromFileSystem(path)])
        except Exception as exc:  # noqa: BLE001 - 渲染失败退回简洁文字月报。
            logger.warning(
                "群典：月报卡片渲染失败，降级为文字；原因=%s", error_reason(exc)
            )
            top = (
                "、".join(f"{i['name']}({i['count']})" for i in data["top_authors"][:3])
                or "无"
            )
            await self.sender.text(
                event,
                ctx,
                f"{month} 群典月报\n本期收录：{data['total']} 条（普通 {data['messages']} / 转发 {data['forwards']} / 精选 {data['starred']}）\n"
                f"上典前三：{top}\n活跃高峰：{data['peak_hour']}:00",
            )
        finally:
            if path:
                with contextlib.suppress(OSError):
                    Path(path).unlink(missing_ok=True)

    async def _send_by_id(
        self, event: Any, ctx: OperationContext, record: QuoteRecord
    ) -> None:
        resolution = await self.members.resolve_records(
            event, record.group_id, [record], ctx.values
        )
        if self._is_hidden(resolution.records[0], ctx.values):
            await self.sender.text(event, ctx, "这条群典涉及禁止收录的用户，无法发送。")
            return
        await self._send_and_mark(event, ctx, resolution.records)

    async def _send_and_mark(
        self, event: Any, ctx: OperationContext, records: list[QuoteRecord]
    ) -> None:
        if not await self.send_records(event, ctx, records):
            return
        group_id = str(event.get_group_id())
        if len(records) == 1 and ctx.sent_message_ids:
            with contextlib.suppress(Exception):
                await self.storage.link_sent_message(
                    group_id, ctx.sent_message_ids[-1], records[0].id, kind="quote"
                )
        try:
            await self.storage.mark_sent(group_id, [record.id for record in records])
        except StorageError as exc:
            logger.warning("群典：发送历史写入失败，原因=%s", error_reason(exc))

    @staticmethod
    def _is_hidden(record: QuoteRecord, values: dict[str, Any]) -> bool:
        excluded = set(values["excluded_author_ids"])
        return bool(excluded) and any(
            author.user_id in excluded for author in record.iter_authors()
        )

    async def _fresh_order(
        self, group_id: str, ids: list[str], values: dict[str, Any]
    ) -> list[str]:
        order = random.sample(ids, len(ids))
        limit = min(values["anti_repeat_window"], len(ids) // 2)
        if limit <= 0:
            return order
        candidates = set(ids)
        recent = await self.storage.recent_sent(group_id, values["anti_repeat_window"])
        avoid = [item for item in recent if item in candidates][:limit]
        blocked = set(avoid)
        return [item for item in order if item not in blocked] + avoid[::-1]

    async def _pick_random(
        self,
        event: Any,
        group_id: str,
        values: dict[str, Any],
        count: int,
        needle: str = "",
        tag: str = "",
        only_starred: bool = False,
    ) -> tuple[list[QuoteRecord], int]:
        ids, broken = await self.storage.candidates(
            group_id,
            needle=needle,
            tag=tag,
            only_starred=only_starred,
            excluded=values["excluded_author_ids"],
        )
        order = await self._fresh_order(group_id, ids, values)
        step = max(count, RANDOM_BATCH)
        records: list[QuoteRecord] = []
        for start in range(0, len(order), step):
            resolution = await self.members.resolve_records(
                event,
                group_id,
                await self.storage.load(order[start : start + step]),
                values,
            )
            visible = [
                record
                for record in resolution.records
                if not self._is_hidden(record, values)
            ]
            chosen, newly_broken = await self._sample_healthy(
                visible, count - len(records)
            )
            records += chosen
            broken += newly_broken
            if len(records) >= count:
                break
        return records, broken

    async def _sample_healthy(
        self, pool: list[QuoteRecord], count: int
    ) -> tuple[list[QuoteRecord], int]:
        chosen: list[QuoteRecord] = []
        broken = 0
        for record in pool:
            if len(chosen) >= count:
                break
            if await self.media_missing([record]):
                broken += 1
            else:
                chosen.append(record)
        return chosen, broken

    async def poke(self, event: Any, ctx: OperationContext) -> None:
        values = dict(ctx.values)
        values.update(
            send_count=values["poke_send_count"],
            random_send_count=False,
            send_mode=values["poke_send_mode"],
        )
        if values["send_mode"] == "card":
            values["aggregate_multiple"] = False
        ctx.values = values
        await self.query(event, ctx)

    # 发送 -------------------------------------------------------------

    async def send_records(
        self,
        event: Any,
        ctx: OperationContext,
        records: list[QuoteRecord],
        *,
        preview: bool = False,
    ) -> bool:
        values = ctx.values
        await self.members.refresh_names(event, str(event.get_group_id()), records)
        ctx.missing = await self.media_missing(records)
        if not preview and len(records) > 1 and values["aggregate_multiple"]:
            ordinary = [record for record in records if record.type == "message"]
            if ordinary and not await self._send_forward(
                event, ctx, ordinary, replay=False
            ):
                return False
            for record in records:
                if record.type == "forward" and not await self._send_forward(
                    event, ctx, [record], replay=True
                ):
                    return False
            return True
        max_chat_card = int(values.get("forward_card_max_nodes", 0))
        render_native = bool(values.get("card_render_native", True))
        for record in records:
            if record.type == "forward":
                node_cnt = sum(1 for _ in record.iter_nodes())
                if (
                    not preview
                    and max_chat_card > 0
                    and node_cnt <= max_chat_card
                    and await self._try_send_chat_card(event, ctx, record)
                ):
                    continue
                if not await self._send_forward(event, ctx, [record], replay=True):
                    return False
                continue
            if values["forward_hint_nodes"] and (
                warning := missing_reply_warning([record])
            ):
                await self.sender.text(event, ctx, warning)
            if (
                not preview
                and values["send_mode"] == "card"
                and (render_native or not record.has_native_segments())
            ):
                await self._send_card(event, ctx, record)
            else:
                await self.sender.record_chain(event, ctx, record)
        return True

    async def _try_send_chat_card(
        self, event: Any, ctx: OperationContext, record: QuoteRecord
    ) -> bool:
        path: str | None = None
        try:
            path = await self.cards.chat_card_path(record, ctx.values)
            await self.sender.chain(event, ctx, [Comp.Image.fromFileSystem(path)])
            return True
        except AmbiguousSendError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.debug(
                "群典：短转发长图失败，退回合并转发；原因=%s", error_reason(exc)
            )
            return False
        finally:
            if path:
                with contextlib.suppress(OSError):
                    Path(path).unlink(missing_ok=True)

    async def _send_forward(
        self,
        event: Any,
        ctx: OperationContext,
        records: list[QuoteRecord],
        *,
        replay: bool,
    ) -> bool:
        return await self.sender.forward(
            event,
            ctx,
            lambda options, media_cache: self.builder.forward(
                records,
                options,
                replay=replay,
                hints=ctx.values["forward_hint_nodes"],
                media_cache=media_cache,
            ),
            depth=max((record.forward_depth() for record in records), default=1),
            has_replies=any(record.has_replies() for record in records),
            has_stickers=any(record.has_stickers() for record in records),
            label="记录=" + ",".join(record.id[:8] for record in records) + "，",
        )

    async def _send_card(
        self, event: Any, ctx: OperationContext, record: QuoteRecord
    ) -> None:
        paths: list[str] = []
        try:
            paths = await self.cards.card_paths(record, ctx.values)
            await self.sender.chain(
                event, ctx, [Comp.Image.fromFileSystem(path) for path in paths]
            )
        except AmbiguousSendError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "群典：卡片生成失败，准备降级；记录=%s，原因=%s",
                record.id,
                error_reason(exc),
            )
            ctx.log_override = "已降级发送"
            await self.sender.record_chain(event, ctx, record)
            await self.sender.text(event, ctx, "金句图片生成失败，已使用文字方式发送。")
        finally:
            for path in paths:
                with contextlib.suppress(OSError):
                    Path(path).unlink(missing_ok=True)

    # 爆典 -------------------------------------------------------------

    async def burst(
        self, event: Any, ctx: OperationContext, argument: str | None
    ) -> None:
        values = ctx.values
        targets = self._targets(event, ctx)
        group_id = str(event.get_group_id())
        page_value = (argument or "").strip() or None
        if len(targets) > 1:
            raise UsageError("爆典一次只能指定一名用户。", "burst")
        if len(targets) == 1:
            target = targets[0]
        else:
            # 未 @ 时支持按昵称/别名爆典，如 “爆典 彻夜 [页码]”。
            if not page_value:
                raise UsageError("爆典需要指定一名用户。", "burst")
            parts = page_value.split()
            if len(parts) >= 2 and parts[-1].isdigit():
                name_query = " ".join(parts[:-1])
                page_value = parts[-1]
            else:
                name_query = page_value
                page_value = None
            matches = await self.members.find_by_name(
                event, group_id, name_query, values
            )
            if not matches:
                raise UsageError(f"未找到昵称匹配“{name_query}”的群成员。", "burst")
            if len(matches) > 1:
                preview = "、".join(f"{n}({uid})" for uid, n in matches[:6])
                await self.sender.text(
                    event, ctx, f"匹配到多名成员：{preview}，请直接 @ 对方。"
                )
                return
            target = matches[0][0]

        names = await self.members.candidate_names(event, group_id, target, values)
        ids, _ = await self.storage.candidates(
            group_id, user_id=target, names=names, include_broken=True
        )
        resolution = await self.members.resolve_records(
            event, group_id, await self.storage.load(ids), values
        )
        involved = [
            record
            for record in resolution.records
            if record.involves_user(target) and not self._is_hidden(record, values)
        ]
        records = [record for record in involved if record.has_content()]
        skipped = len(involved) - len(records)
        reverse = values.get("burst_sort_order", "desc") == "desc"
        records.sort(
            key=lambda record: record.source_sent_at or record.recorded_at,
            reverse=reverse,
        )
        if not records:
            await self.sender.text(
                event,
                ctx,
                "该用户的群典记录均存在资源缺失，请联系管理员检查插件数据。"
                if skipped
                else "未找到该用户的群典记录。",
            )
            return
        page_size = values["burst_page_size"]
        pages = math.ceil(len(records) / page_size)
        if page_value is None:
            page = 1
        else:
            try:
                page = int(page_value)
            except (TypeError, ValueError):
                page = 0
            if not 1 <= page <= pages:
                raise UsageError(f"页码无效，有效范围为 1 到 {pages}。", "burst")
        selected = records[(page - 1) * page_size : page * page_size]
        await self.members.refresh_names(event, group_id, selected)
        ctx.missing = await self.media_missing(selected)
        header = BurstHeader(
            target_name=await self._target_name(event, group_id, target, records),
            total=len(records),
            page=page,
            pages=pages,
            skipped=skipped,
            identity_incomplete=any(record.identity_incomplete for record in selected),
        )
        await self.sender.forward(
            event,
            ctx,
            lambda options, media_cache: self.builder.burst(
                selected,
                header,
                options,
                hints=values["forward_hint_nodes"],
                media_cache=media_cache,
            ),
            depth=max(
                record.forward_depth() + 1 if record.type == "forward" else 1
                for record in selected
            ),
            has_replies=any(record.has_replies() for record in selected),
            has_stickers=any(record.has_stickers() for record in selected),
            configured_time_mode=values["burst_time_mode"],
            failure_text="爆典合集发送失败，请稍后重试或联系管理员检查 OneBot 日志。",
            label=f"爆典页码={page}/{pages}，",
        )

    async def _target_name(
        self, event: Any, group_id: str, target: str, records: list[QuoteRecord]
    ) -> str:
        if name := (await self.members.profile(event, group_id, target)).name:
            return name
        for record in reversed(records):
            if (
                record.author
                and record.author.user_id == target
                and record.author.nickname
            ):
                return record.author.nickname
            for node in reversed(list(record.iter_nodes())):
                if node.author.user_id == target and node.author.nickname:
                    return node.author.nickname
        return target

    # 统计与帮助 -------------------------------------------------------

    async def info(self, event: Any, ctx: OperationContext) -> None:
        targets = self._targets(event, ctx)
        if len(targets) > 1:
            raise UsageError("一次只能指定一名用户。", "info")
        if targets:
            await self._user_info(event, ctx, targets[0])
            return
        info = await self.storage.info(str(event.get_group_id()))
        await self.sender.text(
            event,
            ctx,
            "\n".join(
                (
                    f"群典总数：{info['total']} / {ctx.values['max_records_per_group']}",
                    f"普通金句：{info['messages']}",
                    f"合并转发：{info['forwards']}",
                    f"含图片记录：{info['with_images']}",
                    f"异常记录：{info['broken']}",
                    f"典中典精选：{info['starred']}",
                    f"图片占用：{format_bytes(info['image_bytes'])}",
                    f"最早收录：{local_time(info['earliest']) or '无'}",
                    f"最近收录：{local_time(info['latest']) or '无'}",
                )
            ),
        )

    async def _insights(self, event: Any, group_id: str, values: dict[str, Any]) -> Any:
        records = await self.storage.group_records(group_id)
        await self.members.resolve_in_place(event, group_id, records, values)

        def run() -> Any:
            return compute(
                [record for record in records if not self._is_hidden(record, values)]
            )

        return await asyncio.to_thread(run)

    async def rank(self, event: Any, ctx: OperationContext) -> None:
        group_id = str(event.get_group_id())
        insights = await self._insights(event, group_id, ctx.values)
        if not insights.total:
            await self.sender.text(event, ctx, "当前群还没有群典。")
            return
        top = [user_id for user_id, _ in insights.ranking()[:RANKING_LIMIT]]
        top += [user_id for user_id, _ in insights.recorders.most_common(3)]
        names = {}
        for user_id in dict.fromkeys(top):
            if name := (await self.members.profile(event, group_id, user_id)).name:
                names[user_id] = name
        await self.sender.text(
            event, ctx, ranking_text(insights, names, limit=RANKING_LIMIT)
        )

    async def _user_info(self, event: Any, ctx: OperationContext, target: str) -> None:
        group_id = str(event.get_group_id())
        insights = await self._insights(event, group_id, ctx.values)
        name = (await self.members.profile(event, group_id, target)).name
        text = user_text(insights, target, name or insights.names.get(target) or target)
        await self.sender.text(event, ctx, text or "该用户在当前群暂无群典。")

    # 定时推送 ---------------------------------------------------------

    async def push_daily(self, event: Any, values: dict[str, Any]) -> None:
        group_id = str(event.get_group_id())
        records, _ = await self._pick_random(event, group_id, values, 1)
        if not records:
            return
        ctx = OperationContext(values)
        await self.sender.text(event, ctx, "今日群典")
        await self._send_and_mark(event, ctx, records)

    async def push_on_this_day(
        self, event: Any, values: dict[str, Any], now: datetime
    ) -> None:
        group_id = str(event.get_group_id())
        month_day = now.strftime("%m-%d")
        year = now.strftime("%Y")
        ids = [
            record_id
            for record_id, recorded_at in await self.storage.dated_candidates(
                group_id, values["excluded_author_ids"]
            )
            if (stamp := local_time(recorded_at, "%Y-%m-%d"))
            and stamp[5:] == month_day
            and stamp[:4] < year
        ]
        if not ids:
            return
        resolution = await self.members.resolve_records(
            event, group_id, await self.storage.load(ids), values
        )
        visible = [
            record
            for record in resolution.records
            if not self._is_hidden(record, values)
        ]
        records, _ = await self._sample_healthy(
            random.sample(visible, len(visible)), values["on_this_day_count"]
        )
        if not records:
            return
        ctx = OperationContext(values)
        await self.sender.text(event, ctx, f"那年今日（{now.month} 月 {now.day} 日）")
        await self.send_records(event, ctx, records)

    async def push_throwback(
        self, event: Any, values: dict[str, Any], now: datetime
    ) -> None:
        """随机考古：抽取早于 throwback_min_days 天的历史记录回顾。"""
        group_id = str(event.get_group_id())
        min_days = int(values.get("throwback_min_days", 30))
        cutoff = (now - timedelta(days=min_days)).strftime("%Y-%m-%d")
        ids = [
            record_id
            for record_id, recorded_at in await self.storage.dated_candidates(
                group_id, values["excluded_author_ids"]
            )
            if (stamp := local_time(recorded_at, "%Y-%m-%d")) and stamp <= cutoff
        ]
        if not ids:
            return
        order = await self._fresh_order(group_id, ids, values)
        resolution = await self.members.resolve_records(
            event, group_id, await self.storage.load(order[:10]), values
        )
        visible = [r for r in resolution.records if not self._is_hidden(r, values)]
        records, _ = await self._sample_healthy(visible, 1)
        if not records:
            return
        ctx = OperationContext(values)
        await self.sender.text(event, ctx, "群典考古回顾")
        await self._send_and_mark(event, ctx, records)

    async def push_monthly_report(
        self, event: Any, values: dict[str, Any], now: datetime
    ) -> None:
        """每月 1 日自动推送上月群典月报。"""
        prev_last = now.replace(day=1) - timedelta(days=1)
        month = prev_last.strftime("%Y-%m")
        ctx = OperationContext(values)
        await self._send_month_report(
            event, ctx, str(event.get_group_id()), values, month
        )

    async def help(self, event: Any, ctx: OperationContext) -> None:
        values = ctx.values
        if not values["help_enabled"]:
            await self.sender.text(event, ctx, "群典帮助功能未启用。")
            return
        overview = build_help_text(values)
        if values["help_send_mode"] == "card" and await self._send_help_card(
            event, ctx, overview
        ):
            return
        await self.sender.text(event, ctx, overview)

    async def _send_help_card(
        self, event: Any, ctx: OperationContext, overview: str
    ) -> bool:
        path: str | None = None
        try:
            path = await self.cards.help_card_path(overview, ctx.values)
            await self.sender.chain(event, ctx, [Comp.Image.fromFileSystem(path)])
            return True
        except AmbiguousSendError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "群典：帮助卡片生成失败，改为文字发送；原因=%s", error_reason(exc)
            )
            ctx.log_override = "帮助卡片失败，已改为文字"
            return False
        finally:
            if path:
                with contextlib.suppress(OSError):
                    Path(path).unlink(missing_ok=True)

    # 删除 -------------------------------------------------------------

    async def prepare_delete(
        self, event: Any, ctx: OperationContext, keyword: str
    ) -> None:
        values = ctx.values
        needle = normalize_search(keyword)
        if not needle:
            raise UsageError("请提供要匹配的正文字符串。", "delete")
        group_id = str(event.get_group_id())
        matches: list[QuoteRecord] = []
        if prefix := parse_record_id(keyword):
            matches = await self.storage.find_by_prefix(group_id, prefix)
            if len(matches) > 1:
                await self.sender.text(
                    event, ctx, "匹配到多条记录，请提供更长的记录 ID。"
                )
                return
        if not matches:
            matches = await self.storage.search(group_id, needle)
        if not matches:
            await self.sender.text(event, ctx, "没有找到包含该字符串的群典。")
            return
        if len(matches) > values["delete_preview_limit"]:
            await self.sender.text(
                event,
                ctx,
                f"共命中 {len(matches)} 条，超过预览上限，请缩小关键词或在后台管理。",
            )
            return
        header = f"以下 {len(matches)} 条群典将被删除："
        if len(matches) > 1:
            ids = "、".join(record.id[:8] for record in matches)
            header += f"\n记录 ID：{ids}"
        await self.sender.text(event, ctx, header)
        if not await self.send_records(event, ctx, matches, preview=True):
            await self.sender.text(
                event, ctx, "删除预览未能完整发送，本次未创建删除确认。"
            )
            return
        await self.sender.text(
            event, ctx, f"请在 {DELETE_CONFIRM_SECONDS} 秒内发送 /确认删除。"
        )
        self.pending_deletions[(group_id, str(event.get_sender_id()))] = (
            PendingDeletion(
                expires_at=time.monotonic() + DELETE_CONFIRM_SECONDS,
                record_hashes={record.id: record.content_hash for record in matches},
            )
        )

    async def confirm_delete(self, event: Any, ctx: OperationContext) -> None:
        key = (str(event.get_group_id()), str(event.get_sender_id()))
        pending = self.pending_deletions.pop(key, None)
        if not pending or pending.expires_at < time.monotonic():
            await self.sender.text(event, ctx, "没有有效的待确认删除操作。")
            return
        soft = int(ctx.values.get("trash_retention_days", 14)) > 0
        loaded = await self.storage.load(list(pending.record_hashes))
        async with self.media_lock:
            deleted, orphans = await self.storage.delete_records(
                key[0],
                set(pending.record_hashes),
                deleted_by=key[1],
                source="command",
                expected_hashes=pending.record_hashes,
                audit_limit=ctx.values["audit_limit"],
                soft=soft,
            )
            await self.delete_files(orphans)
        for rec in loaded:
            self._emit_record(
                "quote.deleted", rec, operator_id=key[1], source="command"
            )
        await self.sender.text(event, ctx, f"已删除 {deleted} 条群典。")

    async def delete_files(self, orphans: list[tuple[str, str]]) -> None:
        def run() -> None:
            for sha256, mime in orphans:
                self.media.delete(sha256, mime)

        if orphans:
            await asyncio.to_thread(run)
