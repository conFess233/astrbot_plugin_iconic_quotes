"""全局内容寻址的群典媒体文件与展示级缩放。

文件位于 ``media/<sha256 前两位>/<sha256>.<扩展名>``，数据库只记录哈希、类型与大小。
"""

from __future__ import annotations

import base64
import hashlib
import io
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageOps

from ..utils.fs import atomic_write_bytes
from ..utils.validation import MIME_EXTENSIONS, identify_image

KEEP_ORIGINAL_BYTES = 512 * 1024
BURST_CACHE_LIMIT = 128


@dataclass(slots=True, frozen=True)
class MediaInfo:
    sha256: str
    mime: str
    size: int


def compress_static_image(
    data: bytes, mime: str, *, threshold_kb: int = 512
) -> tuple[bytes, str]:
    """对超出阈值的大体积静态图尝试转为高质量 WebP；GIF 与小图保持原样。"""
    if mime == "image/gif" or len(data) < threshold_kb * 1024:
        return data, mime
    try:
        with Image.open(io.BytesIO(data)) as source:
            if getattr(source, "is_animated", False):
                return data, mime
            source.load()
            image = ImageOps.exif_transpose(source)
            output = io.BytesIO()
            if image.mode in {"RGBA", "LA", "P"}:
                image.convert("RGBA").save(output, format="WEBP", quality=86, method=4)
            else:
                image.convert("RGB").save(output, format="WEBP", quality=86, method=4)
            converted = output.getvalue()
            if converted and len(converted) <= len(data) * 0.8:
                return converted, "image/webp"
    except Exception:  # noqa: BLE001 - 异常图片回退原图，不影响收录。
        return data, mime
    return data, mime


def downscale(
    data: bytes,
    max_width: int,
    max_height: int,
    *,
    keep_bytes: int = KEEP_ORIGINAL_BYTES,
    preserve_animated: bool = False,
) -> tuple[bytes, str | None]:
    """把图片缩小到给定范围，返回 (数据, MIME)；MIME 为 None 表示原样返回。

    只用于展示，不改动存档原图。尺寸和体积都不超标时不重新编码；
    preserve_animated 为 True 时对多帧动图原样返回，避免爆典中把动图压成静图。
    """
    try:
        with Image.open(io.BytesIO(data)) as source:
            if preserve_animated and getattr(source, "is_animated", False):
                return data, None
            if (
                source.width <= max_width
                and source.height <= max_height
                and len(data) <= keep_bytes
            ):
                return data, None
            source.seek(0)
            source.load()
            image = ImageOps.exif_transpose(source)
            image.thumbnail((max_width, max_height), Image.Resampling.LANCZOS)
            output = io.BytesIO()
            if image.mode in {"RGBA", "LA", "P"}:
                image.convert("RGBA").save(output, format="PNG", optimize=True)
                return output.getvalue(), "image/png"
            image.convert("RGB").save(output, format="JPEG", quality=85, optimize=True)
            return output.getvalue(), "image/jpeg"
    except Exception:  # noqa: BLE001 - Pillow 对异常图片的报错类型不统一，展示时退回原图。
        return data, None


class MediaStore:
    """只负责文件读写与校验；引用计数和容量由 SQLite 记录。"""

    def __init__(self, root: Path):
        self.root = root
        self._burst_cache: OrderedDict[tuple[str, int], bytes] = OrderedDict()

    def ensure(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)

    def path(self, sha256: str, mime: str | None) -> Path:
        sha256 = sha256.lower()
        if len(sha256) != 64 or any(ch not in "0123456789abcdef" for ch in sha256):
            raise ValueError("媒体哈希无效")
        extension = MIME_EXTENSIONS.get(mime or "", ".bin")
        return self.root / sha256[:2] / f"{sha256}{extension}"

    def write(
        self,
        data: bytes,
        *,
        compress: bool = False,
        threshold_kb: int = 512,
    ) -> tuple[MediaInfo, bool]:
        """校验格式并写入；返回媒体信息与本次是否新建了文件。"""
        if not data:
            raise ValueError("图片内容为空")
        _, mime = identify_image(data)
        if compress:
            data, mime = compress_static_image(data, mime, threshold_kb=threshold_kb)
        info = MediaInfo(hashlib.sha256(data).hexdigest(), mime, len(data))
        target = self.path(info.sha256, mime)
        if target.is_file() and target.stat().st_size == info.size:
            return info, False
        atomic_write_bytes(target, data, prefix=".media-")
        return info, True

    def quick_ok(self, sha256: str, mime: str | None, size: int | None) -> bool:
        """发送前的廉价检查：文件存在且大小一致。"""
        try:
            stat = self.path(sha256, mime).stat()
        except (OSError, ValueError):
            return False
        return size is None or stat.st_size == size

    def verify(self, sha256: str, mime: str | None) -> bool:
        """完整性检查：重新计算 SHA-256。"""
        try:
            data = self.path(sha256, mime).read_bytes()
        except (OSError, ValueError):
            return False
        return hashlib.sha256(data).hexdigest() == sha256

    def read(self, sha256: str, mime: str | None) -> bytes:
        return self.path(sha256, mime).read_bytes()

    def read_for_forward(
        self, sha256: str, mime: str | None, *, max_px: int = 1280
    ) -> bytes:
        """读取用于合并转发的图片字节：按需做展示级缩放并缓存，保留动图原样。"""
        raw = self.read(sha256, mime)
        if (
            max_px <= 0
            or (mime or "") == "image/gif"
            or len(raw) <= KEEP_ORIGINAL_BYTES
        ):
            return raw
        key = (sha256, max_px)
        cached = self._burst_cache.get(key)
        if cached is not None:
            self._burst_cache.move_to_end(key)
            return cached
        scaled, _ = downscale(raw, max_px, max_px, preserve_animated=True)
        self._burst_cache[key] = scaled
        self._burst_cache.move_to_end(key)
        while len(self._burst_cache) > BURST_CACHE_LIMIT:
            self._burst_cache.popitem(last=False)
        return scaled

    def data_url(self, sha256: str, mime: str | None) -> str:
        encoded = base64.b64encode(self.read(sha256, mime)).decode()
        return f"data:{mime or 'image/png'};base64,{encoded}"

    def scaled_data_url(
        self, sha256: str, mime: str | None, max_width: int, max_height: int
    ) -> str:
        """按显示尺寸缩小后的 data URL；图片已足够小时返回原图。"""
        data, actual = downscale(self.read(sha256, mime), max_width, max_height)
        encoded = base64.b64encode(data).decode()
        return f"data:{actual or mime or 'image/png'};base64,{encoded}"

    def delete(self, sha256: str, mime: str | None) -> None:
        for key in [k for k in self._burst_cache if k[0] == sha256]:
            self._burst_cache.pop(key, None)
        try:
            self.path(sha256, mime).unlink(missing_ok=True)
        except (OSError, ValueError):
            return

    def files(self) -> list[tuple[str, Path]]:
        """磁盘上全部媒体文件（哈希, 路径），用于清理孤儿文件。"""
        if not self.root.is_dir():
            return []
        return [
            (path.stem.lower(), path)
            for path in self.root.glob("*/*")
            if path.is_file() and not path.name.startswith(".")
        ]
