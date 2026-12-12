from typing import Protocol

class AvatarCacheContract(Protocol):
    """共享 QQ 头像本地缓存服务（160x160 JPEG，带 TTL 刷新与 LRU 容量管理）。"""

    async def get_avatar_path(
        self, user_id: str, *, fetch_if_missing: bool = True
    ) -> str | None:
        """返回指定 QQ 的本地缓存头像绝对路径。"""

    async def prefetch_avatars(self, user_ids: list[str]) -> dict[str, str | None]:
        """批量预取 QQ 头像到本地缓存（单次最多 30 个）。"""
