from typing import Any, Protocol

class QuotesCardService(Protocol):
    """群典卡片渲染服务。

    生成的 PNG 文件位于插件临时目录，默认保留 10 分钟后由后台任务自动清理。
    """

    async def render_record(
        self,
        group_id: str,
        record_id: str,
        *,
        theme: str | None = None,
        preset: str | None = None,
        show_id: bool | None = None,
    ) -> dict[str, Any]:
        """渲染已存档的普通群典或短合并转发为卡片图片。"""

    async def render_quote(
        self,
        text: str,
        *,
        author_name: str = "群友",
        author_id: str | None = None,
        recorded_at: str = "",
        reply_author: str = "",
        reply_text: str = "",
        image_paths: list[str] | None = None,
        theme: str | None = None,
        preset: str | None = None,
    ) -> dict[str, Any]:
        """用群典卡片样式渲染任意一段文字、图片或引用内容。"""
