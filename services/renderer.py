"""普通金句卡片、短合并转发聊天长图、月度典报与帮助卡片渲染。"""

from __future__ import annotations

import asyncio
import base64
import html
import math
import unicodedata
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..models import QuoteRecord, QuoteSegment, ReplySnapshot
from ..utils.help import help_card_data
from ..utils.timefmt import display_record_time, local_time
from ..utils.validation import identify_image
from .avatar_cache import AvatarCacheService
from .media import MediaStore, downscale
from .t2i import T2IClient

TEMPLATES = Path(__file__).resolve().parent.parent / "resources" / "templates"
TEXT_PER_PAGE = 1200
IMAGES_PER_PAGE = 4
CARD_SCALES = {"normal": 1.0, "high": 1.3, "ultra": 1.8}
MAX_IMAGE_ASPECT = 3
TEXT_SIZES = ((24, "xl"), (90, "lg"), (300, "md"))
ROOT_DIVISOR = 40
CONTENT_REM = 33.2
CHROME_REM = 13.85
IMAGE_MARGIN_REM = 1.5
IMAGE_HEIGHT_REM = {1: 30.0, 2: 16.3, 3: 10.7, 4: 33.2}
FONT_METRICS = {
    "xl": (2.15, 1.55),
    "lg": (1.6, 1.7),
    "md": (1.22, 1.8),
    "sm": (1.02, 1.85),
}
LETTER_SPACING_EM = 0.02
NARROW_CHAR_EM = 0.6
MIN_PAGE_LINES = 3

# 匿名猜猜看用的问号 SVG 头像。
ANONYMOUS_AVATAR_URL = (
    "data:image/svg+xml;base64,"
    + base64.b64encode(
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 120 120">'
        b'<rect width="120" height="120" rx="60" fill="#4a5bd4"/>'
        b'<text x="60" y="78" text-anchor="middle" font-size="62" font-weight="700" '
        b'font-family="sans-serif" fill="#ffffff">?</text></svg>'
    ).decode()
)


def text_size(text: str) -> str:
    length = len(text.strip())
    return next((size for limit, size in TEXT_SIZES if length <= limit), "sm")


def _char_width(char: str, font_em: float) -> float:
    wide = unicodedata.east_asian_width(char) in {"W", "F"}
    return ((1.0 if wide else NARROW_CHAR_EM) + LETTER_SPACING_EM) * font_em


def _advance(char: str, x: float, lines: int, font_em: float) -> tuple[float, int]:
    if char == "\n":
        return 0.0, lines + 1
    width = _char_width(char, font_em)
    if x + width > CONTENT_REM:
        return width, lines + 1
    return x + width, lines


def text_height(text: str, size: str) -> float:
    """估算正文高度（rem）。只用于分页和选字号，略有误差也不会裁切内容。"""
    font_em, line_height = FONT_METRICS[size]
    x, lines = 0.0, 1
    for char in text:
        x, lines = _advance(char, x, lines, font_em)
    return lines * font_em * line_height


def fit_size(text: str, available_rem: float) -> str:
    """按字数选字号；换行很多放不下时逐档缩小。"""
    sizes = list(FONT_METRICS)
    for size in sizes[sizes.index(text_size(text)) :]:
        if text_height(text, size) <= available_rem:
            return size
    return sizes[-1]


def split_text(text: str, available: Callable[[int], float]) -> list[str]:
    """按估算高度和字数上限分页；只有分页处的换行符会被去掉，不丢失其他内容。"""
    font_em, line_height = FONT_METRICS["sm"]
    line_rem = font_em * line_height
    pages: list[str] = []
    start = 0
    x, lines = 0.0, 1
    limit = max(MIN_PAGE_LINES, int(available(0) / line_rem))
    for index, char in enumerate(text):
        x, lines = _advance(char, x, lines, font_em)
        if lines > limit or index - start >= TEXT_PER_PAGE:
            pages.append(text[start:index].strip("\n"))
            start = index
            x, lines = _advance(char, 0.0, 1, font_em)
            limit = max(MIN_PAGE_LINES, int(available(len(pages)) / line_rem))
    pages.append(text[start:].strip("\n"))
    return [page for page in pages if page] or [""]


def _segments_display_text(segments: list[QuoteSegment]) -> str:
    parts: list[str] = []
    for seg in segments:
        if seg.type == "text" and seg.text:
            parts.append(seg.text)
        elif seg.type == "face":
            parts.append("[表情]")
        elif seg.type == "sticker" and not seg.sha256:
            parts.append(seg.summary or "[商城表情]")
    return "".join(parts).strip()


def _reply_card_data(reply: ReplySnapshot | None) -> dict[str, str] | None:
    if reply is None:
        return None
    parts: list[str] = []
    for seg in reply.segments:
        if seg.type == "text" and seg.text:
            parts.append(seg.text)
        elif seg.type == "image":
            parts.append("[图片]")
        elif seg.type == "sticker":
            parts.append(seg.summary or "[表情]")
        elif seg.type == "face":
            parts.append("[表情]")
    summary = "".join(parts).strip() or (
        "[更早的回复]" if reply.truncated else "[消息]"
    )
    if len(summary) > 160:
        summary = summary[:160] + "…"
    return {
        "author": html.escape(reply.author.display_name),
        "text": html.escape(summary),
    }


def _external_image_data_url(path: Path, max_width: int) -> str:
    raw = path.read_bytes()
    _, mime = identify_image(raw)
    scaled, actual = downscale(raw, max_width, max_width * MAX_IMAGE_ASPECT)
    return f"data:{actual or mime};base64,{base64.b64encode(scaled).decode()}"


class CardRenderer:
    """按文字和图片数量拆页，交给文转图服务渲染各类群典卡片。"""

    def __init__(self, t2i: T2IClient, media: MediaStore, avatars: AvatarCacheService):
        self.t2i = t2i
        self.media = media
        self.avatars = avatars
        self._templates: dict[str, str] = {}

    async def _template(self, name: str) -> str:
        if name not in self._templates:
            self._templates[name] = await asyncio.to_thread(
                (TEMPLATES / name).read_text, "utf-8"
            )
        return self._templates[name]

    def _page_images(self, segments: list[Any], settings: dict[str, Any]) -> list[str]:
        columns = {1: 1, 2: 2, 3: 3}.get(len(segments), 2)
        width = math.ceil(
            settings["card_width"] * CARD_SCALES[settings["card_scale"]] / columns
        )
        urls: list[str] = []
        for segment in segments:
            if not segment.sha256:
                continue
            try:
                urls.append(
                    self.media.scaled_data_url(
                        segment.sha256, segment.mime, width, width * MAX_IMAGE_ASPECT
                    )
                )
            except (OSError, ValueError):
                continue
        return urls

    async def help_card_path(self, overview: str, settings: dict[str, Any]) -> str:
        data = {
            "width": settings["card_width"],
            "theme": settings["card_theme"],
            "custom_css": settings.get("card_custom_css", ""),
            **help_card_data(overview),
        }
        return await self.t2i.render(await self._template("help.html"), data, settings)

    async def card_paths(
        self,
        record: QuoteRecord,
        settings: dict[str, Any],
        *,
        anonymous: bool = False,
        service_scoped: bool = False,
        theme_override: str | None = None,
        preset_override: str | None = None,
        show_id_override: bool | None = None,
    ) -> list[str]:
        """渲染单条普通群典（支持回复块、贴纸图片、QQ 表情与 4 套预设）。"""
        if record.type != "message" or record.author is None:
            raise ValueError("卡片只适用于普通群典")
        template = await self._template("card.html")
        text = _segments_display_text(record.segments)
        media_segs = [
            segment
            for segment in record.segments
            if segment.is_media and segment.sha256
        ]
        chunks = [
            media_segs[index : index + IMAGES_PER_PAGE]
            for index in range(0, len(media_segs), IMAGES_PER_PAGE)
        ]
        image_pages = await asyncio.to_thread(
            lambda: [self._page_images(chunk, settings) for chunk in chunks]
        ) or [[]]
        rem = settings["card_width"] / ROOT_DIVISOR
        reply_data = _reply_card_data(record.reply)

        def available(page: int) -> float:
            height = settings["card_max_height"] / rem - CHROME_REM
            if page == 0 and reply_data:
                height -= 4.5
            if page < len(chunks):
                height -= IMAGE_MARGIN_REM + IMAGE_HEIGHT_REM[len(chunks[page])]
            return height

        text_pages = split_text(text, available)
        pages = max(len(text_pages), len(image_pages))
        if anonymous:
            avatar = ANONYMOUS_AVATAR_URL
            nickname = "？？？"
            badge_text = "猜猜是谁"
            short_id = ""
        else:
            avatar = await self.avatars.data_url(record.author.user_id, settings)
            nickname = record.author.display_name
            badge_text = "典中典" if record.starred else "群典"
            show_id = (
                show_id_override
                if show_id_override is not None
                else bool(settings.get("card_show_id", True))
            )
            short_id = record.id[:8] if (show_id and record.id != "preview") else ""
        shown_time, from_source = display_record_time(
            record.source_sent_at, record.recorded_at, "%Y-%m-%d %H:%M"
        )
        time_label = (
            f"{'发言于' if from_source else '记录于'} {shown_time}"
            if shown_time
            else "记录时间未知"
        )
        theme = theme_override or settings["card_theme"]
        preset = preset_override or settings.get("card_preset", "paper")
        paths: list[str] = []
        try:
            for index in range(pages):
                page_text = text_pages[index] if index < len(text_pages) else ""
                data = {
                    "width": settings["card_width"],
                    "min_height": 0
                    if settings["card_auto_height"]
                    else settings["card_min_height"],
                    "max_height": settings["card_max_height"],
                    "theme": theme,
                    "preset": preset,
                    "size": fit_size(page_text, available(index)),
                    "custom_css": settings["card_custom_css"],
                    "avatar": avatar,
                    "reply": reply_data if index == 0 else None,
                    "text": html.escape(page_text),
                    "images": image_pages[index] if index < len(image_pages) else [],
                    "tags": [html.escape(t) for t in record.tags[:6]]
                    if index == pages - 1 and not anonymous
                    else [],
                    "nickname": html.escape(nickname),
                    "recorded_at": time_label,
                    "short_id": short_id,
                    "badge_text": badge_text,
                    "page": index + 1,
                    "pages": pages,
                }
                paths.append(
                    await self.t2i.render(
                        template, data, settings, service_scoped=service_scoped
                    )
                )
        except BaseException:
            for path in paths:
                await asyncio.to_thread(Path(path).unlink, missing_ok=True)
            raise
        return paths

    async def chat_card_path(
        self,
        record: QuoteRecord,
        settings: dict[str, Any],
        *,
        service_scoped: bool = False,
        theme_override: str | None = None,
        show_id_override: bool | None = None,
    ) -> str:
        """将短合并转发渲染为仿聊天气泡长图。"""
        if record.type != "forward":
            raise ValueError("聊天长图仅适用于合并转发记录")
        template = await self._template("chat_card.html")
        all_nodes = list(record.iter_nodes())
        width = int(settings["card_width"])
        img_px = math.ceil(width * CARD_SCALES[settings["card_scale"]] * 0.6)
        avatar_urls: dict[str | None, str] = {}
        for uid in {n.author.user_id for n in all_nodes}:
            avatar_urls[uid] = await self.avatars.data_url(uid, settings)

        def build_node_images(segs: list[QuoteSegment]) -> list[str]:
            imgs: list[str] = []
            for seg in segs:
                if seg.is_media and seg.sha256:
                    try:
                        imgs.append(
                            self.media.scaled_data_url(
                                seg.sha256, seg.mime, img_px, img_px * 2
                            )
                        )
                    except (OSError, ValueError):
                        continue
            return imgs

        rendered_nodes = []
        for node in all_nodes:
            imgs = await asyncio.to_thread(build_node_images, node.segments)
            rendered_nodes.append(
                {
                    "author": html.escape(node.author.display_name),
                    "avatar": avatar_urls[node.author.user_id],
                    "time": local_time(node.source_sent_at, "%m-%d %H:%M") or "",
                    "reply": _reply_card_data(node.reply),
                    "text": html.escape(_segments_display_text(node.segments)),
                    "images": imgs,
                }
            )
        shown_time, from_source = display_record_time(
            record.source_sent_at, record.recorded_at, "%Y-%m-%d %H:%M"
        )
        show_id = (
            show_id_override
            if show_id_override is not None
            else bool(settings.get("card_show_id", True))
        )
        data = {
            "width": width,
            "theme": theme_override or settings["card_theme"],
            "title": f"群聊记录（{len(rendered_nodes)} 条）",
            "subtitle": f"{'发生于' if from_source else '收录于'} {shown_time or '时间未知'}",
            "badge_text": "典中典" if record.starred else "群典",
            "nodes": rendered_nodes,
            "recorded_at": f"收录于 {local_time(record.recorded_at, '%Y-%m-%d %H:%M') or '未知'}",
            "short_id": record.id[:8] if show_id else "",
        }
        return await self.t2i.render(
            template, data, settings, service_scoped=service_scoped
        )

    async def report_card_path(
        self, report_data: dict[str, Any], settings: dict[str, Any]
    ) -> str:
        """渲染群或个人月度典报卡片。"""
        template = await self._template("report_card.html")
        data = {
            "width": settings["card_width"],
            "theme": settings["card_theme"],
            **report_data,
        }
        return await self.t2i.render(template, data, settings)

    async def custom_quote_paths(
        self,
        *,
        text: str,
        author_name: str,
        author_id: str | None,
        recorded_at: str,
        reply_author: str,
        reply_text: str,
        image_paths: list[str],
        settings: dict[str, Any],
        theme_override: str | None = None,
        preset_override: str | None = None,
        service_scoped: bool = True,
    ) -> list[str]:
        """供 quotes-card 插件服务渲染任意一段外部金句。"""
        template = await self._template("card.html")
        width = int(settings["card_width"])
        scale = CARD_SCALES[settings["card_scale"]]
        img_urls: list[str] = []
        if image_paths:
            columns = {1: 1, 2: 2, 3: 3}.get(len(image_paths[:4]), 2)
            max_px = math.ceil(width * scale / columns)
            for raw_path in image_paths[:4]:
                path = Path(raw_path)
                if not path.is_file():
                    raise ValueError(f"图片文件不存在：{raw_path}")
                img_urls.append(
                    await asyncio.to_thread(_external_image_data_url, path, max_px)
                )
        rem = width / ROOT_DIVISOR
        reply_data = (
            {
                "author": html.escape(reply_author or "群友"),
                "text": html.escape(reply_text[:160]),
            }
            if reply_text
            else None
        )

        def available(page: int) -> float:
            height = settings["card_max_height"] / rem - CHROME_REM
            if page == 0 and reply_data:
                height -= 4.5
            if page == 0 and img_urls:
                height -= IMAGE_MARGIN_REM + IMAGE_HEIGHT_REM[len(img_urls)]
            return height

        text_pages = split_text(text.strip(), available)
        avatar = await self.avatars.data_url(author_id, settings)
        paths: list[str] = []
        try:
            for index, page_text in enumerate(text_pages):
                data = {
                    "width": width,
                    "min_height": 0
                    if settings["card_auto_height"]
                    else settings["card_min_height"],
                    "max_height": settings["card_max_height"],
                    "theme": theme_override or settings["card_theme"],
                    "preset": preset_override or settings.get("card_preset", "paper"),
                    "size": fit_size(page_text, available(index)),
                    "custom_css": settings["card_custom_css"],
                    "avatar": avatar,
                    "reply": reply_data if index == 0 else None,
                    "text": html.escape(page_text),
                    "images": img_urls if index == 0 else [],
                    "tags": [],
                    "nickname": html.escape(author_name or "群友"),
                    "recorded_at": html.escape(recorded_at or "群典"),
                    "short_id": "",
                    "badge_text": "群典",
                    "page": index + 1,
                    "pages": len(text_pages),
                }
                paths.append(
                    await self.t2i.render(
                        template, data, settings, service_scoped=service_scoped
                    )
                )
        except BaseException:
            for path in paths:
                await asyncio.to_thread(Path(path).unlink, missing_ok=True)
            raise
        return paths
