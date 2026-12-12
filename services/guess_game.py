"""群典猜猜看（“谁说的？”）：每群独立状态机、匿名卡片竞猜与积分榜。"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from ..models import QuoteRecord
from ..utils.hashing import normalize_search
from .storage import QuoteStorage


@dataclass(slots=True)
class GuessSession:
    """一局进行中的群典猜猜看。"""

    group_id: str
    record: QuoteRecord
    answer_id: str
    answer_name: str
    answer_names_norm: set[str]
    started_at: float
    expires_at: float
    event: Any
    values: dict[str, Any]
    hinted: bool = False
    tried_users: set[str] = field(default_factory=set)
    timer: asyncio.Task[None] | None = None


class GuessGameService:
    """管理每群至多一局的匿名群典竞猜与积分结算。"""

    def __init__(self, storage: QuoteStorage):
        self.storage = storage
        self._sessions: dict[str, GuessSession] = {}

    def has_active(self, group_id: str) -> bool:
        session = self._sessions.get(group_id)
        if session is None:
            return False
        if session.expires_at <= time.monotonic():
            self._cancel(group_id)
            return False
        return True

    def start(
        self,
        *,
        group_id: str,
        record: QuoteRecord,
        answer_id: str,
        answer_name: str,
        candidate_names: set[str],
        timeout_seconds: int,
        event: Any,
        values: dict[str, Any],
        on_timeout: Callable[[GuessSession], Awaitable[None]],
    ) -> GuessSession:
        self._cancel(group_id)
        now = time.monotonic()
        names = {normalize_search(n) for n in candidate_names if normalize_search(n)}
        if norm := normalize_search(answer_name):
            names.add(norm)
        session = GuessSession(
            group_id=group_id,
            record=record,
            answer_id=answer_id,
            answer_name=answer_name,
            answer_names_norm=names,
            started_at=now,
            expires_at=now + timeout_seconds,
            event=event,
            values=values,
        )

        async def watchdog() -> None:
            try:
                await asyncio.sleep(timeout_seconds)
                current = self._sessions.get(group_id)
                if current is session:
                    self._sessions.pop(group_id, None)
                    await on_timeout(session)
            except asyncio.CancelledError:
                return

        session.timer = asyncio.create_task(watchdog())
        self._sessions[group_id] = session
        return session

    async def check_guess(
        self,
        group_id: str,
        guesser_id: str,
        *,
        text: str,
        targets: list[str],
    ) -> tuple[str, GuessSession | None, dict[str, int] | None]:
        """检验一次群聊发言是否命中竞猜答案。

        返回 `(状态, session, score)`：状态为 `none` / `hint` / `correct` / `wrong`。
        """
        session = self._sessions.get(group_id)
        if session is None or session.expires_at <= time.monotonic():
            self._cancel(group_id)
            return "none", None, None
        cleaned = text.strip()
        if cleaned in {"提示", "线索", "hint"} and not targets:
            if not session.hinted:
                session.hinted = True
                return "hint", session, None
            return "none", None, None
        # 只在用户 @ 了某人或发了简短候选名（≤20字）时视为作答，避免普通聊天误判。
        matched = False
        attempted = False
        if targets:
            attempted = True
            matched = session.answer_id in targets
        elif 1 <= len(cleaned) <= 20:
            norm = normalize_search(cleaned)
            if norm == session.answer_id or norm in session.answer_names_norm:
                attempted = True
                matched = True
        if not attempted:
            return "none", None, None
        if matched:
            self._cancel(group_id)
            score = await self.storage.record_guess_result(
                group_id, guesser_id, won=True
            )
            return "correct", session, score
        if guesser_id not in session.tried_users:
            session.tried_users.add(guesser_id)
            await self.storage.record_guess_result(group_id, guesser_id, won=False)
        return "wrong", session, None

    def _cancel(self, group_id: str) -> None:
        session = self._sessions.pop(group_id, None)
        if session and session.timer and not session.timer.done():
            session.timer.cancel()

    async def close(self) -> None:
        for group_id in list(self._sessions):
            session = self._sessions.pop(group_id)
            if session.timer and not session.timer.done():
                session.timer.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await session.timer
