"""群典内容规范化与稳定哈希。"""

from __future__ import annotations

import difflib
import hashlib
import json
import unicodedata
from typing import Any

from ..models import (
    AuthorSnapshot,
    ForwardNode,
    QuoteRecord,
    QuoteSegment,
    ReplySnapshot,
)


def normalize_text(value: str) -> str:
    """规范化判重文本，同时保留有意义的内部空白。"""
    normalized = unicodedata.normalize("NFC", value).replace("\r\n", "\n")
    normalized = normalized.replace("\r", "\n")
    lines = [line.rstrip() for line in normalized.split("\n")]
    return "\n".join(lines).strip()


def normalize_search(value: str) -> str:
    """规范化不区分大小写的删除搜索文本。"""
    return normalize_text(value).casefold()


def split_search_terms(value: str) -> list[str]:
    """将搜索短语按空白拆分为规范化多词列表（用于多词 AND 检索）。"""
    return [term for term in normalize_search(value).split() if term]


def text_similarity(left: str, right: str) -> float:
    """计算两段规范化文本的相似度，范围 0.0 到 1.0。"""
    a, b = normalize_search(left), normalize_search(right)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    return difflib.SequenceMatcher(None, a, b).ratio()


def _author_key(author: AuthorSnapshot | None) -> dict[str, str | None]:
    if author is None:
        return {"user_id": None, "nickname": ""}
    return {
        "user_id": author.user_id,
        "nickname": "" if author.user_id else normalize_text(author.nickname),
    }


def _segment_key(segment: QuoteSegment) -> dict[str, Any]:
    if segment.type == "text":
        return {"type": "text", "text": normalize_text(segment.text or "")}
    if segment.type == "face":
        return {"type": "face", "face_id": segment.face_id or ""}
    if segment.type == "sticker":
        return {
            "type": "sticker",
            "sha256": segment.sha256 or "",
            "emoji_package_id": segment.emoji_package_id or "",
            "emoji_id": segment.emoji_id or "",
            "key": segment.key or "",
        }
    return {"type": "image", "sha256": segment.sha256 or ""}


def _reply_key(
    reply: ReplySnapshot | None,
) -> dict[str, Any] | None:
    if reply is None:
        return None
    value = {
        "author": _author_key(reply.author),
        "segments": [_segment_key(segment) for segment in reply.segments],
        "reply": _reply_key(reply.reply),
        "truncated": reply.truncated,
    }
    return value


def _node_key(
    node: ForwardNode,
    *,
    include_reply: bool,
    include_nested: bool,
) -> dict[str, Any]:
    value = {
        "author": _author_key(node.author),
        "segments": [_segment_key(segment) for segment in node.segments],
    }
    if include_reply:
        value["reply"] = _reply_key(node.reply)
    if include_nested:
        value["nested_forwards"] = [
            {
                "position": nested.position,
                "nodes": [
                    _node_key(
                        child,
                        include_reply=include_reply,
                        include_nested=include_nested,
                    )
                    for child in nested.nodes
                ],
            }
            for nested in node.nested_forwards
        ]
    return value


def calculate_record_hash(record: QuoteRecord, *, schema_version: int = 3) -> str:
    """计算排除时间、操作者和昵称变化的稳定内容哈希。"""
    include_reply = schema_version >= 2
    include_nested = schema_version >= 3
    payload: dict[str, Any] = {
        "type": record.type,
        "author": _author_key(record.author),
        "segments": [_segment_key(segment) for segment in record.segments],
        "nodes": [
            _node_key(
                node,
                include_reply=include_reply,
                include_nested=include_nested,
            )
            for node in record.nodes
        ],
    }
    if include_reply:
        payload["reply"] = _reply_key(record.reply)
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()
