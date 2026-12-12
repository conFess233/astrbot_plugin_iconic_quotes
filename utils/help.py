"""帮助关键词匹配、默认文案管理与模板渲染。"""

from __future__ import annotations

import html
import re
from typing import Any

DEFAULT_HELP_OVERVIEW = (
    "群典帮助\n"
    "添加：引用消息发 /添加群典（支持 +N/-N 连录与 #标签）；关键词：{add_keywords}\n"
    "查询：/群典、/群典 <关键词>、/群典 搜 <词>、/群典 #ID、/群典 #标签、/群典 最新、/群典 热门、/群典 精选、/群典 @某人、/群典 @甲 @乙；关键词：{query_keywords}\n"
    "爆典：/爆典 @某人 [页码]（也支持昵称）；关键词：{burst_keywords}\n"
    "互动：/群典 猜猜（谁说的）、/群典 月报、引用回执回复“撤回”或“精选”\n"
    "统计：/群典 info、/群典 info @某人、/群典 排行\n"
    "删除：/删除群典 <关键词或 #记录ID>，预览后发送 /确认删除\n"
    "帮助：/群典 help"
)

# 1.x / 2.0 / 2.1 的已知旧版默认总帮助文案：升级时若未修改过则自动切换为最新默认。
LEGACY_HELP_OVERVIEWS = frozenset(
    {
        (
            "群典帮助\n"
            "添加：引用消息或携带合并转发后发送 /添加群典；关键词：{add_keywords}\n"
            "查询：/群典、/群典 @某人、/群典 @某人 <关键词>；关键词：{query_keywords}\n"
            "爆典：/爆典 @某人 [页码]；关键词：{burst_keywords}\n"
            "统计：/群典 info\n"
            "删除：/删除群典 <关键词>，随后发送 /确认删除\n"
            "帮助：/群典 help"
        ),
        (
            "群典帮助\n"
            "添加：引用消息或携带合并转发后发送 /添加群典；关键词：{add_keywords}\n"
            "查询：/群典、/群典 <关键词>、/群典 #记录ID、/群典 @某人、/群典 @某人 <关键词>；"
            "关键词：{query_keywords}\n"
            "爆典：/爆典 @某人 [页码]；关键词：{burst_keywords}\n"
            "统计：/群典 info、/群典 info @某人、/群典 排行\n"
            "删除：/删除群典 <关键词或 #记录ID>，随后发送 /确认删除\n"
            "帮助：/群典 help"
        ),
    }
)


def is_legacy_default_help(value: str | None) -> bool:
    """判断总帮助模板是否为未改动过的旧版默认文本。"""
    return str(value or "").strip() in LEGACY_HELP_OVERVIEWS


def is_help_keyword(value: str | None, keywords: list[str]) -> bool:
    """按忽略大小写的完整值匹配帮助子关键词。"""
    candidate = str(value or "").strip().casefold()
    return bool(candidate) and candidate in {
        str(keyword).strip().casefold() for keyword in keywords
    }


def render_help_template(template: str, values: dict[str, Any]) -> str:
    """渲染帮助占位符，并移除已关闭关键词对应的提示片段。"""
    rendered = str(template or "").strip()
    keyword_fields = (
        ("add_keywords", "add_keyword_enabled"),
        ("query_keywords", "query_keyword_enabled"),
        ("burst_keywords", "burst_keyword_enabled"),
    )
    for field, enabled_key in keyword_fields:
        if values[enabled_key]:
            continue
        token = "{" + field + "}"
        for phrase in (
            f"；关键词：{token}",
            f";关键词：{token}",
            f"；关键词: {token}",
            f"; keywords: {token}",
            f"关键词：{token}",
            token,
        ):
            rendered = rendered.replace(phrase, "")
    context = {
        "add_keywords": "、".join(values["add_keywords"]),
        "query_keywords": "、".join(values["query_keywords"]),
        "burst_keywords": "、".join(values["burst_keywords"]),
        "burst_page_size": values["burst_page_size"],
        "max_query_keyword_chars": values["max_query_keyword_chars"],
    }
    return "\n".join(
        line.rstrip("；;，, ")
        for line in rendered.format_map(context).splitlines()
        if line.strip()
    ).strip()


def operation_usage(values: dict[str, Any], operation: str) -> str:
    """读取并渲染指定操作的帮助模板。"""
    return render_help_template(values.get(f"help_{operation}_template", ""), values)


HELP_FOOTER = "支持 @成员 群典、群典 @成员 或 群典 @甲 @乙；关键词末尾可带标点，也可引用机器人回执回复“撤回”或“精选”。"
HELP_SECTIONS = (
    ("add", "添加"),
    ("query", "查询"),
    ("burst", "爆典"),
    ("info", "统计"),
    ("delete", "删除"),
    ("help", "帮助"),
)


def build_help_text(values: dict[str, Any]) -> str:
    """当前配置下的完整帮助：总模板留空时使用内置最新默认文案，末尾附调用说明。"""
    raw_overview = str(values.get("help_overview_template") or "").strip()
    if raw_overview:
        overview = render_help_template(raw_overview, values)
    else:
        overview = render_help_template(DEFAULT_HELP_OVERVIEW, values)
    return f"{overview}\n{HELP_FOOTER}"


# 指令本身及紧随的子命令（如 /群典 info、/群典 搜）。
_COMMAND = re.compile(r"/[^\s，、；;,。<>&]+(?: [A-Za-z\u4e00-\u9fff]+)?")
_ARGUMENT = re.compile(r"&lt;[^&]*?&gt;|\[[^\]]+\]")
_KEYWORDS = re.compile(r"[；;]?\s*关键词[：:]\s*")


def help_card_data(overview: str) -> dict[str, Any]:
    """把渲染后的帮助文本拆成卡片数据：标题、按操作分行的用法与补充说明。"""
    lines = [line.strip() for line in overview.splitlines() if line.strip()]
    title = "群典帮助"
    if lines and "：" not in lines[0] and ":" not in lines[0]:
        title = lines.pop(0)
    rows: list[dict[str, Any]] = []
    notes: list[str] = []
    for line in lines:
        label, separator, rest = line.partition("：")
        if not separator or not label or len(label) > 6:
            notes.append(html.escape(line))
            continue
        parts = _KEYWORDS.split(rest, maxsplit=1)
        body = parts[0].rstrip("；; ")
        words = (
            [word.strip() for word in parts[1].split("、")] if len(parts) > 1 else []
        )
        markup = _COMMAND.sub(
            lambda match: f"<code>{match.group(0)}</code>", html.escape(body)
        )
        markup = _ARGUMENT.sub(
            lambda match: f'<i class="arg">{match.group(0)}</i>', markup
        )
        rows.append(
            {
                "label": html.escape(label),
                "body": markup,
                "keywords": [html.escape(word) for word in words if word],
            }
        )
    return {"title": html.escape(title), "rows": rows, "notes": notes}
