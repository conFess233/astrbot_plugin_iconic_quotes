"""群成员信息缓存、昵称解析与历史作者身份纠正。

拉取群成员列表时顺手回填单人资料与群角色缓存，避免随后再逐人调用 OneBot 接口；
区分已知占位 UIN（如 NapCat 1094950020）与已退群/跨群的真实 QQ，不再误抹真实作者 ID。
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import time
from collections import OrderedDict
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from astrbot.api import logger

from ..models import AuthorSnapshot, QuoteRecord
from ..utils.hashing import normalize_search
from ..utils.timefmt import error_reason
from .onebot import call_action, member_name

PROFILE_TTL = 300.0
ROLE_TTL = 60.0
CACHE_LIMIT = 4096
# NTQQ / NapCat 合并转发中常见的匿名或缺失占位 UIN，不能当作真实成员 QQ。
PLACEHOLDER_UINS = frozenset({"0", "1094950020", "80000000"})


class RoleLookupError(RuntimeError):
    """OneBot 无法可靠返回群角色。"""


@dataclass(slots=True)
class MemberProfile:
    name: str | None
    is_bot: bool | None


@dataclass(slots=True)
class Directory:
    """群成员列表派生的索引：唯一昵称 → QQ、成员 QQ 集合、QQ → 规范化名称与展示名。"""

    unique_names: dict[str, str]
    member_ids: set[str]
    names_by_id: dict[str, set[str]]
    display_by_id: dict[str, str]


@dataclass(slots=True)
class IdentityResolution:
    """一次查询得到的副本、身份缺失数和成员列表可用状态。"""

    records: list[QuoteRecord]
    incomplete_count: int
    member_lookup_failed: bool


class _TTLCache:
    def __init__(self, ttl: float, limit: int = CACHE_LIMIT):
        self.ttl = ttl
        self.limit = limit
        self._items: OrderedDict[Any, tuple[float, Any]] = OrderedDict()

    def get(self, key: Any) -> tuple[bool, Any]:
        item = self._items.get(key)
        if item is None or item[0] <= time.monotonic():
            self._items.pop(key, None)
            return False, None
        self._items.move_to_end(key)
        return True, item[1]

    def put(self, key: Any, value: Any) -> None:
        self._items[key] = (time.monotonic() + self.ttl, value)
        self._items.move_to_end(key)
        while len(self._items) > self.limit:
            self._items.popitem(last=False)

    def clear(self) -> None:
        self._items.clear()


class MemberService:
    """群成员资料、角色与作者身份纠正。"""

    def __init__(self) -> None:
        self._profiles = _TTLCache(PROFILE_TTL)
        self._roles = _TTLCache(ROLE_TTL)
        self._directories = _TTLCache(PROFILE_TTL, limit=256)

    def clear(self) -> None:
        self._profiles.clear()
        self._roles.clear()
        self._directories.clear()

    async def profile(self, event: Any, group_id: str, user_id: str) -> MemberProfile:
        """群名片优先的显示名与是否机器人；失败时返回空资料并短期缓存。"""
        if not user_id or user_id in PLACEHOLDER_UINS:
            return MemberProfile(None, None)
        key = (group_id, user_id)
        hit, cached = self._profiles.get(key)
        if hit:
            return cached
        profile = MemberProfile(None, None)
        try:
            payload = await call_action(
                event,
                "get_group_member_info",
                group_id=int(group_id),
                user_id=int(user_id),
                no_cache=False,
            )
            if isinstance(payload, dict):
                is_bot = None
                if "is_robot" in payload or "is_bot" in payload:
                    is_bot = bool(payload.get("is_robot") or payload.get("is_bot"))
                profile = MemberProfile(member_name(payload), is_bot)
                role = str(payload.get("role") or "")
                if role in {"owner", "admin", "member"}:
                    self._roles.put(key, role)
        except Exception as exc:  # noqa: BLE001 - OneBot 群成员接口异常类型不统一。
            logger.debug(
                "群典：读取群成员信息失败；群=%s，用户=%s，原因=%s",
                group_id,
                user_id,
                error_reason(exc),
            )
        self._profiles.put(key, profile)
        return profile

    async def role(self, event: Any) -> str:
        """当前发送者的群角色；优先读事件原始 sender.role，缺失时查接口。"""
        group_id = str(event.get_group_id())
        user_id = str(event.get_sender_id())
        key = (group_id, user_id)
        hit, cached = self._roles.get(key)
        if hit:
            return cached
        raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
        sender = raw.get("sender") if isinstance(raw, dict) else None
        raw_role = str(sender.get("role") or "") if isinstance(sender, dict) else ""
        if raw_role in {"owner", "admin", "member"}:
            self._roles.put(key, raw_role)
            return raw_role
        result = await call_action(
            event,
            "get_group_member_info",
            group_id=int(group_id),
            user_id=int(user_id),
            no_cache=True,
        )
        role = str(result.get("role") or "") if isinstance(result, dict) else ""
        if role not in {"owner", "admin", "member"}:
            raise RoleLookupError("暂时无法验证群权限")
        self._roles.put(key, role)
        return role

    async def directory(self, event: Any, group_id: str) -> Directory:
        """完整成员列表索引，顺手回填单人资料与角色缓存；失败时抛出异常。"""
        hit, cached = self._directories.get(group_id)
        if hit:
            return cached
        payload = await call_action(
            event, "get_group_member_list", group_id=int(group_id), no_cache=False
        )
        members = (
            [item for item in payload if isinstance(item, dict)]
            if isinstance(payload, list)
            else []
        )
        if not members:
            raise RuntimeError("群成员列表为空")
        owners: dict[str, set[str]] = {}
        names_by_id: dict[str, set[str]] = {}
        display_by_id: dict[str, str] = {}
        for member in members:
            user_id = str(member.get("user_id") or member.get("uin") or "").strip()
            if not user_id:
                continue
            names_by_id.setdefault(user_id, set())
            shown = member_name(member)
            if shown:
                display_by_id[user_id] = shown
            is_bot = None
            if "is_robot" in member or "is_bot" in member:
                is_bot = bool(member.get("is_robot") or member.get("is_bot"))
            self._profiles.put((group_id, user_id), MemberProfile(shown, is_bot))
            role = str(member.get("role") or "")
            if role in {"owner", "admin", "member"}:
                self._roles.put((group_id, user_id), role)
            for name in (member.get("card"), member.get("nickname")):
                normalized = normalize_search(str(name or "").strip())
                if normalized:
                    owners.setdefault(normalized, set()).add(user_id)
                    names_by_id[user_id].add(normalized)
        directory = Directory(
            unique_names={
                name: next(iter(ids)) for name, ids in owners.items() if len(ids) == 1
            },
            member_ids=set(names_by_id),
            names_by_id=names_by_id,
            display_by_id=display_by_id,
        )
        self._directories.put(group_id, directory)
        return directory

    async def refresh_names(
        self, event: Any, group_id: str, records: Iterable[QuoteRecord]
    ) -> None:
        """发送前按 QQ 刷新为当前群名片；优先复用目录缓存，其余并发兜底。"""
        by_id: dict[str, list[AuthorSnapshot]] = {}
        for record in records:
            for author in record.iter_authors():
                if author.user_id and author.user_id not in PLACEHOLDER_UINS:
                    by_id.setdefault(author.user_id, []).append(author)
        if not by_id:
            return
        # 多人刷新前先拉一次目录填充缓存，免去 N 次逐人 RPC。
        if len(by_id) > 1:
            with contextlib.suppress(Exception):
                await self.directory(event, group_id)
        sem = asyncio.Semaphore(8)

        async def fetch(uid: str) -> tuple[str, str | None]:
            async with sem:
                return uid, (await self.profile(event, group_id, uid)).name

        pairs = await asyncio.gather(*(fetch(uid) for uid in by_id))
        for user_id, name in pairs:
            if name:
                for snapshot in by_id[user_id]:
                    snapshot.nickname = name

    async def find_by_name(
        self,
        event: Any,
        group_id: str,
        query_name: str,
        settings: dict[str, Any],
    ) -> list[tuple[str, str]]:
        """按 QQ、手工别名、当前群名片/昵称精确或模糊查找成员，返回 [(user_id, display_name)]。"""
        needle = normalize_search(query_name)
        if not needle:
            return []
        if needle.isdigit() and needle not in PLACEHOLDER_UINS:
            prof = await self.profile(event, group_id, needle)
            return [(needle, prof.name or needle)]
        manual = self.alias_map(group_id, settings)
        if needle in manual:
            uid = manual[needle]
            prof = await self.profile(event, group_id, uid)
            return [(uid, prof.name or query_name)]
        directory: Directory | None = None
        with contextlib.suppress(Exception):
            directory = await self.directory(event, group_id)
        exact: dict[str, str] = {}
        partial: dict[str, str] = {}
        for alias, uid in manual.items():
            if needle in alias:
                partial[uid] = (
                    directory.display_by_id.get(uid) if directory else None
                ) or uid
        if directory is not None:
            for uid, names in directory.names_by_id.items():
                shown = directory.display_by_id.get(uid) or uid
                if needle in names:
                    exact[uid] = shown
                elif any(needle in name for name in names):
                    partial[uid] = shown
        if exact:
            return sorted(exact.items())
        return sorted(partial.items())

    async def candidate_names(
        self, event: Any, group_id: str, user_id: str, settings: dict[str, Any]
    ) -> set[str]:
        """可能被纠正为该用户的规范化昵称：手工别名与当前群名片/昵称。"""
        names = {
            alias
            for alias, target in self.alias_map(group_id, settings).items()
            if target == user_id
        }
        try:
            names.update(
                (await self.directory(event, group_id)).names_by_id.get(user_id, set())
            )
        except Exception as exc:  # noqa: BLE001 - 成员列表不可用时只按存档 QQ 与别名查询。
            logger.debug("群典：读取群成员列表失败，原因=%s", error_reason(exc))
        return names

    async def resolve_records(
        self,
        event: Any,
        group_id: str,
        records: Iterable[QuoteRecord],
        settings: dict[str, Any],
    ) -> IdentityResolution:
        """按手工别名、有效 QQ、唯一昵称的顺序纠正转发节点与回复作者。"""
        resolved = copy.deepcopy(list(records))
        manual = self.alias_map(group_id, settings)
        directory: Directory | None = None
        lookup_failed = False
        try:
            directory = await self.directory(event, group_id)
        except Exception:  # noqa: BLE001 - OneBot 实现的异常类型不统一。
            lookup_failed = True
        incomplete = 0
        for record in resolved:
            record_incomplete = 0
            for node in record.iter_nodes():
                self._resolve_author(node.author, manual, directory)
                record_incomplete += node.author.user_id is None
            for reply in record.iter_replies():
                self._resolve_author(reply.author, manual, directory)
                record_incomplete += reply.author.user_id is None
            record.identity_incomplete = record_incomplete > 0
            incomplete += record_incomplete
        return IdentityResolution(resolved, incomplete, lookup_failed)

    async def resolve_in_place(
        self,
        event: Any,
        group_id: str,
        records: list[QuoteRecord],
        settings: dict[str, Any],
    ) -> None:
        """整群统计用：直接纠正刚从数据库读出的副本，在线程中执行以免阻塞事件循环。"""
        manual = self.alias_map(group_id, settings)
        directory: Directory | None = None
        with contextlib.suppress(Exception):  # OneBot 实现的异常类型不统一。
            directory = await self.directory(event, group_id)

        def run() -> None:
            for record in records:
                for node in record.iter_nodes():
                    self._resolve_author(node.author, manual, directory)
                for reply in record.iter_replies():
                    self._resolve_author(reply.author, manual, directory)

        await asyncio.to_thread(run)

    @staticmethod
    def _resolve_author(
        author: AuthorSnapshot,
        manual: dict[str, str],
        directory: Directory | None,
    ) -> None:
        normalized = normalize_search(author.nickname)
        unique_names = directory.unique_names if directory else {}
        # 手工别名可覆盖旧数据或占位号；普通消息作者不会经过此方法。
        if normalized in manual:
            author.user_id = manual[normalized]
            author.identity_source = "manual_alias"
            return
        # 已知占位号一律视为未确认身份，先尝试唯一昵称纠正。
        is_placeholder = not author.user_id or author.user_id in PLACEHOLDER_UINS
        if not is_placeholder:
            # 保留已退群或跨群成员的真实 QQ，不再因不在当前群名单而暴力清空。
            return
        if normalized in unique_names:
            author.user_id = unique_names[normalized]
            author.identity_source = "unique_nickname"
            return
        if author.user_id in PLACEHOLDER_UINS:
            author.raw_user_id = author.raw_user_id or author.user_id
            author.user_id = None
        author.identity_source = "unknown"

    @staticmethod
    def alias_map(group_id: str, settings: dict[str, Any]) -> dict[str, str]:
        """群内“规范化别名 → QQ”。"""
        groups = settings.get("author_aliases")
        group = groups.get(str(group_id), {}) if isinstance(groups, dict) else {}
        return {
            normalize_search(alias): str(user_id)
            for user_id, aliases in group.items()
            for alias in aliases
        }
