"""整群统计：参与排行、收录排行、个人统计、月度典报与管理页看板聚合。"""

from __future__ import annotations

import html
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from ..models import QuoteRecord
from ..utils.timefmt import local_time


@dataclass(slots=True)
class UserStats:
    """一名成员在当前群的统计；合并转发整体计为一条。"""

    total: int = 0
    messages: int = 0
    forwards: int = 0
    with_images: int = 0
    starred: int = 0
    earliest: str | None = None
    latest: str | None = None


@dataclass(slots=True)
class Insights:
    total: int = 0
    messages: int = 0
    forwards: int = 0
    with_images: int = 0
    starred: int = 0
    total_sends: int = 0
    users: dict[str, UserStats] = field(default_factory=dict)
    recorders: Counter[str] = field(default_factory=Counter)
    names: dict[str, str] = field(default_factory=dict)
    by_month: Counter[str] = field(default_factory=Counter)
    by_hour: Counter[int] = field(default_factory=Counter)
    tags: Counter[str] = field(default_factory=Counter)

    def ranking(self) -> list[tuple[str, int]]:
        """按参与条数从多到少；并列时按 QQ 排序，结果稳定。"""
        return sorted(
            ((user_id, stats.total) for user_id, stats in self.users.items()),
            key=lambda item: (-item[1], item[0]),
        )

    def rank_of(self, user_id: str) -> int | None:
        for index, (candidate, _) in enumerate(self.ranking(), start=1):
            if candidate == user_id:
                return index
        return None


def _participants(record: QuoteRecord) -> set[str]:
    if record.type == "message":
        return (
            {record.author.user_id}
            if record.author and record.author.user_id
            else set()
        )
    return {node.author.user_id for node in record.iter_nodes() if node.author.user_id}


def compute(records: list[QuoteRecord]) -> Insights:
    result = Insights(total=len(records))
    for record in records:
        if record.type == "message":
            result.messages += 1
        else:
            result.forwards += 1
        has_media = bool(record.media_hashes())
        if has_media:
            result.with_images += 1
        if record.starred:
            result.starred += 1
        result.total_sends += record.send_count
        for tag in record.tags:
            result.tags[tag] += 1
        if record.recorded_at:
            ym = local_time(record.recorded_at, "%Y-%m")
            if ym:
                result.by_month[ym] += 1
            hr = local_time(record.recorded_at, "%H")
            if hr and hr.isdigit():
                result.by_hour[int(hr)] += 1
        for author in record.iter_authors():
            if author.user_id and author.nickname:
                result.names[author.user_id] = author.nickname
        for user_id in _participants(record):
            stats = result.users.setdefault(user_id, UserStats())
            stats.total += 1
            if record.type == "message":
                stats.messages += 1
            else:
                stats.forwards += 1
            if has_media:
                stats.with_images += 1
            if record.starred:
                stats.starred += 1
            if record.recorded_at:
                if not stats.earliest or record.recorded_at < stats.earliest:
                    stats.earliest = record.recorded_at
                if not stats.latest or record.recorded_at > stats.latest:
                    stats.latest = record.recorded_at
        if record.recorded_by.user_id:
            result.recorders[record.recorded_by.user_id] += 1
    return result


def ranking_text(insights: Insights, names: dict[str, str], *, limit: int) -> str:
    """排行榜文本；names 为 QQ → 当前显示名。"""

    def name(user_id: str) -> str:
        return names.get(user_id) or insights.names.get(user_id) or user_id

    lines = [f"群典排行（共 {insights.total} 条）"]
    lines += [
        f"{index}. {name(user_id)}：{count} 条"
        for index, (user_id, count) in enumerate(insights.ranking()[:limit], start=1)
    ]
    recorders = sorted(insights.recorders.items(), key=lambda item: (-item[1], item[0]))
    if recorders:
        lines.append("最勤快的收录者")
        lines += [
            f"{index}. {name(user_id)}：{count} 条"
            for index, (user_id, count) in enumerate(recorders[:3], start=1)
        ]
    return "\n".join(lines)


def user_text(insights: Insights, user_id: str, display_name: str) -> str | None:
    """个人统计文本；该成员既没有记录也没有收录过时返回 None。"""
    stats = insights.users.get(user_id)
    recorded = insights.recorders.get(user_id, 0)
    if stats is None and not recorded:
        return None
    current: Any = stats or UserStats()
    lines = [f"{display_name} 的群典统计"]
    rank = insights.rank_of(user_id)
    lines.append(
        f"参与记录：{current.total} 条"
        + (f"（第 {rank} 名 / 共 {len(insights.users)} 人）" if rank else "")
    )
    lines += [
        f"普通金句：{current.messages}",
        f"合并转发：{current.forwards}",
        f"含图片记录：{current.with_images}",
        f"典中典精选：{current.starred}",
        f"最早收录：{local_time(current.earliest) or '无'}",
        f"最近收录：{local_time(current.latest) or '无'}",
        f"收录过的群典：{recorded} 条",
    ]
    return "\n".join(lines)


def build_report_data(
    records: list[QuoteRecord],
    names: dict[str, str],
    *,
    month: str,
    target_user: str | None = None,
    target_name: str = "",
) -> dict[str, Any]:
    """构造月度典报卡片模板数据。"""
    filtered = [
        r
        for r in records
        if (local_time(r.recorded_at, "%Y-%m") or "") == month
        and (target_user is None or r.involves_user(target_user))
    ]
    ins = compute(filtered)

    def name_of(uid: str) -> str:
        return html.escape(names.get(uid) or ins.names.get(uid) or uid)

    max_h = max(ins.by_hour.values(), default=1)
    peak_hour = (
        max(ins.by_hour.items(), key=lambda x: (x[1], -x[0]))[0] if ins.by_hour else 21
    )
    hours = [
        {
            "hour": h,
            "count": ins.by_hour.get(h, 0),
            "pct": max(6, round(ins.by_hour.get(h, 0) * 100 / max_h))
            if ins.by_hour.get(h, 0)
            else 4,
            "peak": h == peak_hour and ins.by_hour.get(h, 0) > 0,
        }
        for h in range(24)
    ]
    longest_rec: QuoteRecord | None = None
    longest_txt = ""
    for rec in filtered:
        if rec.type == "message":
            txt = rec.searchable_text().strip()
            if len(txt) > len(longest_txt):
                longest_txt = txt
                longest_rec = rec
    longest = None
    if longest_rec and len(longest_txt) >= 12:
        snippet = longest_txt if len(longest_txt) <= 180 else longest_txt[:180] + "…"
        longest = {
            "length": len(longest_txt),
            "text": html.escape(snippet),
            "author": html.escape(
                longest_rec.author.display_name if longest_rec.author else "未知用户"
            ),
        }
    title = (
        f"{html.escape(target_name)} 的 {month} 典报"
        if target_user
        else f"{month} 群典月报"
    )
    return {
        "title": title,
        "subtitle": f"统计范围：{month}｜共收录 {ins.total} 条名场面",
        "total": ins.total,
        "messages": ins.messages,
        "forwards": ins.forwards,
        "with_images": ins.with_images,
        "starred": ins.starred,
        "top_authors": [
            {"name": name_of(uid), "count": cnt} for uid, cnt in ins.ranking()[:5]
        ],
        "top_recorders": [
            {"name": name_of(uid), "count": cnt}
            for uid, cnt in sorted(ins.recorders.items(), key=lambda x: (-x[1], x[0]))[
                :5
            ]
        ],
        "hours": hours,
        "peak_hour": f"{peak_hour:02d}",
        "longest": longest,
    }


def dashboard_insights(records: list[QuoteRecord]) -> dict[str, Any]:
    """为管理页看板生成纯 JSON 聚合数据。"""
    ins = compute(records)
    now_ym = datetime.now().astimezone().strftime("%Y-%m")
    months = sorted(ins.by_month.items())[-12:]
    return {
        "total": ins.total,
        "messages": ins.messages,
        "forwards": ins.forwards,
        "with_images": ins.with_images,
        "starred": ins.starred,
        "total_sends": ins.total_sends,
        "this_month": ins.by_month.get(now_ym, 0),
        "months": [{"month": m, "count": c} for m, c in months],
        "hours": [{"hour": h, "count": ins.by_hour.get(h, 0)} for h in range(24)],
        "top_authors": [
            {
                "user_id": uid,
                "name": ins.names.get(uid) or uid,
                "count": cnt,
            }
            for uid, cnt in ins.ranking()[:10]
        ],
        "top_recorders": [
            {
                "user_id": uid,
                "name": ins.names.get(uid) or uid,
                "count": cnt,
            }
            for uid, cnt in sorted(ins.recorders.items(), key=lambda x: (-x[1], x[0]))[
                :5
            ]
        ],
        "tags": [{"tag": t, "count": c} for t, c in ins.tags.most_common(20)],
    }
