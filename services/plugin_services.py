"""五项 AstrBot 插件间服务契约实现。"""

from __future__ import annotations

import asyncio
import contextlib
import random
from pathlib import Path
from typing import Any
from uuid import uuid4

from ..models import AuthorSnapshot, QuoteRecord, QuoteSegment
from ..service_protocol import (
    AvatarCacheContract,
    QuotesCardService,
    QuotesEventsService,
    QuotesIngestService,
    QuotesQueryService,
)
from ..utils.hashing import calculate_record_hash, normalize_search, split_search_terms
from ..utils.timefmt import error_reason, now_iso
from ..utils.validation import identify_image, parse_record_id
from .avatar_cache import AvatarCacheService
from .events import QuoteEventBus
from .insights import compute
from .media import MediaInfo, MediaStore
from .operations import QuoteOperations
from .permissions import PermissionService
from .renderer import CardRenderer
from .settings import SettingsService
from .storage import DuplicateQuoteError, QuoteStorage, StorageError

MAX_SERVICE_IMAGES = 4


def _is_hidden(record: QuoteRecord, values: dict[str, Any]) -> bool:
    excluded = set(values["excluded_author_ids"])
    return bool(excluded) and any(
        author.user_id in excluded for author in record.iter_authors()
    )


def _record_dto(record: QuoteRecord, media: MediaStore) -> dict[str, Any]:
    """将 QuoteRecord 转为纯 JSON 可序列化字典。"""
    media_paths: list[str] = []
    seen_hashes: set[str] = set()
    for seg in record.image_segments():
        if not seg.sha256 or seg.sha256 in seen_hashes:
            continue
        seen_hashes.add(seg.sha256)
        path = media.path(seg.sha256, seg.mime)
        if path.is_file():
            media_paths.append(str(path.resolve()))
    participants = sorted({a.user_id for a in record.iter_authors() if a.user_id})
    author = (
        {
            "user_id": record.author.user_id,
            "nickname": record.author.display_name,
        }
        if record.type == "message" and record.author
        else None
    )
    has_reply = record.reply is not None or any(
        node.reply is not None for node in record.iter_nodes()
    )
    return {
        "id": record.id,
        "short_id": record.id[:8],
        "group_id": record.group_id,
        "type": record.type,
        "text": record.searchable_text(),
        "author": author,
        "participants": participants,
        "nodes_count": sum(1 for _ in record.iter_nodes())
        if record.type == "forward"
        else 1,
        "has_reply": has_reply,
        "tags": list(record.tags),
        "starred": bool(record.starred),
        "note": record.note,
        "send_count": int(record.send_count),
        "recorded_at": record.recorded_at,
        "source_sent_at": record.source_sent_at,
        "media_paths": media_paths,
    }


class QuotesQueryServiceImpl(QuotesQueryService):
    """quotes-query 服务实现：只读查询、抽典、统计、排行与标签。"""

    def __init__(
        self,
        settings: SettingsService,
        storage: QuoteStorage,
        media: MediaStore,
    ):
        self._settings = settings
        self._storage = storage
        self._media = media

    def _allowed_values(self, group_id: str) -> dict[str, Any] | None:
        gid = str(group_id or "").strip()
        if not gid:
            return None
        values = self._settings.for_group(gid)
        if not PermissionService.group_allows(values, gid):
            return None
        return values

    async def _visible_records(
        self,
        group_id: str,
        values: dict[str, Any],
        *,
        user_id: str | None = None,
        partner_id: str | None = None,
        keyword: str = "",
        tag: str | None = None,
        only_starred: bool = False,
        sort: str = "recent",
    ) -> list[QuoteRecord]:
        uid = str(user_id).strip() if user_id else None
        pid = str(partner_id).strip() if partner_id else None
        clean_tag = str(tag or "").strip().lstrip("#")
        terms = split_search_terms(keyword)
        records = await self._storage.group_records(group_id)
        matched: list[QuoteRecord] = []
        for rec in records:
            if _is_hidden(rec, values):
                continue
            if only_starred and not rec.starred:
                continue
            if clean_tag and clean_tag not in rec.tags:
                continue
            if uid and pid:
                if not rec.involves_pair(uid, pid):
                    continue
            elif uid and not rec.involves_user(uid):
                continue
            if terms:
                haystack = normalize_search(rec.searchable_text() + "\n" + rec.note)
                if not all(term in haystack for term in terms):
                    continue
            matched.append(rec)
        if sort == "oldest":
            matched.sort(key=lambda r: (r.recorded_at, r.id))
        elif sort == "source":
            matched.sort(
                key=lambda r: (r.source_sent_at or r.recorded_at, r.id),
                reverse=True,
            )
        elif sort == "hot":
            matched.sort(
                key=lambda r: (r.send_count, r.recorded_at, r.id),
                reverse=True,
            )
        else:
            matched.sort(key=lambda r: (r.recorded_at, r.id), reverse=True)
        return matched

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
        values = self._allowed_values(group_id)
        if values is None:
            return {"total": 0, "items": []}
        safe_limit = max(1, min(50, int(limit)))
        safe_offset = max(0, int(offset))
        matched = await self._visible_records(
            str(group_id),
            values,
            user_id=user_id,
            partner_id=partner_id,
            keyword=keyword,
            tag=tag,
            only_starred=only_starred,
            sort=sort,
        )
        sliced = matched[safe_offset : safe_offset + safe_limit]
        return {
            "total": len(matched),
            "items": [_record_dto(rec, self._media) for rec in sliced],
        }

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
        values = self._allowed_values(group_id)
        if values is None:
            return []
        safe_count = max(1, min(10, int(count)))
        matched = await self._visible_records(
            str(group_id),
            values,
            user_id=user_id,
            partner_id=partner_id,
            keyword=keyword,
            tag=tag,
            only_starred=only_starred,
        )
        if not matched:
            return []
        chosen = random.sample(matched, min(safe_count, len(matched)))
        return [_record_dto(rec, self._media) for rec in chosen]

    async def get_quote(self, group_id: str, record_id: str) -> dict[str, Any] | None:
        values = self._allowed_values(group_id)
        if values is None:
            return None
        gid = str(group_id)
        raw_id = str(record_id or "").strip().lstrip("#")
        if not raw_id:
            return None
        record = await self._storage.get(gid, raw_id)
        if record is None:
            prefix = parse_record_id(f"#{raw_id}")
            if not prefix:
                return None
            matches = await self._storage.find_by_prefix(gid, prefix)
            if len(matches) != 1:
                return None
            record = matches[0]
        if _is_hidden(record, values):
            return None
        return _record_dto(record, self._media)

    async def get_group_stats(self, group_id: str) -> dict[str, Any]:
        values = self._allowed_values(group_id)
        if values is None:
            return {
                "total": 0,
                "messages": 0,
                "forwards": 0,
                "with_images": 0,
                "starred": 0,
                "earliest": None,
                "latest": None,
                "tags_count": 0,
            }
        gid = str(group_id)
        info = await self._storage.info(gid)
        tags = await self._storage.list_tags(gid)
        return {
            "total": int(info["total"]),
            "messages": int(info["messages"]),
            "forwards": int(info["forwards"]),
            "with_images": int(info["with_images"]),
            "starred": int(info["starred"]),
            "earliest": info["earliest"],
            "latest": info["latest"],
            "tags_count": len(tags),
        }

    async def get_user_stats(
        self, group_id: str, user_id: str
    ) -> dict[str, Any] | None:
        values = self._allowed_values(group_id)
        uid = str(user_id or "").strip()
        if values is None or not uid:
            return None
        if uid in set(values["excluded_author_ids"]):
            return None
        records = [
            rec
            for rec in await self._storage.group_records(str(group_id))
            if not _is_hidden(rec, values)
        ]
        insights = compute(records)
        stats = insights.users.get(uid)
        recorded = insights.recorders.get(uid, 0)
        if stats is None and not recorded:
            return None
        return {
            "user_id": uid,
            "nickname": insights.names.get(uid, uid),
            "total": stats.total if stats else 0,
            "messages": stats.messages if stats else 0,
            "forwards": stats.forwards if stats else 0,
            "with_images": stats.with_images if stats else 0,
            "starred": stats.starred if stats else 0,
            "rank": insights.rank_of(uid),
            "total_ranked_users": len(insights.users),
            "recorded_count": recorded,
            "earliest": stats.earliest if stats else None,
            "latest": stats.latest if stats else None,
        }

    async def get_ranking(
        self, group_id: str, *, kind: str = "authors", limit: int = 10
    ) -> list[dict[str, Any]]:
        values = self._allowed_values(group_id)
        if values is None:
            return []
        safe_limit = max(1, min(30, int(limit)))
        gid = str(group_id)
        if kind == "hot":
            hot = await self._storage.hot_records(
                gid, limit=safe_limit, excluded=values["excluded_author_ids"]
            )
            return [
                {
                    "rank": idx,
                    "record_id": rec.id,
                    "short_id": rec.id[:8],
                    "send_count": rec.send_count,
                    "author": rec.author.display_name if rec.author else "合并转发",
                    "text": rec.searchable_text()[:80],
                }
                for idx, rec in enumerate(hot, start=1)
                if not _is_hidden(rec, values)
            ]
        records = [
            rec
            for rec in await self._storage.group_records(gid)
            if not _is_hidden(rec, values)
        ]
        insights = compute(records)
        if kind == "recorders":
            rows = sorted(
                insights.recorders.items(), key=lambda item: (-item[1], item[0])
            )[:safe_limit]
        else:
            rows = insights.ranking()[:safe_limit]
        return [
            {
                "rank": idx,
                "user_id": uid,
                "nickname": insights.names.get(uid, uid),
                "count": count,
            }
            for idx, (uid, count) in enumerate(rows, start=1)
        ]

    async def list_tags(self, group_id: str) -> list[dict[str, Any]]:
        if self._allowed_values(group_id) is None:
            return []
        return await self._storage.list_tags(str(group_id))


class QuotesCardServiceImpl(QuotesCardService):
    """quotes-card 服务实现：生成保留 10 分钟的只读临时卡片 PNG。"""

    def __init__(
        self,
        settings: SettingsService,
        storage: QuoteStorage,
        cards: CardRenderer,
    ):
        self._settings = settings
        self._storage = storage
        self._cards = cards

    async def render_record(
        self,
        group_id: str,
        record_id: str,
        *,
        theme: str | None = None,
        preset: str | None = None,
        show_id: bool | None = None,
    ) -> dict[str, Any]:
        gid = str(group_id or "").strip()
        values = self._settings.for_group(gid) if gid else None
        if values is None or not PermissionService.group_allows(values, gid):
            return {"ok": False, "paths": [], "error": "当前群未启用群典服务"}
        raw_id = str(record_id or "").strip().lstrip("#")
        record = await self._storage.get(gid, raw_id)
        if record is None and (prefix := parse_record_id(f"#{raw_id}")):
            matches = await self._storage.find_by_prefix(gid, prefix)
            if len(matches) == 1:
                record = matches[0]
        if record is None:
            return {"ok": False, "paths": [], "error": "记录不存在或已被删除"}
        if _is_hidden(record, values):
            return {"ok": False, "paths": [], "error": "该记录涉及禁止收录的用户"}
        safe_theme = theme if theme in {"light", "dark"} else None
        safe_preset = preset if preset in {"paper", "ink", "modern", "bubble"} else None
        try:
            if record.type == "message":
                paths = await self._cards.card_paths(
                    record,
                    values,
                    service_scoped=True,
                    theme_override=safe_theme,
                    preset_override=safe_preset,
                    show_id_override=show_id,
                )
            else:
                path = await self._cards.chat_card_path(
                    record,
                    values,
                    service_scoped=True,
                    theme_override=safe_theme,
                    show_id_override=show_id,
                )
                paths = [path]
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "paths": [], "error": error_reason(exc)}
        return {"ok": True, "paths": paths, "error": None}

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
        imgs = [str(p) for p in (image_paths or []) if str(p).strip()]
        if len(imgs) > MAX_SERVICE_IMAGES:
            return {
                "ok": False,
                "paths": [],
                "error": f"图片数量不能超过 {MAX_SERVICE_IMAGES} 张",
            }
        if not str(text or "").strip() and not imgs:
            return {"ok": False, "paths": [], "error": "正文和图片不能同时为空"}
        values = self._settings.global_settings()
        safe_theme = theme if theme in {"light", "dark"} else None
        safe_preset = preset if preset in {"paper", "ink", "modern", "bubble"} else None
        try:
            paths = await self._cards.custom_quote_paths(
                text=str(text or ""),
                author_name=str(author_name or "群友"),
                author_id=str(author_id) if author_id else None,
                recorded_at=str(recorded_at or ""),
                reply_author=str(reply_author or ""),
                reply_text=str(reply_text or ""),
                image_paths=imgs,
                settings=values,
                theme_override=safe_theme,
                preset_override=safe_preset,
                service_scoped=True,
            )
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "paths": [], "error": error_reason(exc)}
        return {"ok": True, "paths": paths, "error": None}


class QuotesEventsServiceImpl(QuotesEventsService):
    """quotes-events 服务实现：代理事件总线订阅管理。"""

    def __init__(self, events: QuoteEventBus):
        self._events = events

    async def subscribe(
        self, plugin_id: str, service_id: str, events: list[str]
    ) -> dict[str, Any]:
        return self._events.subscribe(plugin_id, service_id, events)

    async def unsubscribe(self, plugin_id: str, service_id: str) -> bool:
        return self._events.unsubscribe(plugin_id, service_id)


class AvatarCacheServiceImpl(AvatarCacheContract):
    """avatar-cache 服务实现：共享本地 QQ 头像缓存。"""

    def __init__(self, settings: SettingsService, avatars: AvatarCacheService):
        self._settings = settings
        self._avatars = avatars

    async def get_avatar_path(
        self, user_id: str, *, fetch_if_missing: bool = True
    ) -> str | None:
        return await self._avatars.get_local_path(
            user_id,
            self._settings.global_settings(),
            fetch_if_missing=bool(fetch_if_missing),
        )

    async def prefetch_avatars(self, user_ids: list[str]) -> dict[str, str | None]:
        return await self._avatars.prefetch_many(
            list(user_ids), self._settings.global_settings()
        )


class QuotesIngestServiceImpl(QuotesIngestService):
    """quotes-ingest 服务实现：受控外部写入，默认关闭。"""

    def __init__(
        self,
        settings: SettingsService,
        storage: QuoteStorage,
        media: MediaStore,
        avatars: AvatarCacheService,
        operations: QuoteOperations,
        events: QuoteEventBus,
    ):
        self._settings = settings
        self._storage = storage
        self._media = media
        self._avatars = avatars
        self._operations = operations
        self._events = events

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
        gid = str(group_id or "").strip()
        caller = str(source_plugin or "").strip()
        if not gid or not caller:
            return {
                "status": "rejected",
                "record_id": None,
                "reason": "group_id 与 source_plugin 不能为空",
            }
        global_vals = self._settings.global_settings()
        if not global_vals.get("service_ingest_enabled", False):
            return {
                "status": "rejected",
                "record_id": None,
                "reason": "未开启外部插件写入服务（service_ingest_enabled）",
            }
        allowlist = [
            item.strip().lower()
            for item in global_vals.get("service_ingest_allowlist", [])
            if str(item).strip()
        ]
        if allowlist and caller.lower() not in allowlist:
            return {
                "status": "rejected",
                "record_id": None,
                "reason": f"来源插件 {caller} 不在写入白名单内",
            }
        values = self._settings.for_group(gid)
        if not PermissionService.group_allows(values, gid):
            return {
                "status": "rejected",
                "record_id": None,
                "reason": "目标群不在允许名单内",
            }
        aid = str(author_id or "").strip()
        if aid and aid in set(values["excluded_author_ids"]):
            return {
                "status": "rejected",
                "record_id": None,
                "reason": "该作者位于禁止收录名单内",
            }
        clean_text = str(text or "").strip()
        if len(clean_text) > values["max_text_chars"]:
            return {
                "status": "rejected",
                "record_id": None,
                "reason": f"正文长度超过上限 {values['max_text_chars']}",
            }
        raw_imgs = [str(p) for p in (image_paths or []) if str(p).strip()]
        if len(raw_imgs) > MAX_SERVICE_IMAGES:
            return {
                "status": "rejected",
                "record_id": None,
                "reason": f"单条图片数量不能超过 {MAX_SERVICE_IMAGES} 张",
            }
        if not clean_text and not raw_imgs:
            return {
                "status": "rejected",
                "record_id": None,
                "reason": "正文与图片不能同时为空",
            }
        segments: list[QuoteSegment] = []
        if clean_text:
            segments.append(QuoteSegment(type="text", text=clean_text))
        created_media: list[MediaInfo] = []
        media_map: dict[str, MediaInfo] = {}
        try:
            async with self._operations.media_lock:
                for raw_path in raw_imgs:
                    path = Path(raw_path)
                    if not path.is_file():
                        raise ValueError(f"图片文件不存在：{raw_path}")
                    data = await asyncio.to_thread(path.read_bytes)
                    if len(data) > values["max_image_bytes"]:
                        raise ValueError("图片超过单张体积上限")
                    identify_image(data)
                    if not await self._avatars.reserve(
                        len(data), values["max_total_media_bytes"]
                    ):
                        raise ValueError("媒体总容量已达到上限")
                    info, created = await asyncio.to_thread(
                        self._media.write,
                        data,
                        compress=bool(values.get("compress_large_images", False)),
                        threshold_kb=int(values.get("compress_threshold_kb", 512)),
                    )
                    media_map[info.sha256] = info
                    if created:
                        created_media.append(info)
                    segments.append(
                        QuoteSegment(
                            type="image",
                            sha256=info.sha256,
                            mime=info.mime,
                            size=info.size,
                        )
                    )
                clean_tags = list(
                    dict.fromkeys(
                        str(t).strip().lstrip("#")[:20]
                        for t in (tags or [])
                        if str(t).strip().lstrip("#")
                    )
                )[:12]
                record = QuoteRecord(
                    id=uuid4().hex,
                    group_id=gid,
                    type="message",
                    content_hash="",
                    recorded_at=now_iso(),
                    recorded_by=AuthorSnapshot(
                        user_id=str(recorded_by_id or "0"),
                        nickname=str(recorded_by_name or caller),
                        identity_source=f"service:{caller}",
                    ),
                    author=AuthorSnapshot(
                        user_id=aid or None,
                        nickname=str(author_name or aid or "群友"),
                        identity_source=f"service:{caller}",
                    ),
                    segments=segments,
                    source_message_id=str(source_message_id)
                    if source_message_id
                    else None,
                    source_sent_at=str(source_sent_at) if source_sent_at else None,
                    tags=clean_tags,
                    note=str(note or "").strip()[:300],
                )
                record.content_hash = calculate_record_hash(record)
                await self._storage.add(
                    record, values["max_records_per_group"], media_map.values()
                )
        except DuplicateQuoteError as exc:
            await self._cleanup_media(created_media)
            return {
                "status": "duplicate",
                "record_id": exc.record.id,
                "reason": "已存在相同内容的群典记录",
            }
        except (StorageError, ValueError, OSError) as exc:
            await self._cleanup_media(created_media)
            return {
                "status": "rejected",
                "record_id": None,
                "reason": error_reason(exc),
            }
        if aid:
            await self._avatars.prefetch(aid, values)
        self._events.emit(
            "quote.added",
            group_id=gid,
            record_id=record.id,
            record_type=record.type,
            author_id=aid or None,
            participant_ids=[aid] if aid else [],
            operator_id=str(recorded_by_id or ""),
            source=f"service:{caller}",
            tags=list(record.tags),
            text_preview=clean_text[:80],
        )
        return {"status": "added", "record_id": record.id, "reason": None}

    async def _cleanup_media(self, created: list[MediaInfo]) -> None:
        if not created:
            return
        with contextlib.suppress(Exception):
            registered = await self._storage.media_rows(info.sha256 for info in created)
            for info in created:
                if info.sha256 not in registered:
                    await asyncio.to_thread(self._media.delete, info.sha256, info.mime)


def build_service_registrations(
    *,
    settings: SettingsService,
    storage: QuoteStorage,
    media: MediaStore,
    avatars: AvatarCacheService,
    cards: CardRenderer,
    operations: QuoteOperations,
    events: QuoteEventBus,
) -> list[tuple[type, Any]]:
    """构建传给 context.service.provide(...) 的全部服务注册元组。"""
    return [
        (QuotesQueryService, QuotesQueryServiceImpl(settings, storage, media)),
        (QuotesCardService, QuotesCardServiceImpl(settings, storage, cards)),
        (QuotesEventsService, QuotesEventsServiceImpl(events)),
        (AvatarCacheContract, AvatarCacheServiceImpl(settings, avatars)),
        (
            QuotesIngestService,
            QuotesIngestServiceImpl(
                settings, storage, media, avatars, operations, events
            ),
        ),
    ]
