"""按群与操作通道隔离的忙碌与冷却状态：耗时的爆典不阻塞同群入典或轻查询。"""

from __future__ import annotations

import time
from dataclasses import dataclass

PRUNE_THRESHOLD = 1024
# 操作归属通道：重发送互锁冷却，写操作仅短节流不与爆典互斥，轻读不占发送通道。
OPERATION_CHANNELS = {
    "query": "heavy_send",
    "burst": "heavy_send",
    "poke": "heavy_send",
    "guess": "heavy_send",
    "report": "heavy_send",
    "add": "write",
    "delete": "write",
    "undo": "write",
    "star": "write",
    "info": "light_read",
    "rank": "light_read",
    "help": "light_read",
    "search_list": "light_read",
}


def channel_for(operation: str) -> str:
    return OPERATION_CHANNELS.get(operation, "heavy_send")


@dataclass(slots=True)
class CooldownDecision:
    """一次触发进入门闩后的判定结果。"""

    accepted: bool
    should_notify: bool = False


@dataclass(slots=True)
class _ChannelState:
    busy: bool = False
    deadline: float = 0.0
    notified: bool = False


class GroupCooldown:
    """按 (群号, 通道) 隔离的互斥与冷却门闩；方法内无 await，事件循环上天然串行。"""

    def __init__(self) -> None:
        self._slots: dict[tuple[str, str], _ChannelState] = {}
        self._notices: dict[tuple[str, str], float] = {}

    def _prune(self, now: float) -> None:
        if len(self._slots) > PRUNE_THRESHOLD:
            self._slots = {
                key: state
                for key, state in self._slots.items()
                if state.busy or state.deadline > now
            }
        if len(self._notices) > PRUNE_THRESHOLD:
            self._notices = {
                key: deadline
                for key, deadline in self._notices.items()
                if deadline > now
            }

    async def try_enter(
        self,
        group_id: str,
        *,
        quiet: bool = False,
        channel: str = "heavy_send",
    ) -> CooldownDecision:
        """尝试进入指定通道；写与轻读通道不阻塞重发送通道，冷却中每通道仅通知一次。"""
        now = time.monotonic()
        self._prune(now)
        key = (group_id, channel)
        state = self._slots.setdefault(key, _ChannelState())
        if not state.busy and now >= state.deadline:
            # 写通道与轻读通道允许并发进入（媒体写入由 media_lock 保护），只对重发送保持单槽互斥。
            if channel == "heavy_send":
                state.busy = True
            state.notified = False
            return CooldownDecision(accepted=True)
        if quiet:
            return CooldownDecision(accepted=False)
        should_notify = not state.notified
        state.notified = True
        return CooldownDecision(accepted=False, should_notify=should_notify)

    async def leave(
        self,
        group_id: str,
        cooldown_ms: int,
        *,
        sent_message: bool,
        channel: str = "heavy_send",
    ) -> None:
        """结束操作；写与轻读通道不施加重发送的长冷却。"""
        key = (group_id, channel)
        effective_ms = cooldown_ms if channel == "heavy_send" else min(cooldown_ms, 300)
        if sent_message and effective_ms > 0:
            state = self._slots.setdefault(key, _ChannelState())
            state.busy = False
            state.deadline = time.monotonic() + effective_ms / 1000
        else:
            state = self._slots.get(key)
            if state is not None:
                state.busy = False
                if state.deadline <= time.monotonic():
                    self._slots.pop(key, None)

    def allow_notice(self, group_id: str, user_id: str, cooldown_ms: int) -> bool:
        """限制权限提示的频率：无权限的用户不占用群冷却，也不能借此刷屏。"""
        now = time.monotonic()
        self._prune(now)
        key = (group_id, user_id)
        if self._notices.get(key, 0.0) > now:
            return False
        if cooldown_ms > 0:
            self._notices[key] = now + cooldown_ms / 1000
        return True
