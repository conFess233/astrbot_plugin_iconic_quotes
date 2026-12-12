"""收录引用消息、合并转发、回复快照与连续上下文消息，转换为与适配器解耦的记录模型。"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import astrbot.api.message_components as Comp
from astrbot.api import logger

from ..models import (
    AuthorSnapshot,
    ForwardNode,
    NestedForward,
    QuoteRecord,
    QuoteSegment,
    ReplySnapshot,
)
from ..utils.hashing import calculate_record_hash
from ..utils.timefmt import error_reason, now_iso, utc_iso
from .media import MediaInfo, MediaStore
from .members import PLACEHOLDER_UINS, MemberService
from .onebot import (
    FORWARD_TYPES,
    NESTED_NODE_SENTINEL,
    REPLY_TYPES,
    OneBotCapabilities,
    RawForward,
    RawPlaceholder,
    RawReply,
    RawSticker,
    call_action,
    forward_payload_nodes,
    payload_components,
    raw_reply_data,
    segment_components,
    unwrap,
)

# (新增字节数, 容量上限) → 是否有足够空间；实现方负责按需清理头像缓存。
ReserveSpace = Callable[[int, int], Awaitable[bool]]

# 单次合并转发内外部引用追溯总超时，防止大量过期引用拖慢收录。
REPLY_TRACE_BUDGET_SECONDS = 6.0


class CaptureError(RuntimeError):
    """无法完整、可靠地收录本次消息。"""


@dataclass(slots=True, frozen=True)
class LocalMessage:
    """合并转发中的一条原始消息：作者、消息段、发送时间与来源群。"""

    author: AuthorSnapshot
    chain: list[Any]
    sent_at: str | None
    group_id: str | None


_NODE_ID_KEYS = ("message_id", "id", "real_id", "message_seq", "real_seq")


def _node_identifiers(raw_node: Any) -> set[str]:
    """转发节点可被回复引用的标识；Comp.Node 没有可用 ID。"""
    if not isinstance(raw_node, dict):
        return set()
    data = raw_node.get("data") if isinstance(raw_node.get("data"), dict) else raw_node
    result = set()
    for source in (data, raw_node):
        for key in _NODE_ID_KEYS:
            value = source.get(key)
            if value not in (None, "", 0, "0") and not isinstance(value, (dict, list)):
                result.add(str(value))
    return result


def _node_group(raw_node: Any) -> str | None:
    if not isinstance(raw_node, dict):
        return None
    data = raw_node.get("data") if isinstance(raw_node.get("data"), dict) else raw_node
    value = data.get("group_id") or raw_node.get("group_id")
    return str(value) if value not in (None, "", 0, "0") else None


@dataclass(slots=True)
class CaptureSession:
    """一次收录的累计状态：限额计数、新写入的媒体、忽略段与引用追溯预算。"""

    settings: dict[str, Any]
    media: dict[str, MediaInfo] = field(default_factory=dict)
    created: list[MediaInfo] = field(default_factory=list)
    images: int = 0
    nodes: int = 0
    ignored_segments: int = 0
    local_messages: dict[str, LocalMessage] = field(default_factory=dict)
    is_forward: bool = False
    trace_deadline: float = field(
        default_factory=lambda: time.monotonic() + REPLY_TRACE_BUDGET_SECONDS
    )
    failed_reply_ids: set[str] = field(default_factory=set)

    @property
    def new_bytes(self) -> int:
        return sum(info.size for info in self.created)


def _as_author(
    user_id: Any,
    nickname: Any,
    *,
    raw_user_id: Any = None,
    identity_source: str | None = None,
) -> AuthorSnapshot:
    raw_norm = (
        str(raw_user_id).strip()
        if raw_user_id not in (None, "", 0, "0")
        else (str(user_id).strip() if user_id not in (None, "", 0, "0") else None)
    )
    normalized_id = (
        str(user_id).strip()
        if user_id not in (None, "", 0, "0")
        and str(user_id).strip() not in PLACEHOLDER_UINS
        else None
    )
    return AuthorSnapshot(
        user_id=normalized_id,
        nickname=str(nickname or normalized_id or "未知用户").strip(),
        raw_user_id=raw_norm,
        identity_source=identity_source or ("onebot" if normalized_id else "unknown"),
    )


def _payload_author(payload: dict[str, Any]) -> AuthorSnapshot:
    sender = payload.get("sender") if isinstance(payload.get("sender"), dict) else {}
    return _as_author(
        sender.get("user_id") or payload.get("user_id"),
        sender.get("card") or sender.get("nickname"),
    )


def _text_length(segments: Iterable[QuoteSegment]) -> int:
    return sum(
        len(segment.text or "") for segment in segments if segment.type == "text"
    )


def _reply_text_length(reply: ReplySnapshot | None) -> int:
    return sum(_text_length(item.segments) for item in reply.chain()) if reply else 0


def _check_text_limit(segments: list[QuoteSegment], limit: int) -> int:
    length = _text_length(segments)
    if length > limit:
        raise CaptureError("文字长度超过配置上限")
    return length


def _forward_id(component: Any) -> str | None:
    """当前分支的转发 ID，供祖先链循环检测。"""
    if isinstance(component, RawForward):
        return component.forward_id or None
    if isinstance(component, Comp.Forward):
        value = str(getattr(component, "id", "") or "")
        return value if value != NESTED_NODE_SENTINEL else None
    return None


def _parse_forward_node(raw_node: Any) -> tuple[AuthorSnapshot, list[Any], str | None]:
    if isinstance(raw_node, Comp.Node):
        return (
            _as_author(raw_node.uin, raw_node.name),
            list(raw_node.content),
            utc_iso(raw_node.time),
        )
    if not isinstance(raw_node, dict):
        raise CaptureError("合并转发节点格式无效")
    data = raw_node.get("data") if isinstance(raw_node.get("data"), dict) else raw_node
    sender = data.get("sender") if isinstance(data.get("sender"), dict) else {}
    author = _as_author(
        sender.get("user_id") or sender.get("uin") or data.get("uin"),
        sender.get("card")
        or data.get("nickname")
        or data.get("name")
        or sender.get("nickname"),
        raw_user_id=(
            data.get("user_id")
            or data.get("uin")
            or sender.get("user_id")
            or sender.get("uin")
        ),
        identity_source=(
            "sender"
            if sender.get("user_id") or sender.get("uin")
            else "node_uin"
            if data.get("uin")
            else "compat_unverified"
        ),
    )
    raw_content = data.get("content") or data.get("message")
    if not isinstance(raw_content, (str, list)):
        raise CaptureError("合并转发节点内容格式无效")
    return author, segment_components(raw_content), utc_iso(data.get("time"))


def _extract_history_list(payload: Any) -> list[dict[str, Any]]:
    normalized = unwrap(payload)
    if isinstance(normalized, list):
        raw_messages = normalized
    elif isinstance(normalized, dict):
        raw_messages = normalized.get("messages") or normalized.get("message") or []
        if isinstance(raw_messages, dict):
            raw_messages = [raw_messages]
    else:
        return []
    return [
        candidate
        for item in raw_messages
        if isinstance((candidate := unwrap(item)), dict)
    ]


def _find_history_message(
    payload: Any, message_id: str, message_seq: str | None, group_id: str
) -> dict[str, Any] | None:
    for candidate in _extract_history_list(payload):
        if not payload_components(candidate):
            continue
        candidate_group = str(candidate.get("group_id") or "")
        if candidate_group and candidate_group != str(group_id):
            continue
        identifiers = {
            str(candidate.get(key) or "")
            for key in ("message_id", "id", "message_seq", "real_id", "real_seq")
        }
        if (message_id and message_id in identifiers) or (
            message_seq and message_seq in identifiers
        ):
            return candidate
    return None


class QuoteCapture:
    """把 OneBot 消息转换为群典记录；媒体先写入内容寻址文件，由调用方登记引用。"""

    def __init__(
        self,
        media: MediaStore,
        members: MemberService,
        reserve_space: ReserveSpace,
        capabilities: OneBotCapabilities | None = None,
    ):
        self.media = media
        self.members = members
        self.reserve_space = reserve_space
        self.capabilities = capabilities or OneBotCapabilities()

    async def extract(self, event: Any, session: CaptureSession) -> QuoteRecord:
        """从唯一引用或合并转发来源构造记录，并计算内容哈希。"""
        messages = list(event.get_messages())
        replies = [item for item in messages if isinstance(item, REPLY_TYPES)]
        if not replies and (raw := raw_reply_data(event)):
            replies.append(
                RawReply(
                    message_id=str(raw.get("id") or raw.get("message_id") or ""),
                    message_seq=str(raw.get("seq") or raw.get("message_seq") or "")
                    or None,
                )
            )
        forwards = [item for item in messages if isinstance(item, FORWARD_TYPES)]
        if len(replies) + len(forwards) != 1:
            raise CaptureError("一次只能添加一个引用或合并转发来源")
        group_id = str(event.get_group_id())
        operator = _as_author(event.get_sender_id(), event.get_sender_name())
        if replies:
            record = await self._from_reply(
                event, replies[0], group_id, operator, session
            )
        else:
            record = await self._from_forward(
                event, forwards[0], group_id, operator, session
            )
        record.content_hash = calculate_record_hash(record)
        return record

    async def extract_message(
        self, event: Any, message_id: str, session: CaptureSession
    ) -> QuoteRecord:
        """按消息 ID 收录，用于表情回应投票等无引用段场景。"""
        operator = _as_author(event.get_sender_id(), event.get_sender_name())
        record = await self._from_reply(
            event,
            RawReply(message_id=message_id),
            str(event.get_group_id()),
            operator,
            session,
        )
        record.content_hash = calculate_record_hash(record)
        return record

    async def extract_context_window(
        self,
        event: Any,
        session: CaptureSession,
        *,
        offset: int,
        same_author: bool = False,
    ) -> QuoteRecord:
        """快捷连录：以引用消息为锚点，向前（offset<0）或向后（offset>0）截取连续消息打包为合并转发。"""
        if offset == 0 or abs(offset) > 20:
            raise CaptureError("连录条数必须在 1 到 20 之间")
        group_id = str(event.get_group_id())
        operator = _as_author(event.get_sender_id(), event.get_sender_name())
        raw_reply = raw_reply_data(event)
        reply_comp = next(
            (item for item in event.get_messages() if isinstance(item, REPLY_TYPES)),
            None,
        )
        source_id = str(
            getattr(reply_comp, "message_id", None)
            or getattr(reply_comp, "id", "")
            or raw_reply.get("id")
            or raw_reply.get("message_id")
            or ""
        )
        source_seq = (
            str(
                getattr(reply_comp, "message_seq", None)
                or getattr(reply_comp, "seq", "")
                or raw_reply.get("seq")
                or raw_reply.get("message_seq")
                or ""
            )
            or None
        )
        if not source_id and not source_seq:
            raise CaptureError("连录需要引用一条起始消息")
        anchor = await self._get_message(
            event, source_id, group_id=group_id, message_seq=source_seq
        )
        anchor_seq = str(
            anchor.get("message_seq")
            or anchor.get("real_seq")
            or source_seq
            or anchor.get("message_id")
            or source_id
        )
        anchor_author = _payload_author(anchor).user_id
        fetch_count = min(60, abs(offset) * (3 if same_author else 2) + 10)
        history = await self._fetch_group_history(
            event, group_id, anchor_seq, count=fetch_count, forward_dir=offset > 0
        )
        if not history:
            raise CaptureError("当前 OneBot 实现不支持读取群历史消息，无法执行连录")
        # 统一按时间与序号正序排列，定位锚点后按方向截取。
        history.sort(
            key=lambda m: (
                int(m.get("time") or 0),
                int(m.get("message_seq") or m.get("message_id") or 0)
                if str(m.get("message_seq") or m.get("message_id") or "").isdigit()
                else 0,
            )
        )
        anchor_ids = {
            str(anchor.get(k) or "")
            for k in ("message_id", "id", "message_seq", "real_id", "real_seq")
            if anchor.get(k) not in (None, "", 0, "0")
        }
        anchor_index = next(
            (
                idx
                for idx, item in enumerate(history)
                if {
                    str(item.get(k) or "")
                    for k in ("message_id", "id", "message_seq", "real_id", "real_seq")
                }
                & anchor_ids
            ),
            None,
        )
        if anchor_index is None:
            history.append(anchor)
            anchor_index = len(history) - 1
        trigger_id = str(
            getattr(event.message_obj, "message_id", None)
            or (
                event.message_obj.raw_message.get("message_id")
                if isinstance(getattr(event.message_obj, "raw_message", None), dict)
                else ""
            )
            or ""
        )
        selected = [history[anchor_index]]
        step = 1 if offset > 0 else -1
        idx = anchor_index + step
        target_extra = abs(offset)
        while 0 <= idx < len(history) and len(selected) < target_extra + 1:
            candidate = history[idx]
            idx += step
            cand_id = str(candidate.get("message_id") or "")
            if trigger_id and cand_id == trigger_id:
                continue
            if (
                same_author
                and anchor_author
                and _payload_author(candidate).user_id != anchor_author
            ):
                continue
            selected.append(candidate)
        if offset < 0:
            selected.reverse()
        if len(selected) < 2:
            raise CaptureError("未找到足够的相邻消息用于连录")
        session.is_forward = True
        nodes, total_text = await self._capture_nodes(
            event,
            selected,
            group_id,
            session,
            depth=1,
            ancestors=set(),
        )
        if total_text > session.settings["max_forward_text_chars"]:
            raise CaptureError("合并转发累计文字长度超过配置上限")
        record = QuoteRecord(
            id=uuid.uuid4().hex,
            type="forward",
            group_id=group_id,
            author=None,
            nodes=nodes,
            source_message_id=source_id or None,
            source_sent_at=utc_iso(selected[0].get("time")),
            recorded_at=now_iso(),
            recorded_by=operator,
        )
        record.identity_incomplete = record.has_unknown_authors()
        record.content_hash = calculate_record_hash(record)
        return record

    async def _fetch_group_history(
        self,
        event: Any,
        group_id: str,
        anchor_seq: str,
        *,
        count: int,
        forward_dir: bool,
    ) -> list[dict[str, Any]]:
        """拉取锚点附近的群历史消息，兼容不同 OneBot 实现的参数方向。"""
        seq_val: Any = int(anchor_seq) if str(anchor_seq).isdigit() else anchor_seq
        variants: list[dict[str, Any]] = []
        if forward_dir:
            # 向后取消息：先尝试不带锚点拉最近 N 条，再兜底传 message_seq。
            variants.append({"count": count})
            variants.append(
                {"message_seq": seq_val, "count": count, "reverseOrder": False}
            )
        else:
            variants.append(
                {"message_seq": seq_val, "count": count, "reverseOrder": True}
            )
            variants.append({"message_seq": seq_val, "count": count})
            variants.append({"count": count})
        for variant in variants:
            try:
                payload = await call_action(
                    event,
                    "get_group_msg_history",
                    group_id=int(group_id),
                    **variant,
                )
                items = _extract_history_list(payload)
                if items:
                    return items
            except Exception as exc:  # noqa: BLE001
                logger.debug(
                    "群典：拉取连录历史失败；参数=%s，原因=%s",
                    variant,
                    error_reason(exc),
                )
        return []

    # 来源 -------------------------------------------------------------

    async def _from_reply(
        self,
        event: Any,
        reply: Any,
        group_id: str,
        operator: AuthorSnapshot,
        session: CaptureSession,
    ) -> QuoteRecord:
        settings = session.settings
        chain = list(getattr(reply, "chain", None) or [])
        raw = raw_reply_data(event)
        author = _as_author(
            getattr(reply, "sender_id", None), getattr(reply, "sender_nickname", None)
        )
        sent_at = utc_iso(getattr(reply, "time", None))
        source_id = (
            str(
                getattr(reply, "message_id", None)
                or getattr(reply, "id", "")
                or raw.get("id")
                or raw.get("message_id")
                or ""
            )
            or None
        )
        source_seq = (
            str(
                getattr(reply, "message_seq", None)
                or getattr(reply, "seq", "")
                or raw.get("seq")
                or raw.get("message_seq")
                or ""
            )
            or None
        )
        if not chain and (source_id or source_seq):
            payload = await self._get_message(
                event, source_id or "", group_id=group_id, message_seq=source_seq
            )
            chain = payload_components(payload) or chain
            author = _payload_author(payload)
            sent_at = utc_iso(payload.get("time")) or sent_at
        if not chain:
            raise CaptureError("无法读取被引用消息，消息可能已过期")
        author = await self._resolve_author(event, group_id, author)
        nested_sources = [item for item in chain if isinstance(item, FORWARD_TYPES)]
        if len(nested_sources) > 1:
            raise CaptureError("引用消息中包含多个合并转发，无法确定唯一来源")
        if nested_sources:
            return await self._from_forward(
                event,
                nested_sources[0],
                group_id,
                operator,
                session,
                source_message_id=source_id,
            )
        await self._check_author_allowed(event, group_id, author, settings)
        reply_snapshot, reply_missing = await self._capture_reply(
            event, chain, group_id, session, visited={source_id} if source_id else set()
        )
        segments = await self._segments(
            chain,
            group_id,
            session,
            nested_forbidden=True,
            allow_placeholder=False,
        )
        if not segments and reply_snapshot is None:
            raise CaptureError("引用消息没有可保存的文字、图片或表情")
        text_length = _check_text_limit(segments, settings["max_text_chars"])
        if (
            text_length + _reply_text_length(reply_snapshot)
            > settings["max_forward_text_chars"]
        ):
            raise CaptureError("消息与回复链累计文字长度超过配置上限")
        return QuoteRecord(
            id=uuid.uuid4().hex,
            type="message",
            group_id=group_id,
            author=author,
            segments=segments,
            source_message_id=source_id,
            source_sent_at=sent_at,
            recorded_at=now_iso(),
            recorded_by=operator,
            identity_incomplete=author.user_id is None,
            reply=reply_snapshot,
            reply_missing=reply_missing,
        )

    async def _from_forward(
        self,
        event: Any,
        component: Any,
        group_id: str,
        operator: AuthorSnapshot,
        session: CaptureSession,
        source_message_id: str | None = None,
    ) -> QuoteRecord:
        session.is_forward = True
        raw_nodes, forward_id = await self._load_forward(event, component)
        nodes, total_text = await self._capture_nodes(
            event,
            raw_nodes,
            group_id,
            session,
            depth=1,
            ancestors={forward_id} if forward_id else set(),
        )
        if total_text > session.settings["max_forward_text_chars"]:
            raise CaptureError("合并转发累计文字长度超过配置上限")
        first_sent = next((n.source_sent_at for n in nodes if n.source_sent_at), None)
        record = QuoteRecord(
            id=uuid.uuid4().hex,
            type="forward",
            group_id=group_id,
            author=None,
            nodes=nodes,
            source_message_id=source_message_id,
            source_sent_at=first_sent,
            recorded_at=now_iso(),
            recorded_by=operator,
            source_forward_id=forward_id,
        )
        record.identity_incomplete = record.has_unknown_authors()
        return record

    async def _load_forward(
        self, event: Any, component: Any
    ) -> tuple[list[Any], str | None]:
        if isinstance(component, RawForward):
            forward_id = component.forward_id or None
            if component.content:
                raw_nodes = component.content
            elif forward_id:
                raw_nodes = forward_payload_nodes(
                    await self._get_forward(event, forward_id)
                )
            else:
                raise CaptureError("合并转发既没有内联内容，也没有可回退读取的消息 ID")
        elif isinstance(component, Comp.Forward):
            forward_id = str(getattr(component, "id", "") or "")
            if not forward_id or forward_id == NESTED_NODE_SENTINEL:
                raise CaptureError("合并转发缺少可读取的消息 ID")
            raw_nodes = forward_payload_nodes(
                await self._get_forward(event, forward_id)
            )
        elif isinstance(component, Comp.Nodes):
            raw_nodes, forward_id = list(component.nodes), None
        elif isinstance(component, Comp.Node):
            raw_nodes, forward_id = [component], None
        else:
            raise CaptureError("合并转发来源格式无效")
        if not raw_nodes:
            raise CaptureError("合并转发内容为空或已过期")
        return raw_nodes, forward_id

    async def _capture_nodes(
        self,
        event: Any,
        raw_nodes: list[Any],
        group_id: str,
        session: CaptureSession,
        *,
        depth: int,
        ancestors: set[str],
    ) -> tuple[list[ForwardNode], int]:
        settings = session.settings
        session.nodes += len(raw_nodes)
        if session.nodes > settings["max_forward_nodes"]:
            raise CaptureError("合并转发节点数超过配置上限")
        nodes: list[ForwardNode] = []
        total_text = 0
        parsed = []
        for raw_node in raw_nodes:
            author, chain, sent_at = _parse_forward_node(raw_node)
            local = LocalMessage(author, chain, sent_at, _node_group(raw_node))
            for identifier in _node_identifiers(raw_node):
                session.local_messages.setdefault(identifier, local)
            parsed.append(local)
        for local in parsed:
            self._index_nested(local.chain, session)
        for local in parsed:
            author, chain, sent_at = local.author, local.chain, local.sent_at
            author = await self._resolve_author(event, group_id, author)
            await self._check_author_allowed(event, group_id, author, settings)
            reply_snapshot, reply_missing = await self._capture_reply(
                event,
                chain,
                group_id,
                session,
                visited=set(),
                source_group=local.group_id,
                in_forward=True,
            )
            segments: list[QuoteSegment] = []
            nested_forwards: list[NestedForward] = []
            ordinary: list[Any] = []
            for component in chain:
                if not isinstance(component, FORWARD_TYPES):
                    ordinary.append(component)
                    continue
                segments.extend(
                    await self._segments(
                        ordinary, group_id, session, allow_placeholder=True
                    )
                )
                ordinary = []
                if depth >= settings["max_nested_forward_depth"]:
                    raise CaptureError(
                        f"嵌套合并转发深度超过配置上限 {settings['max_nested_forward_depth']}"
                    )
                child_id = _forward_id(component)
                if child_id and child_id in ancestors:
                    raise CaptureError(f"第 {depth + 1} 层嵌套合并转发存在循环引用")
                try:
                    child_raw, child_id = await self._load_forward(event, component)
                    child_nodes, child_text = await self._capture_nodes(
                        event,
                        child_raw,
                        group_id,
                        session,
                        depth=depth + 1,
                        ancestors={*ancestors, child_id} if child_id else ancestors,
                    )
                except CaptureError as exc:
                    raise CaptureError(
                        f"第 {depth + 1} 层嵌套合并转发保存失败: {exc}"
                    ) from exc
                nested_forwards.append(
                    NestedForward(
                        position=len(segments),
                        nodes=child_nodes,
                        source_forward_id=child_id,
                    )
                )
                total_text += child_text
            segments.extend(
                await self._segments(
                    ordinary, group_id, session, allow_placeholder=True
                )
            )
            # 合并转发中若节点只含不支持的段，降级为占位而非整条拒收。
            if not segments and reply_snapshot is None and not nested_forwards:
                segments.append(QuoteSegment(type="text", text="[非文字消息]"))
            total_text += _check_text_limit(segments, settings["max_text_chars"])
            total_text += _reply_text_length(reply_snapshot)
            nodes.append(
                ForwardNode(
                    author=author,
                    segments=segments,
                    source_sent_at=sent_at,
                    reply=reply_snapshot,
                    reply_missing=reply_missing,
                    nested_forwards=nested_forwards,
                )
            )
        return nodes, total_text

    @staticmethod
    def _index_nested(chain: list[Any], session: CaptureSession) -> None:
        """登记内联子转发中的消息（只读内联内容，不发起网络请求）。"""
        for component in chain:
            if not isinstance(component, RawForward) or not component.content:
                continue
            for raw_node in component.content:
                try:
                    author, child_chain, sent_at = _parse_forward_node(raw_node)
                except CaptureError:
                    continue
                local = LocalMessage(
                    author, child_chain, sent_at, _node_group(raw_node)
                )
                for identifier in _node_identifiers(raw_node):
                    session.local_messages.setdefault(identifier, local)
                QuoteCapture._index_nested(child_chain, session)

    async def _capture_reply(
        self,
        event: Any,
        chain: list[Any],
        group_id: str,
        session: CaptureSession,
        *,
        visited: set[str],
        depth: int = 1,
        source_group: str | None = None,
        in_forward: bool = False,
    ) -> tuple[ReplySnapshot | None, bool]:
        settings = session.settings
        replies = [item for item in chain if isinstance(item, REPLY_TYPES)]
        if len(replies) > 1:
            raise CaptureError("消息包含多个回复来源，无法可靠本地化")
        if not replies:
            return None, False
        component = replies[0]
        if isinstance(component, RawReply):
            message_id, message_seq = component.message_id, component.message_seq
        else:
            message_id = str(getattr(component, "id", "") or "")
            message_seq = str(getattr(component, "seq", "") or "") or None
        if not message_id and not message_seq:
            raise CaptureError("回复关系缺少可读取的消息 ID")
        visit_key = message_id or f"seq:{message_seq}"
        if visit_key in visited:
            return ReplySnapshot(
                author=AuthorSnapshot(nickname="更早的回复"),
                segments=[],
                truncated=True,
                source_message_id=message_id or None,
                source_message_seq=message_seq,
            ), False
        fallback_chain = (
            list(getattr(component, "chain", None) or [])
            if isinstance(component, Comp.Reply)
            else []
        )
        incomplete = False
        local = session.local_messages.get(message_id) or (
            session.local_messages.get(message_seq) if message_seq else None
        )
        if local is not None:
            author = AuthorSnapshot(
                user_id=local.author.user_id,
                nickname=local.author.nickname,
                raw_user_id=local.author.raw_user_id,
                identity_source=local.author.identity_source,
            )
            reply_chain = [
                Comp.Plain("[聊天记录]") if isinstance(item, FORWARD_TYPES) else item
                for item in local.chain
            ]
        elif in_forward and (
            visit_key in session.failed_reply_ids
            or time.monotonic() > session.trace_deadline
        ):
            # 同一转发内已确认失效或超出总追溯时间预算，直接标记引用丢失，避免拖慢收录。
            return None, True
        else:
            try:
                payload = await self._get_message(
                    event,
                    message_id,
                    group_id=source_group or group_id,
                    message_seq=message_seq,
                    skip_history_without_seq=in_forward,
                )
                message_seq = (
                    str(
                        payload.get("real_seq")
                        or payload.get("msg_seq")
                        or message_seq
                        or payload.get("message_seq")
                        or ""
                    )
                    or None
                )
                reply_chain = fallback_chain or payload_components(payload)
                author = _payload_author(payload)
            except CaptureError as exc:
                session.failed_reply_ids.add(visit_key)
                logger.debug(
                    "群典：引用源无法追溯，已标记引用丢失；消息ID=%s，消息序号=%s，层级=%s，原因=%s",
                    message_id or "无",
                    message_seq or "无",
                    depth,
                    error_reason(exc),
                )
                if not fallback_chain:
                    return None, True
                reply_chain = fallback_chain
                incomplete = True
                author = _as_author(
                    getattr(component, "sender_id", None),
                    getattr(component, "sender_nickname", None),
                )
        author = await self._resolve_author(event, group_id, author)
        await self._check_author_allowed(event, group_id, author, settings)
        segments = await self._segments(
            reply_chain,
            group_id,
            session,
            nested_forbidden=True,
            allow_placeholder=True,
        )
        nested_exists = any(isinstance(item, REPLY_TYPES) for item in reply_chain)
        truncated = nested_exists and depth >= settings["max_reply_depth"]
        nested, reply_missing = None, False
        if nested_exists and not truncated:
            nested, reply_missing = await self._capture_reply(
                event,
                reply_chain,
                group_id,
                session,
                visited={*visited, visit_key},
                depth=depth + 1,
                source_group=local.group_id if local is not None else source_group,
                in_forward=in_forward,
            )
        if not segments and nested is None and not truncated:
            return None, True
        _check_text_limit(segments, settings["max_text_chars"])
        return ReplySnapshot(
            author=author,
            segments=segments,
            reply=nested,
            truncated=truncated,
            source_message_id=message_id,
            source_message_seq=message_seq,
            incomplete=incomplete,
            reply_missing=reply_missing,
        ), False

    # 消息段 -----------------------------------------------------------

    async def _segments(
        self,
        chain: list[Any],
        group_id: str,
        session: CaptureSession,
        *,
        nested_forbidden: bool = False,
        allow_placeholder: bool = False,
    ) -> list[QuoteSegment]:
        result: list[QuoteSegment] = []

        def append_text(value: str) -> None:
            if result and result[-1].type == "text":
                result[-1].text = (result[-1].text or "") + value
            else:
                result.append(QuoteSegment(type="text", text=value))

        for component in chain:
            if isinstance(component, Comp.Plain):
                if component.text:
                    append_text(str(component.text))
            elif isinstance(component, Comp.At):
                name = str(getattr(component, "name", "") or "").strip()
                target = str(getattr(component, "qq", "") or "")
                append_text(f"@{name or ('全体成员' if target == 'all' else target)}")
            elif isinstance(component, Comp.Image):
                result.append(await self._save_media(component, session, label="图片"))
            elif isinstance(component, RawSticker):
                sticker = await self._save_media(
                    Comp.Image(file=component.file, url=component.url),
                    session,
                    label="贴纸",
                )
                sticker.type = "sticker"
                sticker.emoji_package_id = component.emoji_package_id or None
                sticker.emoji_id = component.emoji_id or None
                sticker.key = component.key or None
                sticker.summary = component.summary or None
                result.append(sticker)
            elif isinstance(component, Comp.Face):
                face_id = str(getattr(component, "id", "") or "").strip()
                if not face_id:
                    raise CaptureError("QQ 表情缺少表情 ID")
                result.append(QuoteSegment(type="face", face_id=face_id))
            elif isinstance(component, RawPlaceholder):
                if allow_placeholder:
                    append_text(component.label)
                else:
                    session.ignored_segments += 1
            elif isinstance(component, FORWARD_TYPES):
                if nested_forbidden:
                    raise CaptureError("暂不支持嵌套合并转发")
            elif isinstance(component, REPLY_TYPES):
                continue
            else:
                session.ignored_segments += 1
        return result

    async def _save_media(
        self, image: Comp.Image, session: CaptureSession, *, label: str
    ) -> QuoteSegment:
        settings = session.settings
        session.images += 1
        limit_key = (
            "max_images_per_forward" if session.is_forward else "max_images_per_record"
        )
        if session.images > settings[limit_key]:
            raise CaptureError(
                "图片数量超过配置上限"
                if label == "图片"
                else "图片与贴纸数量超过配置上限"
            )
        try:
            path = await image.convert_to_file_path()
            data = await asyncio.to_thread(Path(path).read_bytes)
            if len(data) > settings["max_image_mb"] * 1024 * 1024:
                raise ValueError("图片超过单张大小限制")
            limit = settings["max_media_mb"] * 1024 * 1024
            if not await self.reserve_space(session.new_bytes + len(data), limit):
                raise ValueError("全局媒体存储容量已满")
            info, created = await asyncio.to_thread(
                self.media.write,
                data,
                compress=bool(settings.get("compress_large_images", False)),
                threshold_kb=int(settings.get("compress_threshold_kb", 512)),
            )
        except (OSError, ValueError) as exc:
            raise CaptureError(f"{label}保存失败: {exc}") from exc
        except Exception as exc:
            raise CaptureError(f"{label}保存失败: {error_reason(exc)}") from exc
        session.media[info.sha256] = info
        if created:
            session.created.append(info)
        return QuoteSegment(
            type="image", sha256=info.sha256, mime=info.mime, size=info.size
        )

    # 作者 -------------------------------------------------------------

    async def _check_author_allowed(
        self,
        event: Any,
        group_id: str,
        author: AuthorSnapshot,
        settings: dict[str, Any],
    ) -> None:
        excluded = set(settings["excluded_author_ids"])
        if author.user_id in excluded:
            raise CaptureError("该用户不允许被收录")
        if excluded and author.user_id is None:
            raise CaptureError("发送者身份不完整，无法完成禁止收录名单校验")
        if settings["allow_bot_authors"] or author.user_id is None:
            return
        if (await self.members.profile(event, group_id, author.user_id)).is_bot:
            raise CaptureError("配置不允许收录机器人发送的消息")

    async def _resolve_author(
        self, event: Any, group_id: str, author: AuthorSnapshot
    ) -> AuthorSnapshot:
        if (
            author.identity_source == "compat_unverified"
            and author.raw_user_id
            and author.raw_user_id not in PLACEHOLDER_UINS
        ):
            name = (
                await self.members.profile(event, group_id, author.raw_user_id)
            ).name
            if name:
                author.user_id = author.raw_user_id
                author.identity_source = "compat_validated"
                author.nickname = name
            return author
        if author.user_id is None or author.user_id in PLACEHOLDER_UINS:
            return author
        name = (await self.members.profile(event, group_id, author.user_id)).name
        if name:
            author.nickname = name
        return author

    # OneBot 读取（带参数能力缓存） -------------------------------------

    def _msg_variants(
        self, raw_id: str, cached: tuple[str, bool] | None
    ) -> list[tuple[str, Any, bool]]:
        is_num = raw_id.isdigit()
        styles = [("message_id", False), ("id", False)]
        if is_num:
            styles += [("message_id", True), ("id", True)]
        if cached and cached in styles:
            # 命中能力缓存时只做单次调用，不再盲目尝试 4 种变体。
            styles = [cached]
        return [
            (key, int(raw_id) if cast_int else raw_id, cast_int)
            for key, cast_int in styles
        ]

    async def _get_message(
        self,
        event: Any,
        message_id: str,
        *,
        group_id: str,
        message_seq: str | None = None,
        skip_history_without_seq: bool = False,
    ) -> dict[str, Any]:
        if message_id:
            for key, value, cast_int in self._msg_variants(
                message_id, self.capabilities.get_msg_style
            ):
                try:
                    payload = unwrap(
                        await call_action(event, "get_msg", **{key: value})
                    )
                    if isinstance(payload, dict) and payload_components(payload):
                        self.capabilities.get_msg_style = (key, cast_int)
                        return payload
                except Exception as exc:  # noqa: BLE001 - OneBot 实现异常类型不统一。
                    logger.debug(
                        "群典：读取引用消息失败；参数=%s，值=%s，原因=%s",
                        key,
                        value,
                        error_reason(exc),
                    )
        # 转发节点内若没有独立 message_seq，不再拿 message_id 盲查 20 条群历史。
        history_keys = (
            [message_seq]
            if (skip_history_without_seq and message_seq)
            else (
                []
                if skip_history_without_seq
                else [v for v in (message_seq, message_id) if v]
            )
        )
        for raw_value in dict.fromkeys(history_keys):
            value: Any = int(raw_value) if str(raw_value).isdigit() else raw_value
            for variant in (
                {"message_seq": value, "count": 20, "reverseOrder": True},
                {"message_seq": value, "count": 20},
            ):
                try:
                    payload = await call_action(
                        event,
                        "get_group_msg_history",
                        group_id=int(group_id),
                        **variant,
                    )
                    matched = _find_history_message(
                        payload, message_id, message_seq, group_id
                    )
                    if matched is not None:
                        return matched
                except Exception as exc:  # noqa: BLE001
                    logger.debug(
                        "群典：读取群历史回复失败；消息序号=%s，原因=%s",
                        value,
                        error_reason(exc),
                    )
        raise CaptureError("无法读取被引用消息，消息可能已过期")

    async def _get_forward(self, event: Any, forward_id: str) -> dict[str, Any]:
        """兼容 get_forward_msg 参数名和 ID 类型差异，成功后缓存能力。"""
        for key, value, cast_int in self._msg_variants(
            forward_id, self.capabilities.get_forward_style
        ):
            try:
                payload = unwrap(
                    await call_action(event, "get_forward_msg", **{key: value})
                )
                if forward_payload_nodes(payload):
                    self.capabilities.get_forward_style = (key, cast_int)
                    return payload
            except Exception as exc:  # noqa: BLE001
                logger.debug(
                    "群典：读取合并转发失败；参数=%s，值=%s，原因=%s",
                    key,
                    value,
                    error_reason(exc),
                )
        logger.warning(
            "群典：合并转发读取失败；转发ID=%s，原因=所有参数变体均未返回可用节点",
            forward_id,
        )
        raise CaptureError("无法读取合并转发，消息可能已过期")
