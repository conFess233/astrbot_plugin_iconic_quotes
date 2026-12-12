"""调用语法识别：从原始消息解析正文、@ 目标、标签、连录窗口并判定路由。

优先解析 OneBot 原始段，避免框架加工的昵称与正文改变调用边界。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

import astrbot.api.message_components as Comp

from ..utils.help import is_help_keyword
from ..utils.validation import (
    extract_tags,
    match_command_syntax,
    parse_command_segments,
    strip_trailing_punctuation,
)
from .onebot import REPLY_TYPES, cq_components

COMMAND_EVENT_KEY = "iconic_quotes_command_event"

RANK_WORDS = frozenset({"排行", "排行榜", "rank"})
SEARCH_LIST_WORDS = frozenset({"搜", "查找", "列表", "list"})
RECENT_WORDS = frozenset({"最新", "最近", "recent"})
HOT_WORDS = frozenset({"热门", "最热", "hot"})
STAR_WORDS = frozenset({"精选", "典中典", "收藏", "star"})
GUESS_WORDS = frozenset({"猜猜", "谁说的", "guess"})
REPORT_WORDS = frozenset({"月报", "总结", "report"})
CHAT_IMG_WORDS = frozenset({"图", "长图", "截图"})
LOOKUP_USER_WORDS = frozenset({"查", "找人"})
UNDO_WORDS = frozenset({"撤回", "删典", "撤销", "取消入典"})
STAR_TOGGLE_WORDS = frozenset({"精选", "加星", "典中典", "⭐", "🌟", "取消精选"})

_WINDOW_PATTERN = re.compile(
    r"^([+-]\d{1,2})(?:\s+(同人|only|self))?(?:\s+(.*))?$", re.IGNORECASE
)


@dataclass(slots=True, frozen=True)
class CallInput:
    text: str
    targets: list[str]


@dataclass(slots=True, frozen=True)
class AddOptions:
    """添加指令的附加参数：连录偏移、是否仅同人、附加标签。"""

    offset: int = 0
    same_author: bool = False
    tags: tuple[str, ...] = ()


@dataclass(slots=True, frozen=True)
class Route:
    """一次已识别的插件调用：操作名与参数尾部。"""

    operation: str
    argument: str | None = None


def parse_add_tail(tail: str | None) -> AddOptions | None:
    """解析添加命令尾部（如 `+3`、`-2 同人 #发癫`、`#标签`）；无法识别返回 None。"""
    cleaned = strip_trailing_punctuation(str(tail or ""))
    if not cleaned:
        return AddOptions()
    rest, tags = extract_tags(cleaned)
    if not rest:
        return AddOptions(tags=tuple(tags))
    match = _WINDOW_PATTERN.fullmatch(rest)
    if not match:
        return None
    offset = int(match.group(1))
    same_author = bool(match.group(2))
    extra = (match.group(3) or "").strip()
    if extra:
        extra_rest, extra_tags = extract_tags(extra)
        if extra_rest:
            return None
        tags = list(dict.fromkeys([*tags, *extra_tags]))
    if offset == 0 or abs(offset) > 20:
        return None
    return AddOptions(offset=offset, same_author=same_author, tags=tuple(tags))


def _prefix_list(wake_prefixes: Any) -> list[str]:
    if isinstance(wake_prefixes, str):
        return [wake_prefixes]
    if isinstance(wake_prefixes, (list, tuple, set)):
        return [str(item) for item in wake_prefixes]
    return ["/"]


def call_input(event: Any, wake_prefixes: Any = ()) -> CallInput:
    """返回调用正文与按出现顺序去重的 @ 目标。"""
    call = _parse_call(event)
    for prefix in sorted(
        filter(None, _prefix_list(wake_prefixes)), key=len, reverse=True
    ):
        if call.text.startswith(prefix):
            return CallInput(call.text[len(prefix) :].lstrip(), call.targets)
    return call


def _parse_call(event: Any) -> CallInput:
    bot_id = str(event.get_self_id() or "")
    raw = getattr(event.message_obj, "raw_message", None)
    if isinstance(raw, dict) and isinstance(raw.get("message"), list):
        segments = raw["message"]
        if any(not isinstance(item, dict) for item in segments):
            return CallInput("", [])
        return CallInput(*parse_command_segments(segments, bot_id))
    if isinstance(raw, dict):
        raw_text = raw.get("message")
        if not isinstance(raw_text, str):
            raw_text = raw.get("raw_message")
        if not isinstance(raw_text, str):
            return CallInput("", [])
        components = cq_components(raw_text)
    else:
        components = event.get_messages()
    segments = []
    for item in components:
        if isinstance(item, Comp.Plain):
            segments.append({"type": "text", "data": {"text": item.text}})
        elif isinstance(item, Comp.At):
            segments.append({"type": "at", "data": {"qq": item.qq}})
        elif isinstance(item, REPLY_TYPES):
            segments.append({"type": "reply"})
        else:
            segments.append({"type": "other"})
    return CallInput(*parse_command_segments(segments, bot_id))


def capture_source_count(event: Any) -> int:
    """统计唯一收录来源，兼容 AstrBot 未展开的原始 reply 段。"""
    messages = list(event.get_messages())
    count = sum(
        isinstance(item, (Comp.Reply, Comp.Forward, Comp.Node, Comp.Nodes))
        for item in messages
    )
    if any(isinstance(item, Comp.Reply) for item in messages):
        return count
    raw = getattr(event.message_obj, "raw_message", None)
    raw_segments = raw.get("message") if isinstance(raw, dict) else None
    if isinstance(raw_segments, list) and any(
        isinstance(item, dict) and item.get("type") == "reply" for item in raw_segments
    ):
        count += 1
    return count


def is_command_event(event: Any, wake_prefixes: Any) -> bool:
    """命令事件不再进入关键词监听，避免去前缀后的正文二次命中。"""
    if event.get_extra(COMMAND_EVENT_KEY, False):
        return True
    candidates = [str(getattr(event.message_obj, "message_str", "") or "")]
    raw = getattr(event.message_obj, "raw_message", None)
    if isinstance(raw, dict) and isinstance(raw.get("raw_message"), str):
        candidates.append(raw["raw_message"])
    return any(
        prefix and candidate.strip().startswith(prefix)
        for prefix in _prefix_list(wake_prefixes)
        for candidate in candidates
    )


def is_bot_message(event: Any) -> bool:
    if str(event.get_sender_id()) == str(event.get_self_id()):
        return True
    raw = getattr(event.message_obj, "raw_message", None)
    sender = raw.get("sender", {}) if isinstance(raw, dict) else {}
    return bool(sender.get("is_bot") or sender.get("is_robot"))


def _subcommand(call: CallInput, tail: str | None) -> Route | None:
    """查询关键词后的全部子命令识别；普通关键词搜索返回 None。"""
    raw = (tail or "").strip()
    if not raw:
        return None
    head, _, rest = raw.partition(" ")
    head_clean = strip_trailing_punctuation(head).casefold()
    rest_clean = rest.strip() or None
    if head_clean == "info" and not rest_clean:
        return Route("info")
    if head_clean in RANK_WORDS and not call.targets and not rest_clean:
        return Route("rank")
    if head_clean in SEARCH_LIST_WORDS and not call.targets:
        return Route("search_list", rest_clean)
    if head_clean in RECENT_WORDS and not call.targets:
        return Route("recent", rest_clean)
    if head_clean in HOT_WORDS and not call.targets:
        return Route("hot", rest_clean)
    if head_clean in STAR_WORDS:
        return Route("starred", rest_clean)
    if head_clean in GUESS_WORDS and not call.targets:
        if (
            rest_clean
            and strip_trailing_punctuation(rest_clean).casefold() in RANK_WORDS
        ):
            return Route("guess_rank")
        if not rest_clean:
            return Route("guess")
    if head_clean in REPORT_WORDS:
        return Route("report", rest_clean)
    if head_clean in CHAT_IMG_WORDS and not call.targets and rest_clean:
        return Route("chat_card", rest_clean)
    if head_clean in LOOKUP_USER_WORDS and not call.targets and rest_clean:
        return Route("lookup_user", rest_clean)
    return None


def route_add_command(call: CallInput) -> Route | None:
    """`/添加群典` 指令：支持无参、`+N/-N [同人]` 与 `#标签`。"""
    matched, tail = match_command_syntax(call.text, ["添加群典"])
    if not matched:
        return None
    if tail and parse_add_tail(tail) is None:
        return None
    return Route("add", tail)


def route_query_command(call: CallInput, values: dict[str, Any]) -> Route | None:
    """`/群典` 指令：统计、帮助、子命令或查询；正文不完整匹配时不接管。"""
    matched, tail = match_command_syntax(call.text, ["群典"])
    if not matched:
        return None
    if route := _subcommand(call, tail):
        return route
    if not call.targets and is_help_keyword(tail, values["help_keywords"]):
        return Route("help")
    return Route("query", tail)


def route_keyword(
    call: CallInput,
    values: dict[str, Any],
    *,
    has_source: bool,
    replied_bot_link: bool = False,
) -> Route | None:
    """无前缀关键词路由。

    无引用来源的纯添加关键词静默忽略，避免日常聊天提及“入典”误触发用法报错。
    """
    if not call.text:
        return None
    stripped = strip_trailing_punctuation(call.text)
    if replied_bot_link and not call.targets:
        if stripped in UNDO_WORDS:
            return Route("undo")
        if stripped in STAR_TOGGLE_WORDS:
            return Route("star_toggle")
    if (
        values.get("guess_game_enabled", True)
        and not call.targets
        and stripped == "谁说的"
    ):
        return Route("guess")
    add_matched, add_tail = match_command_syntax(
        call.text, list(values["add_keywords"])
    )
    add_valid = (
        values["add_keyword_enabled"]
        and add_matched
        and (not add_tail or parse_add_tail(add_tail) is not None)
    )
    query_matched, query_tail = match_command_syntax(
        call.text, list(values["query_keywords"])
    )
    query_match = values["query_keyword_enabled"] and query_matched
    burst_matched, burst_tail = match_command_syntax(
        call.text, list(values["burst_keywords"])
    )
    if (
        query_match
        and not call.targets
        and is_help_keyword(query_tail, list(values["help_keywords"]))
    ):
        return Route("help")
    if query_match and (route := _subcommand(call, query_tail)):
        return route
    if values["burst_keyword_enabled"] and burst_matched:
        return Route("burst", burst_tail)
    if add_valid and has_source:
        return Route("add", add_tail)
    if query_match:
        return Route("query", query_tail)
    return None
