"""表情回应投票：持久化落库计数，支持唯一人数与事件 count 双模式，并保留近期诊断日志。"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable
from typing import Any

from ..utils.timefmt import now_iso
from .storage import QuoteStorage

VOTE_TTL_SECONDS = 3 * 86400
DIAGNOSTIC_LOG_LIMIT = 20


class ReactionTracker:
    """持久化表情投票追踪器（SQLite 落盘，重启/热重载不丢票）。"""

    def __init__(self, storage: QuoteStorage):
        self.storage = storage
        self.recent_events: deque[dict[str, Any]] = deque(maxlen=DIAGNOSTIC_LOG_LIMIT)

    def note_event(
        self,
        *,
        group_id: str,
        message_id: str,
        user_id: str,
        emojis: Iterable[str],
        added: bool,
        event_count: int,
        outcome: str,
    ) -> None:
        self.recent_events.appendleft(
            {
                "at": now_iso(),
                "group_id": group_id,
                "message_id": message_id,
                "user_id": user_id,
                "emojis": sorted(set(emojis)),
                "added": added,
                "event_count": event_count,
                "outcome": outcome,
            }
        )

    async def apply(
        self,
        group_id: str,
        message_id: str,
        user_id: str,
        emoji_ids: Iterable[str],
        *,
        added: bool,
        threshold: int,
        event_count: int = 0,
        count_mode: str = "unique_voters",
    ) -> int | None:
        """登记一次表情回应；首次达到阈值时返回有效票数，否则返回 None。"""
        return await self.storage.apply_reaction_vote(
            group_id,
            message_id,
            user_id,
            emoji_ids,
            added=added,
            threshold=threshold,
            event_count=event_count,
            count_mode=count_mode,
            ttl_seconds=VOTE_TTL_SECONDS,
        )

    async def prune(self) -> int:
        return await self.storage.prune_reactions(VOTE_TTL_SECONDS)

    async def diagnostics(self) -> dict[str, Any]:
        stats = await self.storage.reaction_stats()
        return {**stats, "recent_events": list(self.recent_events)}
