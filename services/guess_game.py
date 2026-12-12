"""群典猜猜看（“谁说的？”）：每群独立状态机、出题消息追踪、匿名卡片竞猜与积分榜。"""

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

ENDED_PROMPT_TTL_SECONDS = 120.0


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
    prompt_message_id: str | None = None
    hinted: bool = False
    tried_users: set[str] = field(default_factory=set)
    timer: asyncio.Task[None] | None = None


class GuessGameService:
    """管理每群至多一局的匿名群典竞猜、出题消息引用识别与积分结算。"""

    def __init__(self, storage: QuoteStorage):
        self.storage = storage
        self._sessions: dict[str, GuessSession] = {}
        # (group_id, prompt_message_id) -> (expires_at, answer_name)
        self._ended_prompts: dict[tuple[str, str], tuple[float, str]] = {}
        # 兜底记录：当发送接口未返回 message_id 时，按群记住最近 120 秒内结束的答案。
        self._last_ended: dict[str, tuple[float, str]] = {}

    def _prune_ended(self) -> None:
        now = time.monotonic()
        for key, (exp, _) in list(self._ended_prompts.items()):
            if exp <= now:
                self._ended_prompts.pop(key, None)
        for gid, (exp, _) in list(self._last_ended.items()):
            if exp <= now:
                self._last_ended.pop(gid, None)

    def _remember_ended(self, session: GuessSession | None) -> None:
        if session is None:
            return
        exp = time.monotonic() + ENDED_PROMPT_TTL_SECONDS
        self._last_ended[session.group_id] = (exp, session.answer_name)
        if session.prompt_message_id:
            self._ended_prompts[(session.group_id, session.prompt_message_id)] = (
                exp,
                session.answer_name,
            )

    def recent_ended_answer(self, group_id: str) -> str | None:
        """若该群在最近 120 秒内刚结束过一局猜猜看，返回该局答案名。"""
        self._prune_ended()
        item = self._last_ended.get(group_id)
        return item[1] if item is not None else None

    def has_active(self, group_id: str) -> bool:
        session = self._sessions.get(group_id)
        if session is None:
            return False
        if session.expires_at <= time.monotonic():
            self._cancel(group_id)
            return False
        return True

    def prompt_reply_state(
        self, group_id: str, reply_id: str | None
    ) -> tuple[str, str | None]:
        """判断引用的消息是否为当前局或刚结束局的出题消息。

        返回 `(状态, 结束局答案名)`：状态为 `active` / `ended` / ``。
        """
        rid = str(reply_id or "").strip()
        if not rid:
            return "", None
        session = self._sessions.get(group_id)
        if (
            session is not None
            and session.expires_at > time.monotonic()
            and session.prompt_message_id
            and session.prompt_message_id == rid
        ):
            return "active", None
        self._prune_ended()
        ended = self._ended_prompts.get((group_id, rid))
        if ended is not None:
            return "ended", ended[1]
        return "", None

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
        prompt_message_id: str | None = None,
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
            prompt_message_id=str(prompt_message_id) if prompt_message_id else None,
        )

        async def watchdog() -> None:
            try:
                await asyncio.sleep(timeout_seconds)
                current = self._sessions.get(group_id)
                if current is session:
                    self._sessions.pop(group_id, None)
                    self._remember_ended(session)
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
        replied_prompt: bool = False,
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
            return "none", session, None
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
            elif replied_prompt:
                # 明确引用出题消息回复文字时，未命中也视为一次作答，避免穿透触发 LLM。
                attempted = True
                matched = False
        elif replied_prompt and cleaned:
            attempted = True
            matched = False
        if not attempted:
            return "none", session if replied_prompt else None, None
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
        self._remember_ended(session)
        if session and session.timer and not session.timer.done():
            session.timer.cancel()

    async def close(self) -> None:
        for group_id in list(self._sessions):
            session = self._sessions.pop(group_id)
            if session.timer and not session.timer.done():
                session.timer.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await session.timer
        self._ended_prompts.clear()
        self._last_ended.clear()
