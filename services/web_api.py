"""插件可视化视图的管理接口：鉴权、参数校验、记录治理、看板、运维与备份管理。"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import copy
import functools
import os
import tempfile
import time
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from astrbot.api import logger
from astrbot.api.web import (
    PluginUploadFile,
    error_response,
    file_response,
    json_response,
    request,
)

from ..models import AuthorSnapshot, QuoteRecord, QuoteSegment, remove_forward_node
from ..utils.hashing import calculate_record_hash, normalize_search
from ..utils.help import build_help_text, is_legacy_default_help
from ..utils.timefmt import error_reason, now_iso
from ..utils.validation import validate_numeric_id
from .avatar_cache import AvatarCacheService
from .backup import BackupService
from .config_schema import describe_schema
from .events import QuoteEventBus
from .insights import dashboard_insights
from .media import MediaInfo, MediaStore, compress_static_image
from .members import MemberService
from .onebot import OneBotCapabilities
from .operations import QuoteOperations
from .proactive import GroupSession, SessionRegistry
from .renderer import CardRenderer
from .sender import OperationContext
from .settings import SettingsService
from .storage import QuoteStorage, StorageError

IMPORT_TOKEN_SECONDS = 600
MAX_UPLOAD_BYTES = 1024 * 1024 * 1024
MAX_PREVIEW_BYTES = 20 * 1024 * 1024
MAX_PREVIEW_TEXT = 2000
MAX_CHAT_CARD_NODES = 25
THUMBNAIL_PIXELS = 320
PREVIEW_TEXT = "今晚谁再说一句“最后一把”，我就把网线拔了。"

Handler = Callable[..., Awaitable[Any]]


class ApiError(ValueError):
    """带 HTTP 状态码的接口错误。"""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def endpoint(func: Handler) -> Handler:
    """统一校验 Dashboard 登录，并把业务异常转换为错误响应。"""

    @functools.wraps(func)
    async def wrapper(self: WebApi, *args: Any, **kwargs: Any) -> Any:
        if not request.username:
            return error_response("未登录 Dashboard", status_code=401)
        try:
            result = await func(self, *args, **kwargs)
        except ApiError as exc:
            return error_response(str(exc), status_code=exc.status_code)
        except (StorageError, TypeError, ValueError, OSError) as exc:
            return error_response(str(exc))
        except Exception:  # noqa: BLE001 - 接口边界不向页面暴露未知异常细节。
            logger.exception("群典：管理接口 %s 失败", func.__name__)
            return error_response("操作失败，请查看 AstrBot 日志", status_code=500)
        return result if not isinstance(result, dict) else json_response(result)

    return wrapper


def _alias_targets(record: QuoteRecord) -> list[str]:
    """别名允许覆盖的作者：转发节点与回复快照，不含普通消息作者。"""
    names = [node.author.nickname for node in record.iter_nodes()]
    names += [reply.author.nickname for reply in record.iter_replies()]
    return [normalize_search(name) for name in names]


def _resolve_node_by_path(nodes: list[Any], path: list[int]) -> Any:
    """按 [node_idx, nested_idx, node_idx, ...] 定位目标转发节点。"""
    current = nodes
    for step in range(0, len(path) - 1, 2):
        node = current[path[step]]
        nested = node.nested_forwards[path[step + 1]]
        current = nested.nodes
    return current[path[-1]]


class WebApi:
    """向已登录 Dashboard 用户提供受校验的管理能力。"""

    def __init__(
        self,
        *,
        config: Any,
        settings: SettingsService,
        storage: QuoteStorage,
        media: MediaStore,
        avatars: AvatarCacheService,
        members: MemberService,
        backups: BackupService,
        cards: CardRenderer,
        operations: QuoteOperations,
        data_root: Path,
        context: Any = None,
        sessions: SessionRegistry | None = None,
        capabilities: OneBotCapabilities | None = None,
        events: QuoteEventBus | None = None,
        registered_services: Callable[[], list[str]] | None = None,
    ):
        self.config = config
        self.settings = settings
        self.storage = storage
        self.media = media
        self.avatars = avatars
        self.members = members
        self.backups = backups
        self.cards = cards
        self.operations = operations
        self.data_root = data_root
        self.context = context
        self.sessions = sessions
        self.capabilities = capabilities
        self.events = events
        self._registered_services = registered_services or (list)
        self._pending_imports: dict[str, dict[str, Any]] = {}
        self._config_lock = asyncio.Lock()
        self._integrity_lock = asyncio.Lock()
        self._compress_lock = asyncio.Lock()

    def routes(self) -> list[tuple[str, Handler, list[str], str]]:
        return [
            ("stats", self.stats, ["GET"], "群典统计"),
            ("records", self.records, ["GET"], "浏览群典"),
            ("records/update", self.update_record, ["POST"], "编辑群典备注标签与作者"),
            ("records/delete", self.delete, ["POST"], "删除群典"),
            ("records/trash", self.trash_records, ["GET"], "浏览回收站"),
            ("records/restore", self.restore_records, ["POST"], "恢复回收站记录"),
            ("records/purge", self.purge_records, ["POST"], "永久删除回收站记录"),
            ("records/send", self.send_to_group, ["POST"], "主动发送群典到群聊"),
            ("records/nodes/delete", self.delete_node, ["POST"], "删除合并转发节点"),
            ("insights", self.insights, ["GET"], "群典数据看板"),
            ("audit", self.audit, ["GET"], "删除审计"),
            ("config", self.get_config, ["GET"], "读取配置"),
            ("config/schema", self.get_config_schema, ["GET"], "读取配置表单定义"),
            ("config/save", self.save_config, ["POST"], "保存配置"),
            ("aliases/preview", self.preview_aliases, ["POST"], "预览作者别名影响"),
            ("backup/export", self.export, ["GET"], "导出备份"),
            ("backup/import", self.import_backup, ["POST"], "预检导入备份"),
            ("backup/import/commit", self.commit_import, ["POST"], "确认导入备份"),
            ("backup/files", self.backup_files, ["GET"], "服务端备份文件列表"),
            (
                "backup/files/download",
                self.download_backup_file,
                ["GET"],
                "下载服务端备份文件",
            ),
            (
                "backup/files/delete",
                self.delete_backup_file,
                ["POST"],
                "删除服务端备份文件",
            ),
            ("preview", self.preview, ["POST"], "预览卡片"),
            ("preview/draft", self.preview_draft, ["POST"], "用配置草稿预览卡片"),
            ("media-data", self.media_data, ["GET"], "预览群典图片"),
            ("avatar-data", self.avatar_data, ["GET"], "预览本地头像"),
            ("avatars/stats", self.avatar_stats, ["GET"], "头像缓存统计"),
            ("avatars/cleanup", self.cleanup_avatars, ["POST"], "清理无引用头像"),
            ("avatars/clear", self.clear_avatars, ["POST"], "清空头像缓存"),
            ("integrity/check", self.integrity_check, ["POST"], "媒体完整性检查"),
            ("maintenance/duplicates", self.scan_duplicates, ["GET"], "疑似重复巡检"),
            (
                "maintenance/compress-media",
                self.compress_media,
                ["POST"],
                "存量媒体瘦身",
            ),
            ("maintenance/diagnostics", self.diagnostics, ["GET"], "系统与投票诊断"),
        ]

    async def close(self) -> None:
        """插件停止时清理尚未确认的上传文件。"""
        for pending in self._pending_imports.values():
            with contextlib.suppress(OSError):
                Path(pending["path"]).unlink(missing_ok=True)
        self._pending_imports.clear()

    @staticmethod
    async def _json() -> dict[str, Any]:
        payload = await request.json(default=None)
        if not isinstance(payload, dict):
            raise ApiError("请求格式无效")
        return payload

    def _emit_record(self, event_name: str, record: QuoteRecord, source: str) -> None:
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
            operator_id=f"dashboard:{request.username}",
            source=source,
            tags=list(record.tags),
            text_preview=record.searchable_text()[:80],
        )

    # 统计、记录与回收站 -----------------------------------------------

    @endpoint
    async def stats(self) -> dict[str, Any]:
        groups = await self.storage.summaries()
        global_vals = self.settings.global_settings()
        for item in groups:
            item["limit"] = self.settings.for_group(item["group_id"])[
                "max_records_per_group"
            ]
        avatars = await self.avatars.stats()
        return {
            "groups": groups,
            "media_bytes": await self.storage.media_usage(),
            "media_limit": global_vals["max_media_mb"] * 1024 * 1024,
            "avatar_count": avatars["count"],
            "avatar_bytes": avatars["bytes"],
            "storage_root": str(self.data_root),
            "trash_retention_days": int(global_vals.get("trash_retention_days", 14)),
        }

    @endpoint
    async def records(self) -> dict[str, Any]:
        query = request.query
        group_id = validate_numeric_id(query.get("group_id"), "群号")
        page = max(1, query.get("page", 1, type=int))
        page_size = min(100, max(1, query.get("page_size", 20, type=int)))
        has_image = str(query.get("has_image", "") or "").casefold()
        health = str(query.get("health", "") or "").casefold()
        starred = str(query.get("starred", "") or "").casefold()
        sort = str(query.get("sort", "recent") or "recent").casefold()
        if sort == "source":
            sort = "source_time"
        rows, total = await self.storage.page(
            group_id,
            record_type=str(query.get("type", "") or ""),
            has_image={"true": True, "false": False}.get(has_image),
            healthy={"healthy": True, "broken": False}.get(health),
            only_starred={"true": True, "false": False}.get(starred),
            author_id=str(query.get("author_id", "") or "").strip(),
            tag=str(query.get("tag", "") or "").strip().lstrip("#"),
            needle=normalize_search(str(query.get("q", "") or "")),
            sort=sort,
            deleted=False,
            page=page,
            page_size=page_size,
        )
        tags = await self.storage.list_tags(group_id)
        authors = await self.storage.group_authors(group_id)
        return {
            "items": [
                {**record.to_dict(), "broken": not healthy} for record, healthy in rows
            ],
            "total": total,
            "page": page,
            "page_size": page_size,
            "tags": tags,
            "authors": authors,
        }

    @endpoint
    async def trash_records(self) -> dict[str, Any]:
        query = request.query
        group_id = validate_numeric_id(query.get("group_id"), "群号")
        page = max(1, query.get("page", 1, type=int))
        page_size = min(100, max(1, query.get("page_size", 20, type=int)))
        rows, total = await self.storage.page(
            group_id,
            needle=normalize_search(str(query.get("q", "") or "")),
            deleted=True,
            page=page,
            page_size=page_size,
        )
        return {
            "items": [
                {**record.to_dict(), "broken": not healthy} for record, healthy in rows
            ],
            "total": total,
            "page": page,
            "page_size": page_size,
        }

    @endpoint
    async def update_record(self) -> dict[str, Any]:
        """在线编辑备注、标签、精选标记，或修正占位作者 QQ。"""
        payload = await self._json()
        group_id = validate_numeric_id(payload.get("group_id"), "群号")
        record_id = str(payload.get("record_id") or "").strip()
        if not record_id:
            raise ApiError("记录 ID 不能为空")
        record = await self.storage.get(group_id, record_id)
        if record is None:
            raise ApiError("记录不存在或已删除", status_code=404)
        star_changed = False
        if any(k in payload for k in ("note", "tags", "starred")):
            tags = payload.get("tags")
            if tags is not None and not isinstance(tags, list):
                raise ApiError("tags 必须为字符串列表")
            old_starred = record.starred
            record = await self.storage.update_record_meta(
                group_id,
                record_id,
                note=str(payload["note"]) if "note" in payload else None,
                tags=[str(t) for t in tags] if tags is not None else None,
                starred=bool(payload["starred"]) if "starred" in payload else None,
            )
            star_changed = record.starred != old_starred
        if "author_id" in payload:
            new_uid = validate_numeric_id(payload.get("author_id"), "作者 QQ")
            new_name = str(payload.get("author_name") or "").strip()
            expected_hash = record.content_hash
            node_path = payload.get("node_path")
            if node_path is None:
                if record.type != "message" or record.author is None:
                    raise ApiError("合并转发记录需提供 node_path 才能修改节点作者")
                record.author.user_id = new_uid
                if new_name:
                    record.author.nickname = new_name
                record.author.identity_source = "dashboard_fix"
            else:
                if (
                    record.type != "forward"
                    or not isinstance(node_path, list)
                    or not 1 <= len(node_path) <= 21
                    or len(node_path) % 2 == 0
                    or any(
                        not isinstance(i, int) or isinstance(i, bool) or i < 0
                        for i in node_path
                    )
                ):
                    raise ApiError("节点路径无效")
                try:
                    node = _resolve_node_by_path(record.nodes, node_path)
                except IndexError as exc:
                    raise ApiError("目标节点不存在") from exc
                node.author.user_id = new_uid
                if new_name:
                    node.author.nickname = new_name
                node.author.identity_source = "dashboard_fix"
            record.content_hash = calculate_record_hash(record)
            record.identity_incomplete = record.has_unknown_authors()
            record = await self.storage.update_record_payload(
                group_id, record, expected_hash=expected_hash
            )
        if star_changed:
            self._emit_record("quote.starred", record, source="page")
        return {
            "record": {
                **record.to_dict(),
                "broken": not await self.storage.is_healthy(record.id),
            }
        }

    @endpoint
    async def delete(self) -> dict[str, Any]:
        payload = await self._json()
        group_id = validate_numeric_id(payload.get("group_id"), "群号")
        raw_ids = payload.get("record_ids")
        if not isinstance(raw_ids, list) or not 1 <= len(raw_ids) <= 100:
            raise ApiError("每次必须选择 1 到 100 条记录")
        ids = {str(value) for value in raw_ids}
        global_vals = self.settings.global_settings()
        hard = bool(payload.get("hard", False))
        soft = not hard and int(global_vals.get("trash_retention_days", 14)) > 0
        loaded = await self.storage.load(list(ids))
        async with self.operations.media_lock:
            deleted, orphans = await self.storage.delete_records(
                group_id,
                ids,
                deleted_by=f"dashboard:{request.username}",
                source="page",
                audit_limit=global_vals["audit_limit"],
                soft=soft,
            )
            await self.operations.delete_files(orphans)
        for rec in loaded:
            if rec.group_id == group_id:
                self._emit_record("quote.deleted", rec, source="page")
        return {"deleted": deleted, "soft": soft}

    @endpoint
    async def restore_records(self) -> dict[str, Any]:
        payload = await self._json()
        group_id = validate_numeric_id(payload.get("group_id"), "群号")
        raw_ids = payload.get("record_ids")
        if not isinstance(raw_ids, list) or not 1 <= len(raw_ids) <= 100:
            raise ApiError("每次必须选择 1 到 100 条记录")
        ids = {str(value) for value in raw_ids}
        restored, conflicts = await self.storage.restore_records(group_id, ids)
        if restored:
            for rec in await self.storage.load(list(ids)):
                if rec.group_id == group_id and rec.deleted_at is None:
                    self._emit_record("quote.restored", rec, source="page")
        return {"restored": restored, "conflicts": conflicts}

    @endpoint
    async def purge_records(self) -> dict[str, Any]:
        payload = await self._json()
        group_id = validate_numeric_id(payload.get("group_id"), "群号")
        raw_ids = payload.get("record_ids")
        if not isinstance(raw_ids, list) or not 1 <= len(raw_ids) <= 100:
            raise ApiError("每次必须选择 1 到 100 条记录")
        async with self.operations.media_lock:
            purged, orphans = await self.storage.purge_records(
                group_id,
                {str(value) for value in raw_ids},
                deleted_by=f"dashboard:{request.username}",
                source="recycle_purge",
                audit_limit=self.settings.global_settings()["audit_limit"],
            )
            await self.operations.delete_files(orphans)
        return {"purged": purged}

    @endpoint
    async def send_to_group(self) -> dict[str, Any]:
        """将指定记录主动发送回对应群聊。"""
        payload = await self._json()
        group_id = validate_numeric_id(payload.get("group_id"), "群号")
        record_id = str(payload.get("record_id") or "").strip()
        record = await self.storage.get(group_id, record_id)
        if record is None:
            raise ApiError("记录不存在或已删除", status_code=404)
        if self.context is None or self.sessions is None:
            raise ApiError("当前环境不支持主动发群")
        info = self.sessions.sessions.get(group_id)
        if not info:
            raise ApiError("尚未记录该群的机器人会话，请先在群内发言后再试")
        session = GroupSession(self.context, group_id, info)
        values = self.settings.for_group(group_id)
        ctx = OperationContext(values)
        ok = await self.operations.send_records(session, ctx, [record])
        if not ok:
            raise ApiError("发送失败，请检查 OneBot 连接与媒体完整性")
        with contextlib.suppress(StorageError):
            await self.storage.mark_sent(group_id, [record.id])
        return {"sent": True}

    @endpoint
    async def delete_node(self) -> dict[str, Any]:
        payload = await self._json()
        group_id = validate_numeric_id(payload.get("group_id"), "群号")
        record_id = str(payload.get("record_id") or "").strip()
        expected = str(payload.get("content_hash") or "").strip()
        path = payload.get("node_path")
        if not record_id or not expected:
            raise ApiError("记录 ID 或内容哈希缺失")
        if (
            not isinstance(path, list)
            or not 1 <= len(path) <= 21
            or len(path) % 2 == 0
            or any(not isinstance(i, int) or isinstance(i, bool) or i < 0 for i in path)
        ):
            raise ApiError("节点路径无效")
        record = await self.storage.get(group_id, record_id)
        if record is None or record.type != "forward":
            raise ApiError("合并转发记录不存在，请刷新页面后重试")
        if record.content_hash != expected:
            raise ApiError("记录内容已发生变化，请刷新页面后重试")
        try:
            removed = remove_forward_node(record.nodes, path)
        except IndexError as exc:
            raise ApiError(f"{exc}，请刷新页面后重试") from exc
        record.source_forward_id = None
        updated: QuoteRecord | None = None
        if record.nodes:
            record.content_hash = calculate_record_hash(record)
            record.identity_incomplete = record.has_unknown_authors()
            updated = record
        async with self.operations.media_lock:
            orphans = await self.storage.replace_record(
                updated,
                group_id=group_id,
                record_id=record_id,
                expected_hash=expected,
                deleted_by=f"dashboard:{request.username}",
                node_path=path,
                removed_nodes=removed,
                audit_limit=self.settings.global_settings()["audit_limit"],
            )
            await self.operations.delete_files(orphans)
        item = None
        if updated is not None:
            item = {
                **updated.to_dict(),
                "broken": not await self.storage.is_healthy(record_id),
            }
        return {
            "record_deleted": updated is None,
            "removed_nodes": removed,
            "record": item,
        }

    # 数据看板 ---------------------------------------------------------

    @endpoint
    async def insights(self) -> dict[str, Any]:
        group_id = validate_numeric_id(request.query.get("group_id"), "群号")
        records = await self.storage.group_records(group_id)
        data = dashboard_insights(records)
        hot = await self.storage.hot_records(group_id, limit=5)
        data["hot_records"] = [
            {
                "id": rec.id,
                "short_id": rec.id[:8],
                "send_count": rec.send_count,
                "author": rec.author.display_name if rec.author else "合并转发",
                "excerpt": rec.searchable_text()[:60],
            }
            for rec in hot
        ]
        return data

    # 审计 -------------------------------------------------------------

    @endpoint
    async def audit(self) -> dict[str, Any]:
        query = request.query
        page = max(1, query.get("page", 1, type=int))
        page_size = min(200, max(1, query.get("page_size", 50, type=int)))
        items, total, counts = await self.storage.audit_entries(
            group_id=str(query.get("group_id", "") or "").strip(),
            operator=str(query.get("operator", "") or "").strip(),
            source=str(query.get("source", "") or "").strip(),
            page=page,
            page_size=page_size,
        )
        return {
            "items": items,
            "total": total,
            "counts": counts,
            "page": page,
            "page_size": page_size,
        }

    # 配置与 Schema ----------------------------------------------------

    @endpoint
    async def get_config(self) -> dict[str, Any]:
        return self.settings.global_settings()

    @endpoint
    async def get_config_schema(self) -> dict[str, Any]:
        schema = describe_schema()
        schema["legacy_css_warnings"] = self.settings.legacy_css_warnings()
        schema["has_legacy_help"] = is_legacy_default_help(
            str(self.settings.global_view().get("help_overview_template") or "")
        )
        return schema

    @endpoint
    async def save_config(self) -> dict[str, Any]:
        return await self.commit_config(await self._json())

    async def commit_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        """串行保存：群级数据写 SQLite，全局配置写宿主；任一失败都恢复两边旧值。"""
        async with self._config_lock:
            values = self.settings.validate_update(payload)
            previous = self.settings.global_settings()
            host_before = copy.deepcopy(dict(self.config))
            await self.storage.save_group_settings(
                values["group_overrides"], values["author_aliases"]
            )
            try:
                self.config.update(SettingsService.host_values(values))
                await self._save_host_config()
            except BaseException:
                self.config.clear()
                self.config.update(host_before)
                with contextlib.suppress(Exception):
                    await self.storage.save_group_settings(
                        previous["group_overrides"], previous["author_aliases"]
                    )
                raise
            self.settings.publish(values)
            return values

    async def _save_host_config(self) -> None:
        saver = getattr(self.config, "save_config_async", None)
        task = asyncio.ensure_future(
            saver() if callable(saver) else asyncio.to_thread(self.config.save_config)
        )
        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
        task.result()
        if cancelled:
            raise asyncio.CancelledError

    @endpoint
    async def preview_aliases(self) -> dict[str, Any]:
        """保存别名前只返回受影响记录与节点数量，不泄露正文。"""
        payload = await self._json()
        candidate = SettingsService.validate_aliases(payload.get("author_aliases", {}))
        current = self.settings.global_settings()["author_aliases"]
        affected_records = affected_nodes = 0
        for group_id in sorted(set(current) | set(candidate)):
            old = MemberService.alias_map(group_id, {"author_aliases": current})
            new = MemberService.alias_map(group_id, {"author_aliases": candidate})
            for record in await self.storage.group_records(group_id):
                changed = sum(
                    old.get(name) != new.get(name) for name in _alias_targets(record)
                )
                affected_nodes += changed
                affected_records += changed > 0
        return {"affected_records": affected_records, "affected_nodes": affected_nodes}

    # 备份与服务端备份文件 ---------------------------------------------

    def _limits(self, settings: dict[str, Any]) -> dict[str, int]:
        limits = {"*": int(settings["max_records_per_group"])}
        for group_id, override in settings["group_overrides"].items():
            if "max_records_per_group" in override:
                limits[group_id] = int(override["max_records_per_group"])
        return limits

    @endpoint
    async def export(self) -> Any:
        raw_group = str(request.query.get("group_id") or "").strip()
        group_id = validate_numeric_id(raw_group, "群号") if raw_group else None
        raw_media = str(request.query.get("include_media", "1") or "1").casefold()
        include_media = raw_media not in {"0", "false", "no"}
        path = await self.backups.export(
            self.settings.global_settings(),
            group_id=group_id,
            include_media=include_media,
        )
        return file_response(path, filename=path.name, content_type="application/zip")

    @endpoint
    async def backup_files(self) -> dict[str, Any]:
        items = await asyncio.to_thread(self.backups.list_files)
        return {"items": items}

    @endpoint
    async def download_backup_file(self) -> Any:
        name = str(request.query.get("name") or "").strip()
        path = self.backups.resolve_file(name)
        return file_response(path, filename=path.name, content_type="application/zip")

    @endpoint
    async def delete_backup_file(self) -> dict[str, Any]:
        payload = await self._json()
        name = str(payload.get("name") or "").strip()
        await asyncio.to_thread(self.backups.delete_file, name)
        return {"deleted": True}

    @endpoint
    async def import_backup(self) -> dict[str, Any]:
        upload = (await request.files()).get("file")
        if not isinstance(upload, PluginUploadFile):
            raise ApiError("缺少备份文件")
        temporary: Path | None = None
        try:
            if upload.content_length and upload.content_length > MAX_UPLOAD_BYTES:
                raise ApiError("备份文件不能超过 1 GB")
            self._prune_imports()
            self.backups.backups_dir.mkdir(parents=True, exist_ok=True)
            fd, name = tempfile.mkstemp(
                dir=self.backups.backups_dir, prefix=".import-", suffix=".zip"
            )
            os.close(fd)
            temporary = Path(name)
            await upload.save(temporary)
            settings = self.settings.global_settings()
            plan = await self.backups.inspect(
                temporary, settings, self._limits(settings)
            )
            result = plan.summary()
            if plan.settings:
                result["settings"] = self.settings.validate_update(plan.settings)
            aliases = (
                result["settings"].get("author_aliases", {})
                if result["settings"]
                else {}
            )
            result["alias_count"] = sum(
                len(v) for targets in aliases.values() for v in targets.values()
            )
            if plan.missing_images:
                return result
            token = uuid.uuid4().hex
            self._pending_imports[token] = {
                "owner": request.username,
                "path": temporary,
                "expires_at": time.monotonic() + IMPORT_TOKEN_SECONDS,
            }
            temporary = None
            return {"token": token, **result}
        finally:
            await upload.close()
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    @endpoint
    async def commit_import(self) -> dict[str, Any]:
        payload = await self._json()
        pending = self._pending_imports.pop(str(payload.get("token") or ""), None)
        if (
            not pending
            or pending["owner"] != request.username
            or pending["expires_at"] < time.monotonic()
        ):
            if pending:
                Path(pending["path"]).unlink(missing_ok=True)
            raise ApiError("导入确认已失效，请重新上传")
        archive = Path(pending["path"])
        try:
            settings = self.settings.global_settings()
            async with self.operations.media_lock:
                plan = await self.backups.commit(
                    archive, settings, self._limits(settings)
                )
            result = plan.summary()
            aliases = plan.settings.get("author_aliases", {}) if plan.settings else {}
            alias_count = sum(
                len(v) for targets in aliases.values() for v in targets.values()
            )
            if payload.get("restore_settings") and plan.settings:
                try:
                    await self.commit_config(plan.settings)
                except Exception:  # noqa: BLE001 - 记录已导入，配置失败须反馈部分完成。
                    logger.exception("群典：记录已导入，配置恢复失败")
                    result["settings_restore_failed"] = True
                    result["settings_warning"] = (
                        "记录已导入，配置恢复失败，原配置仍然有效。"
                    )
                    return result
                result["aliases_skipped"] = 0
            else:
                result["aliases_skipped"] = alias_count
            return result
        finally:
            archive.unlink(missing_ok=True)

    def _prune_imports(self) -> None:
        now = time.monotonic()
        for token, pending in list(self._pending_imports.items()):
            if pending["expires_at"] < now:
                Path(pending["path"]).unlink(missing_ok=True)
                self._pending_imports.pop(token, None)

    # 媒体与预览 -------------------------------------------------------

    @endpoint
    async def media_data(self) -> dict[str, Any]:
        sha256 = str(request.query.get("sha256") or "").strip().lower()
        row = (await self.storage.media_rows([sha256])).get(sha256)
        if row is None:
            raise ApiError("图片不存在", status_code=404)
        thumb = str(request.query.get("thumb", "") or "") == "1"
        if not thumb and row["size"] > MAX_PREVIEW_BYTES:
            raise ApiError("图片过大，无法在页面中预览")
        try:
            if thumb:
                url = await asyncio.to_thread(
                    self.media.scaled_data_url,
                    sha256,
                    row["mime"],
                    THUMBNAIL_PIXELS,
                    THUMBNAIL_PIXELS,
                )
            else:
                url = await asyncio.to_thread(self.media.data_url, sha256, row["mime"])
            return {"data_url": url}
        except OSError as exc:
            raise ApiError("图片文件缺失", status_code=404) from exc

    @endpoint
    async def avatar_data(self) -> dict[str, Any]:
        user_id = validate_numeric_id(request.query.get("user_id"), "QQ 号")
        return {"data_url": await self.avatars.cached_data_url(user_id)}

    @endpoint
    async def preview(self) -> dict[str, Any]:
        payload = await self._json()
        group_id = validate_numeric_id(payload.get("group_id"), "群号")
        record = await self.storage.get(group_id, str(payload.get("record_id") or ""))
        if record is None:
            raise ApiError("记录不存在")
        values = self.settings.for_group(group_id)
        if record.type == "forward":
            nodes_count = sum(1 for _ in record.iter_nodes())
            if nodes_count > MAX_CHAT_CARD_NODES:
                raise ApiError(
                    f"该合并转发包含 {nodes_count} 条消息，超过聊天长图预览上限（{MAX_CHAT_CARD_NODES} 条）"
                )
            return {
                "images": await self._render_images(
                    self._single(self.cards.chat_card_path(record, values))
                )
            }
        return {
            "images": await self._render_images(self.cards.card_paths(record, values))
        }

    @endpoint
    async def preview_draft(self) -> dict[str, Any]:
        """用配置草稿（含未保存的修改）渲染示例群典卡片或帮助卡片。"""
        payload = await self._json()
        draft = payload.get("config")
        if not isinstance(draft, dict):
            raise ApiError("缺少配置草稿")
        try:
            values = self.settings.validate_update(draft)
        except (TypeError, ValueError) as exc:
            raise ApiError(f"草稿中有无效配置：{exc}") from exc
        if payload.get("kind") == "help":
            return {
                "images": await self._render_images(
                    self._single(
                        self.cards.help_card_path(build_help_text(values), values)
                    )
                )
            }
        sample = str(payload.get("text") or "").strip() or PREVIEW_TEXT
        if len(sample) > MAX_PREVIEW_TEXT:
            raise ApiError(f"示例文字不能超过 {MAX_PREVIEW_TEXT} 个字符")
        record = QuoteRecord(
            id="preview",
            type="message",
            group_id="0",
            author=AuthorSnapshot(nickname=str(request.username or "群友")),
            segments=[QuoteSegment(type="text", text=sample)],
            recorded_at=now_iso(),
        )
        return {
            "images": await self._render_images(self.cards.card_paths(record, values))
        }

    @staticmethod
    async def _single(render: Awaitable[str]) -> list[str]:
        return [await render]

    @staticmethod
    async def _render_images(render: Awaitable[list[str]]) -> list[str]:
        """等待渲染完成，转为 data URL 并删除临时文件。"""
        paths: list[str] = []
        try:
            try:
                paths = await render
            except Exception as exc:
                raise ApiError(f"卡片生成失败：{error_reason(exc)}") from exc
            images = []
            for path in paths:
                data = await asyncio.to_thread(Path(path).read_bytes)
                images.append(
                    f"data:image/png;base64,{base64.b64encode(data).decode()}"
                )
            return images
        finally:
            for path in paths:
                with contextlib.suppress(OSError):
                    Path(path).unlink(missing_ok=True)

    # 头像、完整性与维护诊断 -------------------------------------------

    @endpoint
    async def avatar_stats(self) -> dict[str, Any]:
        return await self.avatars.stats()

    @endpoint
    async def cleanup_avatars(self) -> dict[str, Any]:
        return await self.avatars.cleanup_unreferenced()

    @endpoint
    async def clear_avatars(self) -> dict[str, Any]:
        return await self.avatars.clear()

    @endpoint
    async def integrity_check(self) -> dict[str, Any]:
        """逐个重新计算媒体 SHA-256，刷新缺失标记。"""
        if self._integrity_lock.locked():
            raise ApiError("完整性检查正在进行")
        async with self._integrity_lock:
            rows = await self.storage.media_rows()

            def verify() -> dict[str, bool]:
                return {
                    sha: not self.media.verify(sha, row["mime"])
                    for sha, row in rows.items()
                }

            states = await asyncio.to_thread(verify)
            await self.storage.set_media_state(states, verified=True)
            summaries = await self.storage.summaries()
        return {
            "checked": len(states),
            "missing": sum(states.values()),
            "restored": sum(
                1
                for sha, missing in states.items()
                if not missing and rows[sha]["missing"]
            ),
            "broken_records": sum(item["broken"] for item in summaries),
        }

    @endpoint
    async def scan_duplicates(self) -> dict[str, Any]:
        group_id = validate_numeric_id(request.query.get("group_id"), "群号")
        pairs = await self.storage.find_near_duplicates(group_id)
        return {"items": pairs, "total": len(pairs)}

    @endpoint
    async def compress_media(self) -> dict[str, Any]:
        """预检或执行存量静态大图压缩瘦身。"""
        payload = await self._json()
        dry_run = bool(payload.get("dry_run", True))
        threshold_kb = max(
            128,
            int(
                payload.get("threshold_kb")
                or self.settings.global_view().get("compress_threshold_kb", 512)
            ),
        )
        if self._compress_lock.locked():
            raise ApiError("媒体瘦身任务正在进行")
        async with self._compress_lock:
            rows = await self.storage.media_rows()
            candidates = [
                (sha, row)
                for sha, row in rows.items()
                if not row["missing"]
                and row["mime"] in {"image/png", "image/jpeg"}
                and int(row["size"]) >= threshold_kb * 1024
            ]

            def analyze() -> tuple[list[tuple[str, str, int, bytes, str]], int]:
                planned: list[tuple[str, str, int, bytes, str]] = []
                saved = 0
                for sha, row in candidates:
                    try:
                        raw = self.media.read(sha, row["mime"])
                    except OSError:
                        continue
                    out, new_mime = compress_static_image(
                        raw, row["mime"], threshold_kb=threshold_kb
                    )
                    if len(out) < int(len(raw) * 0.9):
                        saved += len(raw) - len(out)
                        planned.append((sha, row["mime"], len(raw), out, new_mime))
                return planned, saved

            planned, est_saved = await asyncio.to_thread(analyze)
            if dry_run or not planned:
                return {
                    "dry_run": dry_run,
                    "scanned": len(candidates),
                    "compressible": len(planned),
                    "saved_bytes": est_saved,
                    "updated_records": 0,
                }
            replacements: dict[str, MediaInfo] = {}
            old_files: list[tuple[str, str]] = []
            async with self.operations.media_lock:
                for old_sha, old_mime, _, out_bytes, _ in planned:
                    info, _ = await asyncio.to_thread(self.media.write, out_bytes)
                    if info.sha256 != old_sha:
                        replacements[old_sha] = info
                        old_files.append((old_sha, old_mime))
                updated_records = await self.storage.replace_media_hashes(
                    replacements, calculate_record_hash
                )
                still_used = await self.storage.media_rows(sha for sha, _ in old_files)
                removable = [
                    (sha, mime) for sha, mime in old_files if sha not in still_used
                ]
                await self.operations.delete_files(removable)
            return {
                "dry_run": False,
                "scanned": len(candidates),
                "compressible": len(replacements),
                "saved_bytes": est_saved,
                "updated_records": updated_records,
            }

    @endpoint
    async def diagnostics(self) -> dict[str, Any]:
        """返回表情投票诊断、协议能力缓存、插件服务注册状态与旧配置提醒。"""
        reaction_stats = await self.storage.reaction_stats()
        global_vals = self.settings.global_view()
        return {
            "reaction_stats": reaction_stats,
            "reaction_events": list(self.operations.reactions.recent_events),
            "capabilities": self.capabilities.snapshot() if self.capabilities else {},
            "registered_services": self._registered_services(),
            "event_subscribers": self.events.subscriber_count() if self.events else 0,
            "llm_tool_enabled": bool(global_vals.get("llm_tool_enabled", True)),
            "service_ingest_enabled": bool(
                global_vals.get("service_ingest_enabled", False)
            ),
            "legacy_css_warnings": self.settings.legacy_css_warnings(),
        }
