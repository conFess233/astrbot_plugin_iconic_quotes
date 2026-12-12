"""输入、图片及 CSS 的安全校验。"""

from __future__ import annotations

import re
from collections.abc import Iterable

IMAGE_SIGNATURES: tuple[tuple[bytes, str, str], ...] = (
    (b"\xff\xd8\xff", ".jpg", "image/jpeg"),
    (b"\x89PNG\r\n\x1a\n", ".png", "image/png"),
    (b"GIF87a", ".gif", "image/gif"),
    (b"GIF89a", ".gif", "image/gif"),
)


MIME_EXTENSIONS = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
}


def identify_image(data: bytes) -> tuple[str, str]:
    """依据真实文件头识别允许保存的图片。"""
    for signature, extension, mime in IMAGE_SIGNATURES:
        if data.startswith(signature):
            return extension, mime
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp", "image/webp"
    raise ValueError("仅支持 JPEG、PNG、WebP 和 GIF 图片")


def validate_numeric_id(value: object, label: str = "ID") -> str:
    """校验 OneBot 使用的正整数 ID。"""
    text = str(value or "").strip()
    if not text.isdigit() or int(text) <= 0:
        raise ValueError(f"{label} 必须是正整数")
    return text


_TRAILING_PUNCT = "！!。.~～?？"
LEGACY_CSS_SELECTORS = (".quote-card", ".content", ".meta", ".page")


def strip_trailing_punctuation(value: str) -> str:
    """移除关键词末尾常见的中英文语气标点。"""
    return value.strip().rstrip(_TRAILING_PUNCT).strip()


def detect_legacy_card_css(value: str) -> list[str]:
    """检测 1.x 旧版卡片模板遗留的失效选择器。"""
    cleaned = re.sub(r"/\*.*?\*/", "", str(value or ""), flags=re.DOTALL)
    return [
        selector
        for selector in LEGACY_CSS_SELECTORS
        if re.search(rf"{re.escape(selector)}(?![\w-])", cleaned)
    ]


def match_command_syntax(
    plain_text: str,
    keywords: list[str],
) -> tuple[bool, str | None]:
    """完整匹配可选斜杠的关键词，允许关键词末尾附带常见语气标点。"""
    raw = plain_text.strip()
    stripped = strip_trailing_punctuation(raw)
    for candidate in dict.fromkeys((raw, stripped)):
        for keyword in sorted(keywords, key=len, reverse=True):
            match = re.fullmatch(
                rf"/?{re.escape(keyword)}(?:\s+(.+))?",
                candidate,
            )
            if match:
                tail = (match.group(1) or "").strip()
                return True, tail or None
    return False, None


def extract_tags(text: str) -> tuple[str, list[str]]:
    """提取文本中形如 `#标签` 的标签（排除纯 4-32 位十六进制记录 ID），返回剩余文本与标签列表。"""
    tags: list[str] = []

    def replace(match: re.Match[str]) -> str:
        token = match.group(1)
        if re.fullmatch(r"[0-9a-fA-F]{4,32}", token):
            return match.group(0)
        if token not in tags and len(token) <= 20:
            tags.append(token)
        return ""

    rest = re.sub(r"(?:^|\s)#([^\s#]+)", replace, text).strip()
    return rest, tags


def parse_record_id(value: str | None) -> str | None:
    """识别 ``#abcd1234`` 形式的记录 ID 前缀（4 到 32 位十六进制），返回小写前缀。"""
    match = re.fullmatch(r"#([0-9a-fA-F]{4,32})", (value or "").strip())
    return match.group(1).lower() if match else None


def parse_command_segments(
    segments: Iterable[dict], bot_id: str
) -> tuple[str, list[str]]:
    """允许单个目标 @ 位于关键词前，多个成员 @ 不组成调用前缀。

    >>> target = {"type": "at", "data": {"qq": "123"}}
    >>> command = {"type": "text", "data": {"text": "群典"}}
    >>> parse_command_segments([target, command], "999")
    ('群典', ['123'])
    >>> parse_command_segments([target, target, command], "999")
    ('', [])
    >>> chat = {"type": "text", "data": {"text": "普通消息"}}
    >>> match_command_syntax(parse_command_segments([target, chat], "999")[0], ["群典"])
    (False, None)
    """
    parts: list[str] = []
    targets: list[str] = []
    started = False
    addressed_bot = False
    prefixed_target = False
    for segment in segments:
        data = segment.get("data", {})
        if not isinstance(data, dict):
            return "", []
        kind = segment.get("type")
        if kind == "text":
            text = data.get("text", "")
            if not isinstance(text, str):
                return "", []
            started = started or bool(text.strip())
            parts.append(text)
        elif kind == "at":
            target = str(data.get("qq", ""))
            if not started:
                if not bot_id or target in {"", "all"}:
                    return "", []
                if target == bot_id:
                    if addressed_bot:
                        return "", []
                    addressed_bot = True
                else:
                    if prefixed_target:
                        return "", []
                    prefixed_target = True
                    targets.append(target)
            elif target not in {"", "all", bot_id} and target not in targets:
                targets.append(target)
            parts.append(" ")
        elif not started and kind != "reply":
            return "", []
        else:
            # 非文本段分隔两侧正文，不能把碎片拼成新的关键词。
            parts.append(" ")
    return "".join(parts).strip(), targets


def sanitize_custom_css(value: str) -> str:
    """拒绝可能加载外部资源或破坏页面边界的 CSS。"""
    if len(value) > 100_000:
        raise ValueError("自定义 CSS 不能超过 100000 个字符")
    lowered = re.sub(r"/\*.*?\*/", "", value, flags=re.DOTALL).casefold()
    forbidden = ("@import", "url(", "expression(", "javascript:", "</style")
    if any(token in lowered for token in forbidden):
        raise ValueError("自定义 CSS 不允许导入或引用外部资源")
    return value
