"""SQLite 持久化：连接、迁移、记录、软删除、标签、精选、投票、竞猜与群级设置。

所有方法在线程中执行（``asyncio.to_thread``），单连接由线程锁串行化；
写操作使用短 ``BEGIN IMMEDIATE`` 事务，网络、渲染和文件下载都在事务外完成。
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Any, TypeVar

from ..models import QuoteRecord
from ..utils.hashing import normalize_search, split_search_terms, text_similarity
from ..utils.timefmt import now_iso
from .media import MediaInfo

T = TypeVar("T")
MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "resources" / "migrations"
_HEALTHY = """NOT EXISTS (
    SELECT 1 FROM record_media rm JOIN media m ON m.sha256 = rm.sha256
    WHERE rm.record_id = r.id AND m.missing = 1)"""
_ACTIVE = "r.deleted_at IS NULL"


class StorageError(RuntimeError):
    """可向用户归类说明的存储错误。"""


class DuplicateQuoteError(StorageError):
    """当前群已经存在相同内容哈希。"""

    def __init__(self, record: QuoteRecord):
        super().__init__("该群典已存在")
        self.record = record


def _next_hex_prefix(prefix: str) -> str | None:
    """计算小写十六进制前缀的上界，用于走主键索引的范围扫描。"""
    chars = list(prefix.lower())
    for idx in range(len(chars) - 1, -1, -1):
        val = int(chars[idx], 16)
        if val < 15:
            chars[idx] = format(val + 1, "x")
            return "".join(chars[: idx + 1])
    return None


def record_index(record: QuoteRecord) -> dict[str, Any]:
    """计算记录的查询索引：参与者、规范化昵称（含普通消息作者）与正文。"""
    involved: set[str] = set()
    if record.type == "message" and record.author and record.author.user_id:
        involved.add(record.author.user_id)
    involved.update(
        node.author.user_id for node in record.iter_nodes() if node.author.user_id
    )
    users = {author.user_id for author in record.iter_authors() if author.user_id}
    # 包含普通消息作者昵称，消除搜索时的 json_extract 全表解析。
    names = {
        normalize_search(author.nickname)
        for author in record.iter_authors()
        if author.nickname
    }
    names.discard("")
    tags: dict[str, str] = {}
    for tag in record.tags:
        cleaned = str(tag).strip()
        norm = normalize_search(cleaned)
        if norm:
            tags.setdefault(norm, cleaned)
    return {
        "participants": [
            (
                user_id,
                int(user_id in involved),
                normalize_search(record.authored_text(user_id)),
            )
            for user_id in sorted(users)
        ],
        "names": sorted(names),
        "tags": [(tag, norm) for norm, tag in sorted(tags.items())],
        "search_text": normalize_search(record.searchable_text()),
        "note_norm": normalize_search(record.note),
    }


def _multi_term_clause(
    terms: list[str], columns: tuple[str, ...]
) -> tuple[str, list[str]]:
    """构造多词 AND 条件：每个词命中任一列即可。"""
    parts: list[str] = []
    params: list[str] = []
    for term in terms:
        sub = " OR ".join(f"instr({col}, ?) > 0" for col in columns)
        parts.append(f"({sub})")
        params.extend([term] * len(columns))
    return " AND ".join(parts), params


class QuoteStorage:
    """群典 SQLite 仓储。"""

    def __init__(self, database_path: Path):
        self.database_path = database_path
        self._connection: sqlite3.Connection | None = None
        self._lock = threading.RLock()

    # 生命周期 ---------------------------------------------------------

    async def open(self) -> None:
        await asyncio.to_thread(self._open_sync)

    def _open_sync(self) -> None:
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(
            self.database_path,
            timeout=5,
            isolation_level=None,
            check_same_thread=False,
        )
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("PRAGMA busy_timeout=5000")
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA synchronous=NORMAL")
            problems = connection.execute("PRAGMA quick_check").fetchall()
            if len(problems) != 1 or problems[0][0] != "ok":
                raise StorageError("群典数据库完整性检查未通过，已停止初始化")
            self._connection = connection
            self._migrate()
        except Exception:
            connection.close()
            self._connection = None
            raise

    async def close(self) -> None:
        await asyncio.to_thread(self._close_sync)

    def _close_sync(self) -> None:
        with self._lock:
            if self._connection is not None:
                self._connection.close()
                self._connection = None

    def _db(self) -> sqlite3.Connection:
        if self._connection is None:
            raise StorageError("群典数据库尚未打开")
        return self._connection

    @contextlib.contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            db = self._db()
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
            except BaseException:
                db.rollback()
                raise
            else:
                try:
                    db.commit()
                except sqlite3.Error as exc:
                    db.rollback()
                    raise StorageError(f"数据库提交失败：{exc}") from exc

    @contextlib.contextmanager
    def _read(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            yield self._db()

    async def _run(self, func: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        try:
            return await asyncio.to_thread(func, *args, **kwargs)
        except sqlite3.Error as exc:
            raise StorageError(f"数据库操作失败：{exc}") from exc

    def _backup_before_migration(self, db: sqlite3.Connection, version: int) -> None:
        """对已有数据的库在执行高版本迁移前自动留一份一致性快照。"""
        has_records = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='records'"
        ).fetchone()
        if not has_records:
            return
        (count,) = db.execute("SELECT COUNT(*) FROM records").fetchone()
        if not count:
            return
        target = self.database_path.with_name(
            f"{self.database_path.name}.pre-m{version:03d}.bak"
        )
        if target.exists():
            return
        with contextlib.closing(sqlite3.connect(target)) as out:
            db.backup(out)

    def _migrate(self) -> None:
        db = self._db()
        db.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations("
            "version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL, checksum TEXT NOT NULL)"
        )
        applied = {
            int(row["version"]): row["checksum"]
            for row in db.execute("SELECT version, checksum FROM schema_migrations")
        }
        scripts = sorted(MIGRATIONS_DIR.glob("[0-9][0-9][0-9]_*.sql"))
        known = {int(path.name[:3]) for path in scripts}
        if applied and max(applied) > max(known, default=0):
            raise StorageError("数据库由更高版本插件创建，请先升级插件")
        for path in scripts:
            version = int(path.name[:3])
            sql = path.read_text("utf-8")
            checksum = hashlib.sha256(sql.encode()).hexdigest()
            if version in applied:
                if applied[version] != checksum:
                    raise StorageError(f"迁移脚本 {path.name} 已被修改")
                continue
            with self._lock:
                self._backup_before_migration(db, version)
                # 表重建迁移须在事务外临时关闭外键约束，提交后恢复并执行完整性检查。
                db.execute("PRAGMA foreign_keys=OFF")
                db.execute("BEGIN IMMEDIATE")
                try:
                    for statement in _split_sql(sql):
                        db.execute(statement)
                    db.execute(
                        "INSERT INTO schema_migrations VALUES (?, ?, ?)",
                        (version, now_iso(), checksum),
                    )
                    db.commit()
                except BaseException:
                    db.rollback()
                    raise
                finally:
                    db.execute("PRAGMA foreign_keys=ON")
                violations = db.execute("PRAGMA foreign_key_check").fetchall()
                if violations:
                    raise StorageError("数据库迁移后外键完整性检查未通过")

    async def backup_to(self, target: Path) -> None:
        """使用 SQLite backup API 生成一致性快照。"""

        def run() -> None:
            target.parent.mkdir(parents=True, exist_ok=True)
            with self._read() as db, contextlib.closing(sqlite3.connect(target)) as out:
                db.backup(out)

        await self._run(run)

    # 元数据 -----------------------------------------------------------

    async def meta(self, key: str) -> str | None:
        def run() -> str | None:
            with self._read() as db:
                row = db.execute(
                    "SELECT value FROM meta WHERE key = ?", (key,)
                ).fetchone()
            return row["value"] if row else None

        return await self._run(run)

    async def set_meta(self, key: str, value: str) -> None:
        def run() -> None:
            with self._tx() as db:
                db.execute(
                    "INSERT INTO meta VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (key, value),
                )

        await self._run(run)

    # 记录写入 ---------------------------------------------------------

    @staticmethod
    def _insert_record(
        db: sqlite3.Connection, record: QuoteRecord, media: dict[str, MediaInfo]
    ) -> None:
        index = record_index(record)
        now = now_iso()
        db.execute(
            "INSERT INTO records (id, group_id, type, content_hash, author_id, recorded_at,"
            " source_sent_at, search_text, has_media, starred, starred_at, note, note_norm,"
            " deleted_at, deleted_by, payload)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                record.id,
                record.group_id,
                record.type,
                record.content_hash,
                record.author.user_id if record.author else None,
                record.recorded_at,
                record.source_sent_at,
                index["search_text"],
                int(bool(record.media_hashes())),
                int(bool(record.starred)),
                record.starred_at,
                record.note,
                index["note_norm"],
                record.deleted_at,
                record.deleted_by,
                json.dumps(record.to_dict(), ensure_ascii=False, separators=(",", ":")),
            ),
        )
        db.executemany(
            "INSERT INTO record_participants VALUES (?, ?, ?, ?)",
            [(record.id, *row) for row in index["participants"]],
        )
        db.executemany(
            "INSERT OR IGNORE INTO record_names VALUES (?, ?)",
            [(record.id, name) for name in index["names"]],
        )
        if index["tags"]:
            db.executemany(
                "INSERT OR IGNORE INTO record_tags VALUES (?, ?, ?, ?)",
                [(record.id, tag, norm, now) for tag, norm in index["tags"]],
            )
        for sha256 in record.media_hashes():
            info = media.get(sha256)
            if info is not None:
                db.execute(
                    "INSERT INTO media (sha256, mime, size, created_at, verified_at)"
                    " VALUES (?, ?, ?, ?, ?) ON CONFLICT(sha256) DO UPDATE SET missing = 0,"
                    " verified_at = excluded.verified_at",
                    (sha256, info.mime, info.size, now, now),
                )
            elif not db.execute(
                "SELECT 1 FROM media WHERE sha256 = ?", (sha256,)
            ).fetchone():
                raise StorageError("记录引用了未登记的媒体")
            db.execute("INSERT INTO record_media VALUES (?, ?)", (record.id, sha256))

    @staticmethod
    def _row_record(
        row: sqlite3.Row,
        tags_map: dict[str, list[str]] | None = None,
    ) -> QuoteRecord:
        record = QuoteRecord.from_dict(json.loads(row["payload"]))
        keys = row.keys()
        if "starred" in keys:
            record.starred = bool(row["starred"])
        if "starred_at" in keys:
            record.starred_at = row["starred_at"]
        if "note" in keys:
            record.note = row["note"] or ""
        if "deleted_at" in keys:
            record.deleted_at = row["deleted_at"]
        if "deleted_by" in keys:
            record.deleted_by = row["deleted_by"]
        if "send_count" in keys and row["send_count"] is not None:
            record.send_count = int(row["send_count"])
        if tags_map is not None:
            record.tags = tags_map.get(record.id, [])
        return record

    @staticmethod
    def _fetch_tags(
        db: sqlite3.Connection, record_ids: list[str]
    ) -> dict[str, list[str]]:
        if not record_ids:
            return {}
        result: dict[str, list[str]] = {}
        for start in range(0, len(record_ids), 500):
            chunk = record_ids[start : start + 500]
            marks = ",".join("?" * len(chunk))
            for row in db.execute(
                f"SELECT record_id, tag FROM record_tags WHERE record_id IN ({marks}) ORDER BY created_at, tag",
                chunk,
            ):
                result.setdefault(row["record_id"], []).append(row["tag"])
        return result

    async def add(
        self,
        record: QuoteRecord,
        max_records: int,
        media: Iterable[MediaInfo] = (),
    ) -> None:
        """原子添加记录；同群未删记录哈希重复或达到条数上限时拒绝。"""
        media_map = {info.sha256: info for info in media}

        def run() -> None:
            with self._tx() as db:
                existing = db.execute(
                    "SELECT payload, starred, starred_at, note, deleted_at, deleted_by"
                    " FROM records WHERE group_id = ? AND content_hash = ? AND deleted_at IS NULL",
                    (record.group_id, record.content_hash),
                ).fetchone()
                if existing:
                    raise DuplicateQuoteError(self._row_record(existing))
                (count,) = db.execute(
                    "SELECT COUNT(*) FROM records WHERE group_id = ? AND deleted_at IS NULL",
                    (record.group_id,),
                ).fetchone()
                if count >= max_records:
                    raise StorageError("当前群的群典条数已达到上限")
                self._insert_record(db, record, media_map)

        await self._run(run)

    async def import_records(
        self,
        records: list[QuoteRecord],
        media: Iterable[MediaInfo],
        limits: Callable[[str], int],
    ) -> None:
        """单事务写入已预检的导入记录；任一冲突则整体回滚。"""
        media_map = {info.sha256: info for info in media}

        def run() -> None:
            try:
                with self._tx() as db:
                    counts: dict[str, int] = {}
                    for record in records:
                        if record.group_id not in counts:
                            (counts[record.group_id],) = db.execute(
                                "SELECT COUNT(*) FROM records WHERE group_id = ? AND deleted_at IS NULL",
                                (record.group_id,),
                            ).fetchone()
                        if counts[record.group_id] >= limits(record.group_id):
                            raise StorageError(
                                f"群 {record.group_id} 导入后会超过记录上限"
                            )
                        self._insert_record(db, record, media_map)
                        counts[record.group_id] += 1
            except sqlite3.IntegrityError as exc:
                raise StorageError("导入期间数据已发生变化，请重新预检") from exc

        await self._run(run)

    @staticmethod
    def _audit(
        db: sqlite3.Connection, limit: int, entries: list[tuple[Any, ...]]
    ) -> None:
        db.executemany(
            "INSERT INTO audit_log (group_id, record_id, content_hash, deleted_by,"
            " deleted_at, source, node_path, removed_nodes, record_deleted)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            entries,
        )
        db.execute(
            "DELETE FROM audit_log WHERE id <= (SELECT MAX(id) FROM audit_log) - ?",
            (limit,),
        )

    @staticmethod
    def _orphan_media(
        db: sqlite3.Connection, candidates: set[str]
    ) -> list[tuple[str, str]]:
        """删除不再被引用的媒体行，返回需删除文件的 (sha256, mime)。"""
        result: list[tuple[str, str]] = []
        for sha256 in candidates:
            if db.execute(
                "SELECT 1 FROM record_media WHERE sha256 = ?", (sha256,)
            ).fetchone():
                continue
            row = db.execute(
                "SELECT mime FROM media WHERE sha256 = ?", (sha256,)
            ).fetchone()
            if row:
                db.execute("DELETE FROM media WHERE sha256 = ?", (sha256,))
                result.append((sha256, row["mime"]))
        return result

    async def delete_records(
        self,
        group_id: str,
        record_ids: set[str],
        *,
        deleted_by: str,
        source: str,
        expected_hashes: dict[str, str] | None = None,
        audit_limit: int = 10_000,
        soft: bool = False,
    ) -> tuple[int, list[tuple[str, str]]]:
        """按 ID 删除（支持软删除回收站或立即硬删）并写审计；返回删除数量与孤儿媒体。"""

        def run() -> tuple[int, list[tuple[str, str]]]:
            with self._tx() as db:
                marks = ",".join("?" * len(record_ids))
                rows = db.execute(
                    f"SELECT id, content_hash FROM records WHERE group_id = ?"
                    f" AND deleted_at IS NULL AND id IN ({marks})",
                    (group_id, *record_ids),
                ).fetchall()
                if len(rows) != len(record_ids) or (
                    expected_hashes
                    and any(
                        expected_hashes.get(row["id"]) != row["content_hash"]
                        for row in rows
                    )
                ):
                    raise StorageError("待删除记录已发生变化，请重新执行删除命令")
                now = now_iso()
                self._audit(
                    db,
                    audit_limit,
                    [
                        (
                            group_id,
                            row["id"],
                            row["content_hash"],
                            deleted_by,
                            now,
                            source,
                            None,
                            None,
                            None,
                        )
                        for row in rows
                    ],
                )
                if soft:
                    db.execute(
                        f"UPDATE records SET deleted_at = ?, deleted_by = ? WHERE id IN ({marks})",
                        (now, deleted_by, *record_ids),
                    )
                    db.execute(
                        f"DELETE FROM record_sends WHERE record_id IN ({marks})",
                        tuple(record_ids),
                    )
                    return len(rows), []
                shas = {
                    row["sha256"]
                    for row in db.execute(
                        f"SELECT sha256 FROM record_media WHERE record_id IN ({marks})",
                        tuple(record_ids),
                    )
                }
                db.execute(
                    f"DELETE FROM records WHERE id IN ({marks})", tuple(record_ids)
                )
                return len(rows), self._orphan_media(db, shas)

        if not record_ids:
            return 0, []
        return await self._run(run)

    async def restore_records(
        self, group_id: str, record_ids: set[str]
    ) -> tuple[int, int]:
        """从回收站恢复记录；返回 (已恢复条数, 因哈希冲突跳过条数)。"""

        def run() -> tuple[int, int]:
            restored = conflicts = 0
            with self._tx() as db:
                marks = ",".join("?" * len(record_ids))
                rows = db.execute(
                    f"SELECT id, content_hash FROM records WHERE group_id = ?"
                    f" AND deleted_at IS NOT NULL AND id IN ({marks})",
                    (group_id, *record_ids),
                ).fetchall()
                for row in rows:
                    dup = db.execute(
                        "SELECT 1 FROM records WHERE group_id = ? AND content_hash = ? AND deleted_at IS NULL",
                        (group_id, row["content_hash"]),
                    ).fetchone()
                    if dup:
                        conflicts += 1
                        continue
                    db.execute(
                        "UPDATE records SET deleted_at = NULL, deleted_by = NULL WHERE id = ?",
                        (row["id"],),
                    )
                    restored += 1
            return restored, conflicts

        if not record_ids:
            return 0, 0
        return await self._run(run)

    async def purge_records(
        self,
        group_id: str,
        record_ids: set[str],
        *,
        deleted_by: str = "system",
        source: str = "recycle_purge",
        audit_limit: int = 10_000,
    ) -> tuple[int, list[tuple[str, str]]]:
        """永久物理删除回收站中的指定记录，并回收孤儿媒体。"""

        def run() -> tuple[int, list[tuple[str, str]]]:
            with self._tx() as db:
                marks = ",".join("?" * len(record_ids))
                rows = db.execute(
                    f"SELECT id, content_hash FROM records WHERE group_id = ?"
                    f" AND deleted_at IS NOT NULL AND id IN ({marks})",
                    (group_id, *record_ids),
                ).fetchall()
                if not rows:
                    return 0, []
                found_ids = [row["id"] for row in rows]
                fmarks = ",".join("?" * len(found_ids))
                shas = {
                    row["sha256"]
                    for row in db.execute(
                        f"SELECT sha256 FROM record_media WHERE record_id IN ({fmarks})",
                        found_ids,
                    )
                }
                db.execute(f"DELETE FROM records WHERE id IN ({fmarks})", found_ids)
                self._audit(
                    db,
                    audit_limit,
                    [
                        (
                            group_id,
                            row["id"],
                            row["content_hash"],
                            deleted_by,
                            now_iso(),
                            source,
                            None,
                            None,
                            1,
                        )
                        for row in rows
                    ],
                )
                return len(found_ids), self._orphan_media(db, shas)

        if not record_ids:
            return 0, []
        return await self._run(run)

    async def purge_expired_trash(
        self, retention_days: int
    ) -> tuple[int, list[tuple[str, str]]]:
        """清理回收站中超过保留天数的记录。"""
        if retention_days < 0:
            return 0, []
        cutoff = time.time() - retention_days * 86400

        def run() -> tuple[int, list[tuple[str, str]]]:
            from datetime import UTC, datetime

            cutoff_iso = datetime.fromtimestamp(cutoff, UTC).isoformat()
            with self._tx() as db:
                rows = db.execute(
                    "SELECT id FROM records WHERE deleted_at IS NOT NULL AND deleted_at <= ?",
                    (cutoff_iso,),
                ).fetchall()
                if not rows:
                    return 0, []
                ids = [row["id"] for row in rows]
                marks = ",".join("?" * len(ids))
                shas = {
                    row["sha256"]
                    for row in db.execute(
                        f"SELECT sha256 FROM record_media WHERE record_id IN ({marks})",
                        ids,
                    )
                }
                db.execute(f"DELETE FROM records WHERE id IN ({marks})", ids)
                return len(ids), self._orphan_media(db, shas)

        return await self._run(run)

    async def update_record_meta(
        self,
        group_id: str,
        record_id: str,
        *,
        note: str | None = None,
        tags: list[str] | None = None,
        starred: bool | None = None,
    ) -> QuoteRecord:
        """编辑记录的备注、标签或精选加星状态。"""

        def run() -> QuoteRecord:
            with self._tx() as db:
                row = db.execute(
                    "SELECT r.payload, r.starred, r.starred_at, r.note, r.deleted_at, r.deleted_by,"
                    " COALESCE(s.send_count, 0) AS send_count"
                    " FROM records r LEFT JOIN record_sends s ON s.record_id = r.id"
                    " WHERE r.group_id = ? AND r.id = ? AND r.deleted_at IS NULL",
                    (group_id, record_id),
                ).fetchone()
                if row is None:
                    raise StorageError("记录不存在或已删除")
                tags_map = self._fetch_tags(db, [record_id])
                record = self._row_record(row, tags_map)
                now = now_iso()
                if note is not None:
                    record.note = str(note).strip()[:500]
                if starred is not None:
                    record.starred = bool(starred)
                    record.starred_at = now if record.starred else None
                if tags is not None:
                    cleaned: dict[str, str] = {}
                    for raw in tags:
                        t = str(raw).strip()[:20]
                        norm = normalize_search(t)
                        if norm and len(cleaned) < 12:
                            cleaned.setdefault(norm, t)
                    record.tags = list(cleaned.values())
                    db.execute(
                        "DELETE FROM record_tags WHERE record_id = ?", (record_id,)
                    )
                    if cleaned:
                        db.executemany(
                            "INSERT INTO record_tags VALUES (?, ?, ?, ?)",
                            [(record_id, t, norm, now) for norm, t in cleaned.items()],
                        )
                db.execute(
                    "UPDATE records SET starred = ?, starred_at = ?, note = ?, note_norm = ?, payload = ?"
                    " WHERE id = ?",
                    (
                        int(record.starred),
                        record.starred_at,
                        record.note,
                        normalize_search(record.note),
                        json.dumps(
                            record.to_dict(), ensure_ascii=False, separators=(",", ":")
                        ),
                        record_id,
                    ),
                )
                return record

        return await self._run(run)

    async def update_record_payload(
        self, group_id: str, record: QuoteRecord, *, expected_hash: str
    ) -> QuoteRecord:
        """替换整条记录的 payload 与索引（用于修正转发节点作者 QQ 等编辑）。"""

        def run() -> QuoteRecord:
            with self._tx() as db:
                row = db.execute(
                    "SELECT content_hash FROM records WHERE group_id = ? AND id = ? AND deleted_at IS NULL",
                    (group_id, record.id),
                ).fetchone()
                if row is None or row["content_hash"] != expected_hash:
                    raise StorageError("记录内容已发生变化，请刷新页面后重试")
                if (
                    record.content_hash != expected_hash
                    and db.execute(
                        "SELECT 1 FROM records WHERE group_id = ? AND content_hash = ? AND deleted_at IS NULL AND id != ?",
                        (group_id, record.content_hash, record.id),
                    ).fetchone()
                ):
                    raise StorageError("修改后的内容与现有群典重复")
                index = record_index(record)
                db.execute(
                    "UPDATE records SET content_hash = ?, author_id = ?, source_sent_at = ?,"
                    " search_text = ?, payload = ? WHERE id = ?",
                    (
                        record.content_hash,
                        record.author.user_id if record.author else None,
                        record.source_sent_at,
                        index["search_text"],
                        json.dumps(
                            record.to_dict(), ensure_ascii=False, separators=(",", ":")
                        ),
                        record.id,
                    ),
                )
                db.execute(
                    "DELETE FROM record_participants WHERE record_id = ?", (record.id,)
                )
                db.executemany(
                    "INSERT INTO record_participants VALUES (?, ?, ?, ?)",
                    [(record.id, *item) for item in index["participants"]],
                )
                db.execute("DELETE FROM record_names WHERE record_id = ?", (record.id,))
                db.executemany(
                    "INSERT OR IGNORE INTO record_names VALUES (?, ?)",
                    [(record.id, name) for name in index["names"]],
                )
                return record

        return await self._run(run)

    async def replace_record(
        self,
        record: QuoteRecord | None,
        *,
        group_id: str,
        record_id: str,
        expected_hash: str,
        deleted_by: str,
        node_path: list[int],
        removed_nodes: int,
        audit_limit: int,
    ) -> list[tuple[str, str]]:
        """节点删除：用新内容替换记录（record 为 None 表示整条删除）。"""

        def run() -> list[tuple[str, str]]:
            with self._tx() as db:
                row = db.execute(
                    "SELECT content_hash FROM records WHERE group_id = ? AND id = ? AND deleted_at IS NULL",
                    (group_id, record_id),
                ).fetchone()
                if row is None or row["content_hash"] != expected_hash:
                    raise StorageError("记录内容已发生变化，请刷新页面后重试")
                shas = {
                    item["sha256"]
                    for item in db.execute(
                        "SELECT sha256 FROM record_media WHERE record_id = ?",
                        (record_id,),
                    )
                }
                db.execute("DELETE FROM records WHERE id = ?", (record_id,))
                if record is not None:
                    if db.execute(
                        "SELECT 1 FROM records WHERE group_id = ? AND content_hash = ? AND deleted_at IS NULL",
                        (group_id, record.content_hash),
                    ).fetchone():
                        raise StorageError(
                            "删除节点后内容与现有群典重复，请改为删除整条记录"
                        )
                    self._insert_record(db, record, {})
                self._audit(
                    db,
                    audit_limit,
                    [
                        (
                            group_id,
                            record_id,
                            expected_hash,
                            deleted_by,
                            now_iso(),
                            "page_node",
                            json.dumps(node_path),
                            removed_nodes,
                            int(record is None),
                        )
                    ],
                )
                return self._orphan_media(db, shas)

        return await self._run(run)

    async def replace_media_hashes(
        self,
        replacements: dict[str, MediaInfo],
        rehash_fn: Callable[[QuoteRecord], str],
    ) -> int:
        """存量媒体瘦身后单事务切换 sha256/mime/size，并更新关联记录的 payload 与哈希。"""
        if not replacements:
            return 0

        def run() -> int:
            now = now_iso()
            updated_records = 0
            with self._tx() as db:
                for new_info in replacements.values():
                    db.execute(
                        "INSERT INTO media (sha256, mime, size, created_at, verified_at)"
                        " VALUES (?, ?, ?, ?, ?) ON CONFLICT(sha256) DO UPDATE SET missing = 0,"
                        " verified_at = excluded.verified_at",
                        (new_info.sha256, new_info.mime, new_info.size, now, now),
                    )
                old_shas = list(replacements)
                marks = ",".join("?" * len(old_shas))
                rec_ids = [
                    r["record_id"]
                    for r in db.execute(
                        f"SELECT DISTINCT record_id FROM record_media WHERE sha256 IN ({marks})",
                        old_shas,
                    )
                ]
                for rec_id in rec_ids:
                    row = db.execute(
                        "SELECT group_id, payload, deleted_at FROM records WHERE id = ?",
                        (rec_id,),
                    ).fetchone()
                    if row is None:
                        continue
                    record = QuoteRecord.from_dict(json.loads(row["payload"]))
                    changed = False
                    for seg in record.iter_segments():
                        if seg.sha256 and seg.sha256 in replacements:
                            info = replacements[seg.sha256]
                            seg.sha256 = info.sha256
                            seg.mime = info.mime
                            seg.size = info.size
                            changed = True
                    if not changed:
                        continue
                    new_hash = rehash_fn(record)
                    if (
                        row["deleted_at"] is None
                        and db.execute(
                            "SELECT 1 FROM records WHERE group_id = ? AND content_hash = ? AND deleted_at IS NULL AND id != ?",
                            (row["group_id"], new_hash, rec_id),
                        ).fetchone()
                    ):
                        # 压缩后若恰好与另一条已存在记录完全一致，跳过替换该记录以免破坏唯一约束。
                        continue
                    record.content_hash = new_hash
                    db.execute(
                        "UPDATE records SET content_hash = ?, payload = ? WHERE id = ?",
                        (
                            new_hash,
                            json.dumps(
                                record.to_dict(),
                                ensure_ascii=False,
                                separators=(",", ":"),
                            ),
                            rec_id,
                        ),
                    )
                    db.execute(
                        "DELETE FROM record_media WHERE record_id = ?", (rec_id,)
                    )
                    db.executemany(
                        "INSERT OR IGNORE INTO record_media VALUES (?, ?)",
                        [(rec_id, sha) for sha in record.media_hashes()],
                    )
                    updated_records += 1
                self._orphan_media(db, set(old_shas))
            return updated_records

        return await self._run(run)

    # 记录读取 ---------------------------------------------------------

    async def get(
        self, group_id: str, record_id: str, *, include_deleted: bool = False
    ) -> QuoteRecord | None:
        def run() -> QuoteRecord | None:
            clause = "" if include_deleted else " AND r.deleted_at IS NULL"
            with self._read() as db:
                row = db.execute(
                    "SELECT r.payload, r.starred, r.starred_at, r.note, r.deleted_at, r.deleted_by,"
                    " COALESCE(s.send_count, 0) AS send_count"
                    f" FROM records r LEFT JOIN record_sends s ON s.record_id = r.id"
                    f" WHERE r.group_id = ? AND r.id = ?{clause}",
                    (group_id, record_id),
                ).fetchone()
                if row is None:
                    return None
                tags_map = self._fetch_tags(db, [record_id])
            return self._row_record(row, tags_map)

        return await self._run(run)

    async def load(self, record_ids: list[str]) -> list[QuoteRecord]:
        """按给定顺序加载记录。"""

        def run() -> list[QuoteRecord]:
            result: dict[str, QuoteRecord] = {}
            with self._read() as db:
                tags_map = self._fetch_tags(db, record_ids)
                for start in range(0, len(record_ids), 500):
                    chunk = record_ids[start : start + 500]
                    marks = ",".join("?" * len(chunk))
                    for row in db.execute(
                        "SELECT r.id, r.payload, r.starred, r.starred_at, r.note, r.deleted_at, r.deleted_by,"
                        " COALESCE(s.send_count, 0) AS send_count"
                        f" FROM records r LEFT JOIN record_sends s ON s.record_id = r.id"
                        f" WHERE r.id IN ({marks})",
                        chunk,
                    ):
                        result[row["id"]] = self._row_record(row, tags_map)
            return [result[item] for item in record_ids if item in result]

        return await self._run(run)

    async def candidates(
        self,
        group_id: str,
        *,
        user_id: str | None = None,
        partner_id: str | None = None,
        names: Iterable[str] = (),
        partner_names: Iterable[str] = (),
        include_broken: bool = False,
        needle: str = "",
        tag: str = "",
        only_starred: bool = False,
        excluded: Iterable[str] = (),
    ) -> tuple[list[str], int]:
        """候选记录 ID 与媒体缺失记录数；支持多词 AND、标签、精选、单人/双人筛选。"""
        names_list = sorted(set(names))
        partner_names_list = sorted(set(partner_names))
        hidden = sorted(set(excluded))
        terms = split_search_terms(needle)
        tag_norm = normalize_search(tag)

        def _user_clause(uid: str, aliases: list[str], params: list[Any]) -> str:
            marks = ",".join("?" * len(aliases))
            params.extend([uid, *aliases])
            return (
                "(EXISTS (SELECT 1 FROM record_participants p WHERE p.record_id = r.id"
                " AND p.user_id = ?)"
                + (
                    f" OR EXISTS (SELECT 1 FROM record_names n WHERE n.record_id = r.id"
                    f" AND n.name_norm IN ({marks}))"
                    if aliases
                    else ""
                )
                + ")"
            )

        def run() -> tuple[list[str], int]:
            where = ["r.group_id = ?", _ACTIVE]
            params: list[Any] = [group_id]
            if terms:
                clause, tparams = _multi_term_clause(
                    terms, ("r.search_text", "r.note_norm")
                )
                where.append(clause)
                params.extend(tparams)
            if tag_norm:
                where.append(
                    "EXISTS (SELECT 1 FROM record_tags t WHERE t.record_id = r.id AND t.tag_norm = ?)"
                )
                params.append(tag_norm)
            if only_starred:
                where.append("r.starred = 1")
            if hidden:
                where.append(
                    "NOT EXISTS (SELECT 1 FROM record_participants x"
                    " WHERE x.record_id = r.id"
                    f" AND x.user_id IN ({','.join('?' * len(hidden))}))"
                )
                params.extend(hidden)
            if user_id is not None:
                where.append(_user_clause(user_id, names_list, params))
            if partner_id is not None:
                where.append(_user_clause(partner_id, partner_names_list, params))
            with self._read() as db:
                rows = db.execute(
                    f"SELECT r.id, {_HEALTHY} AS healthy FROM records r"
                    f" WHERE {' AND '.join(where)} ORDER BY r.recorded_at, r.id",
                    params,
                ).fetchall()
            healthy = [row["id"] for row in rows if row["healthy"]]
            broken = len(rows) - len(healthy)
            return ([row["id"] for row in rows] if include_broken else healthy), broken

        return await self._run(run)

    async def find_by_prefix(self, group_id: str, prefix: str) -> list[QuoteRecord]:
        """按记录 ID 前缀走主键范围索引查找当前群的未删记录；最多返回两条。"""
        low = prefix.lower()
        high = _next_hex_prefix(low)

        def run() -> list[QuoteRecord]:
            with self._read() as db:
                if high is not None:
                    rows = db.execute(
                        "SELECT r.id, r.payload, r.starred, r.starred_at, r.note, r.deleted_at, r.deleted_by,"
                        " COALESCE(s.send_count, 0) AS send_count"
                        " FROM records r LEFT JOIN record_sends s ON s.record_id = r.id"
                        " WHERE r.id >= ? AND r.id < ? AND r.group_id = ? AND r.deleted_at IS NULL LIMIT 2",
                        (low, high, group_id),
                    ).fetchall()
                else:
                    rows = db.execute(
                        "SELECT r.id, r.payload, r.starred, r.starred_at, r.note, r.deleted_at, r.deleted_by,"
                        " COALESCE(s.send_count, 0) AS send_count"
                        " FROM records r LEFT JOIN record_sends s ON s.record_id = r.id"
                        " WHERE r.id >= ? AND r.group_id = ? AND r.deleted_at IS NULL LIMIT 2",
                        (low, group_id),
                    ).fetchall()
                tags_map = self._fetch_tags(db, [row["id"] for row in rows])
            return [self._row_record(row, tags_map) for row in rows]

        return await self._run(run)

    async def dated_candidates(
        self, group_id: str, excluded: Iterable[str] = ()
    ) -> list[tuple[str, str]]:
        """健康且未删记录的 (ID, 收录时间)，供按日期筛选。"""
        hidden = sorted(set(excluded))

        def run() -> list[tuple[str, str]]:
            where = f"r.group_id = ? AND {_ACTIVE} AND {_HEALTHY}"
            params: list[Any] = [group_id]
            if hidden:
                where += (
                    " AND NOT EXISTS (SELECT 1 FROM record_participants x"
                    " WHERE x.record_id = r.id"
                    f" AND x.user_id IN ({','.join('?' * len(hidden))}))"
                )
                params.extend(hidden)
            with self._read() as db:
                rows = db.execute(
                    f"SELECT r.id, r.recorded_at FROM records r WHERE {where}", params
                ).fetchall()
            return [(row["id"], row["recorded_at"]) for row in rows]

        return await self._run(run)

    async def recent_records(
        self, group_id: str, *, limit: int = 5, excluded: Iterable[str] = ()
    ) -> list[QuoteRecord]:
        """当前群最新收录的健康记录。"""
        hidden = sorted(set(excluded))

        def run() -> list[QuoteRecord]:
            where = ["r.group_id = ?", _ACTIVE, _HEALTHY]
            params: list[Any] = [group_id]
            if hidden:
                where.append(
                    "NOT EXISTS (SELECT 1 FROM record_participants x WHERE x.record_id = r.id"
                    f" AND x.user_id IN ({','.join('?' * len(hidden))}))"
                )
                params.extend(hidden)
            with self._read() as db:
                rows = db.execute(
                    "SELECT r.id, r.payload, r.starred, r.starred_at, r.note, r.deleted_at, r.deleted_by,"
                    " COALESCE(s.send_count, 0) AS send_count"
                    f" FROM records r LEFT JOIN record_sends s ON s.record_id = r.id"
                    f" WHERE {' AND '.join(where)} ORDER BY r.recorded_at DESC, r.id DESC LIMIT ?",
                    (*params, limit),
                ).fetchall()
                tags_map = self._fetch_tags(db, [r["id"] for r in rows])
            return [self._row_record(r, tags_map) for r in rows]

        return await self._run(run)

    async def hot_records(
        self, group_id: str, *, limit: int = 10, excluded: Iterable[str] = ()
    ) -> list[QuoteRecord]:
        """按被随机发送次数降序返回热门群典。"""
        hidden = sorted(set(excluded))

        def run() -> list[QuoteRecord]:
            where = ["r.group_id = ?", _ACTIVE, _HEALTHY, "s.send_count > 0"]
            params: list[Any] = [group_id]
            if hidden:
                where.append(
                    "NOT EXISTS (SELECT 1 FROM record_participants x WHERE x.record_id = r.id"
                    f" AND x.user_id IN ({','.join('?' * len(hidden))}))"
                )
                params.extend(hidden)
            with self._read() as db:
                rows = db.execute(
                    "SELECT r.id, r.payload, r.starred, r.starred_at, r.note, r.deleted_at, r.deleted_by,"
                    " s.send_count AS send_count"
                    f" FROM records r JOIN record_sends s ON s.record_id = r.id"
                    f" WHERE {' AND '.join(where)} ORDER BY s.send_count DESC, s.last_sent_at DESC LIMIT ?",
                    (*params, limit),
                ).fetchall()
                tags_map = self._fetch_tags(db, [r["id"] for r in rows])
            return [self._row_record(r, tags_map) for r in rows]

        return await self._run(run)

    async def list_tags(self, group_id: str) -> list[dict[str, Any]]:
        """列出当前群所有活跃记录的标签及计数。"""

        def run() -> list[dict[str, Any]]:
            with self._read() as db:
                rows = db.execute(
                    "SELECT MIN(t.tag) AS tag, COUNT(*) AS total"
                    " FROM record_tags t JOIN records r ON r.id = t.record_id"
                    " WHERE r.group_id = ? AND r.deleted_at IS NULL"
                    " GROUP BY t.tag_norm ORDER BY total DESC, tag ASC",
                    (group_id,),
                ).fetchall()
            return [{"tag": row["tag"], "count": int(row["total"])} for row in rows]

        return await self._run(run)

    async def group_authors(self, group_id: str) -> list[dict[str, Any]]:
        """当前群已有记录的参与作者列表（含最近昵称与计数），供管理页筛选下拉框。"""

        def run() -> list[dict[str, Any]]:
            with self._read() as db:
                rows = db.execute(
                    "SELECT p.user_id, COUNT(DISTINCT p.record_id) AS cnt,"
                    " MAX(r.recorded_at) AS latest_at"
                    " FROM record_participants p JOIN records r ON r.id = p.record_id"
                    " WHERE r.group_id = ? AND r.deleted_at IS NULL AND p.involved = 1"
                    " GROUP BY p.user_id ORDER BY cnt DESC, p.user_id ASC LIMIT 100",
                    (group_id,),
                ).fetchall()
                if not rows:
                    return []
                names: dict[str, str] = {}
                target_uids = {row["user_id"] for row in rows}
                # 为每位作者取一条最新参与的记录以提取昵称，兼容普通消息与合并转发节点。
                sample_rows = db.execute(
                    "SELECT p.user_id, r.payload FROM ("
                    " SELECT p.user_id, MAX(r.rowid) AS max_rid"
                    " FROM record_participants p JOIN records r ON r.id = p.record_id"
                    " WHERE r.group_id = ? AND r.deleted_at IS NULL AND p.involved = 1"
                    " GROUP BY p.user_id"
                    ") p JOIN records r ON r.rowid = p.max_rid",
                    (group_id,),
                ).fetchall()
                for srow in sample_rows:
                    uid = srow["user_id"]
                    if uid not in target_uids:
                        continue
                    try:
                        rec = QuoteRecord.from_dict(json.loads(srow["payload"]))
                    except (ValueError, TypeError):
                        continue
                    for author in rec.iter_authors():
                        if author.user_id == uid and author.nickname:
                            names[uid] = author.nickname
                            break
            return [
                {
                    "user_id": r["user_id"],
                    "nickname": names.get(r["user_id"]) or r["user_id"],
                    "count": int(r["cnt"]),
                }
                for r in rows
            ]

        return await self._run(run)

    # 随机发送历史 -----------------------------------------------------

    async def recent_sent(self, group_id: str, limit: int) -> list[str]:
        """当前群最近被随机发送的记录 ID，从新到旧。"""

        def run() -> list[str]:
            with self._read() as db:
                rows = db.execute(
                    "SELECT s.record_id FROM record_sends s JOIN records r ON r.id = s.record_id"
                    " WHERE s.group_id = ? AND r.deleted_at IS NULL"
                    " ORDER BY s.last_sent_at DESC LIMIT ?",
                    (group_id, limit),
                ).fetchall()
            return [row["record_id"] for row in rows]

        return await self._run(run)

    async def mark_sent(self, group_id: str, record_ids: Iterable[str]) -> None:
        ids = list(record_ids)

        def run() -> None:
            now = time.time()
            with self._tx() as db:
                db.executemany(
                    "INSERT INTO record_sends (record_id, group_id, last_sent_at)"
                    " SELECT id, group_id, ? FROM records WHERE id = ? AND group_id = ? AND deleted_at IS NULL"
                    " ON CONFLICT(record_id) DO UPDATE SET"
                    " last_sent_at = excluded.last_sent_at,"
                    " send_count = send_count + 1",
                    [(now, item, group_id) for item in ids],
                )

        if ids:
            await self._run(run)

    # 表情投票持久化 ---------------------------------------------------

    async def apply_reaction_vote(
        self,
        group_id: str,
        message_id: str,
        user_id: str,
        emoji_ids: Iterable[str],
        *,
        added: bool,
        threshold: int,
        event_count: int = 0,
        count_mode: str = "unique_voters",
        ttl_seconds: float = 3 * 86400,
    ) -> int | None:
        """持久化登记一次表情回应；首次达到阈值时返回有效票数并标记已触发。"""
        emojis = sorted({str(e) for e in emoji_ids if e not in (None, "")})
        if not emojis:
            return None

        def run() -> int | None:
            now = time.time()
            cutoff = now - ttl_seconds
            with self._tx() as db:
                if db.execute(
                    "SELECT 1 FROM reaction_triggered WHERE group_id = ? AND message_id = ?",
                    (group_id, message_id),
                ).fetchone():
                    return None
                if added:
                    db.executemany(
                        "INSERT INTO reaction_votes VALUES (?, ?, ?, ?, ?)"
                        " ON CONFLICT(group_id, message_id, user_id, emoji_id)"
                        " DO UPDATE SET updated_at = excluded.updated_at",
                        [(group_id, message_id, user_id, eid, now) for eid in emojis],
                    )
                else:
                    db.executemany(
                        "DELETE FROM reaction_votes WHERE group_id = ? AND message_id = ?"
                        " AND user_id = ? AND emoji_id = ?",
                        [(group_id, message_id, user_id, eid) for eid in emojis],
                    )
                (unique_cnt,) = db.execute(
                    "SELECT COUNT(DISTINCT user_id) FROM reaction_votes"
                    " WHERE group_id = ? AND message_id = ? AND updated_at >= ?",
                    (group_id, message_id, cutoff),
                ).fetchone()
                effective = (
                    max(int(unique_cnt), int(event_count))
                    if (added and count_mode == "event_count")
                    else int(unique_cnt)
                )
                if effective < threshold:
                    return None
                db.execute(
                    "INSERT OR IGNORE INTO reaction_triggered VALUES (?, ?, ?)",
                    (group_id, message_id, now),
                )
                return effective

        return await self._run(run)

    async def prune_reactions(self, ttl_seconds: float = 3 * 86400) -> int:
        def run() -> int:
            cutoff = time.time() - ttl_seconds
            with self._tx() as db:
                cur1 = db.execute(
                    "DELETE FROM reaction_votes WHERE updated_at < ?", (cutoff,)
                )
                cur2 = db.execute(
                    "DELETE FROM reaction_triggered WHERE triggered_at < ?", (cutoff,)
                )
            return int(cur1.rowcount or 0) + int(cur2.rowcount or 0)

        return await self._run(run)

    async def reaction_stats(self) -> dict[str, int]:
        def run() -> dict[str, int]:
            with self._read() as db:
                (active_msgs,) = db.execute(
                    "SELECT COUNT(DISTINCT group_id || ':' || message_id) FROM reaction_votes"
                ).fetchone()
                (total_votes,) = db.execute(
                    "SELECT COUNT(*) FROM reaction_votes"
                ).fetchone()
                (triggered,) = db.execute(
                    "SELECT COUNT(*) FROM reaction_triggered"
                ).fetchone()
            return {
                "active_messages": int(active_msgs),
                "total_votes": int(total_votes),
                "triggered": int(triggered),
            }

        return await self._run(run)

    # 竞猜积分 ---------------------------------------------------------

    async def record_guess_result(
        self, group_id: str, user_id: str, *, won: bool
    ) -> dict[str, int]:
        def run() -> dict[str, int]:
            now = now_iso()
            with self._tx() as db:
                row = db.execute(
                    "SELECT correct, played, streak, best_streak FROM guess_scores"
                    " WHERE group_id = ? AND user_id = ?",
                    (group_id, user_id),
                ).fetchone()
                correct = int(row["correct"]) if row else 0
                played = int(row["played"]) if row else 0
                streak = int(row["streak"]) if row else 0
                best = int(row["best_streak"]) if row else 0
                played += 1
                if won:
                    correct += 1
                    streak += 1
                    best = max(best, streak)
                else:
                    streak = 0
                db.execute(
                    "INSERT INTO guess_scores VALUES (?, ?, ?, ?, ?, ?, ?)"
                    " ON CONFLICT(group_id, user_id) DO UPDATE SET"
                    " correct = excluded.correct, played = excluded.played,"
                    " streak = excluded.streak, best_streak = excluded.best_streak,"
                    " updated_at = excluded.updated_at",
                    (group_id, user_id, correct, played, streak, best, now),
                )
            return {
                "correct": correct,
                "played": played,
                "streak": streak,
                "best_streak": best,
            }

        return await self._run(run)

    async def guess_ranking(
        self, group_id: str, limit: int = 10
    ) -> list[dict[str, Any]]:
        def run() -> list[dict[str, Any]]:
            with self._read() as db:
                rows = db.execute(
                    "SELECT user_id, correct, played, streak, best_streak FROM guess_scores"
                    " WHERE group_id = ? ORDER BY correct DESC, best_streak DESC, user_id ASC LIMIT ?",
                    (group_id, limit),
                ).fetchall()
            return [dict(row) for row in rows]

        return await self._run(run)

    # 机器人消息链接（用于引用回执快捷撤回 / 加星） ----------------------

    async def link_sent_message(
        self,
        group_id: str,
        bot_message_id: str,
        record_id: str,
        *,
        kind: str,
        operator_id: str | None = None,
    ) -> None:
        if not bot_message_id:
            return

        def run() -> None:
            with self._tx() as db:
                db.execute(
                    "INSERT OR REPLACE INTO sent_message_links VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        group_id,
                        str(bot_message_id),
                        record_id,
                        kind,
                        operator_id,
                        time.time(),
                    ),
                )

        await self._run(run)

    async def lookup_sent_message(
        self, group_id: str, bot_message_id: str
    ) -> dict[str, Any] | None:
        if not bot_message_id:
            return None

        def run() -> dict[str, Any] | None:
            with self._read() as db:
                row = db.execute(
                    "SELECT group_id, bot_message_id, record_id, kind, operator_id, created_at"
                    " FROM sent_message_links WHERE group_id = ? AND bot_message_id = ?",
                    (group_id, str(bot_message_id)),
                ).fetchone()
            return dict(row) if row else None

        return await self._run(run)

    async def prune_sent_links(self, ttl_seconds: float = 7 * 86400) -> int:
        def run() -> int:
            cutoff = time.time() - ttl_seconds
            with self._tx() as db:
                cur = db.execute(
                    "DELETE FROM sent_message_links WHERE created_at < ?", (cutoff,)
                )
            return int(cur.rowcount or 0)

        return await self._run(run)

    # 群会话 -----------------------------------------------------------

    async def group_sessions(self) -> dict[str, dict[str, str]]:
        def run() -> dict[str, dict[str, str]]:
            with self._read() as db:
                return {
                    row["group_id"]: {
                        "umo": row["umo"],
                        "platform_id": row["platform_id"],
                        "self_id": row["self_id"],
                    }
                    for row in db.execute("SELECT * FROM group_sessions")
                }

        return await self._run(run)

    async def save_group_session(
        self, group_id: str, umo: str, platform_id: str, self_id: str
    ) -> None:
        def run() -> None:
            with self._tx() as db:
                db.execute(
                    "INSERT INTO group_sessions VALUES (?, ?, ?, ?, ?)"
                    " ON CONFLICT(group_id) DO UPDATE SET umo = excluded.umo,"
                    " platform_id = excluded.platform_id, self_id = excluded.self_id,"
                    " updated_at = excluded.updated_at",
                    (group_id, umo, platform_id, self_id, now_iso()),
                )

        await self._run(run)

    async def backup_fingerprint(self) -> str:
        """记录与媒体未变化时指纹不变，用于跳过重复的自动备份。"""

        def run() -> str:
            with self._read() as db:
                (count, latest) = db.execute(
                    "SELECT COUNT(*), COALESCE(MAX(recorded_at), '') FROM records WHERE deleted_at IS NULL"
                ).fetchone()
                (audit,) = db.execute(
                    "SELECT COALESCE(MAX(id), 0) FROM audit_log"
                ).fetchone()
            return f"{count}|{latest}|{audit}"

        return await self._run(run)

    async def group_records(self, group_id: str) -> list[QuoteRecord]:
        """整群未删记录，仅用于低频操作（统计排行、别名影响预览、月报）。"""

        def run() -> list[QuoteRecord]:
            with self._read() as db:
                rows = db.execute(
                    "SELECT r.id, r.payload, r.starred, r.starred_at, r.note, r.deleted_at, r.deleted_by,"
                    " COALESCE(s.send_count, 0) AS send_count"
                    " FROM records r LEFT JOIN record_sends s ON s.record_id = r.id"
                    " WHERE r.group_id = ? AND r.deleted_at IS NULL ORDER BY r.recorded_at, r.id",
                    (group_id,),
                ).fetchall()
                tags_map = self._fetch_tags(db, [row["id"] for row in rows])
            return [self._row_record(row, tags_map) for row in rows]

        return await self._run(run)

    async def search(self, group_id: str, needle: str) -> list[QuoteRecord]:
        """按规范化多词 AND 检索正文与备注。"""
        terms = split_search_terms(needle)
        if not terms:
            return []

        def run() -> list[QuoteRecord]:
            clause, tparams = _multi_term_clause(
                terms, ("r.search_text", "r.note_norm")
            )
            with self._read() as db:
                rows = db.execute(
                    "SELECT r.id, r.payload, r.starred, r.starred_at, r.note, r.deleted_at, r.deleted_by,"
                    " COALESCE(s.send_count, 0) AS send_count"
                    f" FROM records r LEFT JOIN record_sends s ON s.record_id = r.id"
                    f" WHERE r.group_id = ? AND r.deleted_at IS NULL AND {clause}"
                    " ORDER BY r.recorded_at, r.id",
                    (group_id, *tparams),
                ).fetchall()
                tags_map = self._fetch_tags(db, [row["id"] for row in rows])
            return [self._row_record(row, tags_map) for row in rows]

        return await self._run(run)

    async def find_near_duplicates(
        self, group_id: str, *, threshold: float = 0.8, limit: int = 40
    ) -> list[dict[str, Any]]:
        """扫描同群同作者高相似度或被完整包含的疑似重复记录对。"""

        def run() -> list[dict[str, Any]]:
            with self._read() as db:
                rows = db.execute(
                    "SELECT id, type, author_id, recorded_at, search_text"
                    " FROM records WHERE group_id = ? AND deleted_at IS NULL AND length(search_text) >= 4"
                    " ORDER BY recorded_at ASC LIMIT 1000",
                    (group_id,),
                ).fetchall()
            items = [dict(r) for r in rows]
            pairs: list[dict[str, Any]] = []
            for i in range(len(items)):
                a = items[i]
                for j in range(i + 1, len(items)):
                    b = items[j]
                    if (
                        a["type"] == "message"
                        and b["type"] == "message"
                        and a["author_id"]
                        and b["author_id"]
                        and a["author_id"] != b["author_id"]
                    ):
                        continue
                    sim = text_similarity(a["search_text"], b["search_text"])
                    if sim >= threshold:
                        pairs.append(
                            {
                                "similarity": round(sim, 3),
                                "first": {
                                    "id": a["id"],
                                    "short_id": a["id"][:8],
                                    "type": a["type"],
                                    "recorded_at": a["recorded_at"],
                                    "excerpt": a["search_text"][:80],
                                },
                                "second": {
                                    "id": b["id"],
                                    "short_id": b["id"][:8],
                                    "type": b["type"],
                                    "recorded_at": b["recorded_at"],
                                    "excerpt": b["search_text"][:80],
                                },
                            }
                        )
                        if len(pairs) >= limit:
                            return pairs
            pairs.sort(key=lambda item: item["similarity"], reverse=True)
            return pairs

        return await self._run(run)

    async def page(
        self,
        group_id: str,
        *,
        record_type: str = "",
        has_image: bool | None = None,
        healthy: bool | None = None,
        only_starred: bool | None = None,
        author_id: str = "",
        tag: str = "",
        needle: str = "",
        sort: str = "recent",
        deleted: bool = False,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[tuple[QuoteRecord, bool]], int]:
        """管理页分页：支持回收站、作者/标签/精选筛选、排序与多词检索（无 json_extract）。"""
        terms = split_search_terms(needle)
        tag_norm = normalize_search(tag)
        order_by = {
            "oldest": "r.recorded_at ASC, r.id ASC",
            "source_time": "COALESCE(r.source_sent_at, r.recorded_at) DESC, r.id DESC",
            "hot": "COALESCE(s.send_count, 0) DESC, r.recorded_at DESC, r.id DESC",
        }.get(sort, "r.recorded_at DESC, r.id DESC")
        if deleted:
            order_by = "r.deleted_at DESC, r.id DESC"

        def run() -> tuple[list[tuple[QuoteRecord, bool]], int]:
            where = [
                "r.group_id = ?",
                "r.deleted_at IS NOT NULL" if deleted else _ACTIVE,
            ]
            params: list[Any] = [group_id]
            if record_type in {"message", "forward"}:
                where.append("r.type = ?")
                params.append(record_type)
            if has_image is not None:
                where.append("r.has_media = ?")
                params.append(int(has_image))
            if healthy is not None:
                where.append(_HEALTHY if healthy else f"NOT {_HEALTHY}")
            if only_starred is not None:
                where.append("r.starred = ?")
                params.append(int(only_starred))
            if author_id:
                where.append(
                    "EXISTS (SELECT 1 FROM record_participants p WHERE p.record_id = r.id"
                    " AND p.user_id = ? AND p.involved = 1)"
                )
                params.append(author_id)
            if tag_norm:
                where.append(
                    "EXISTS (SELECT 1 FROM record_tags t WHERE t.record_id = r.id AND t.tag_norm = ?)"
                )
                params.append(tag_norm)
            for term in terms:
                where.append(
                    "(instr(lower(r.id), ?) > 0 OR instr(r.search_text, ?) > 0"
                    " OR instr(r.note_norm, ?) > 0"
                    " OR EXISTS (SELECT 1 FROM record_participants p WHERE p.record_id = r.id"
                    " AND instr(p.user_id, ?) > 0)"
                    " OR EXISTS (SELECT 1 FROM record_names n WHERE n.record_id = r.id"
                    " AND instr(n.name_norm, ?) > 0)"
                    " OR EXISTS (SELECT 1 FROM record_tags t WHERE t.record_id = r.id"
                    " AND instr(t.tag_norm, ?) > 0))"
                )
                params.extend([term] * 6)
            clause = " AND ".join(where)
            with self._read() as db:
                (total,) = db.execute(
                    f"SELECT COUNT(*) FROM records r WHERE {clause}", params
                ).fetchone()
                rows = db.execute(
                    f"SELECT r.id, r.payload, r.starred, r.starred_at, r.note, r.deleted_at, r.deleted_by,"
                    f" COALESCE(s.send_count, 0) AS send_count, {_HEALTHY} AS healthy"
                    f" FROM records r LEFT JOIN record_sends s ON s.record_id = r.id"
                    f" WHERE {clause} ORDER BY {order_by} LIMIT ? OFFSET ?",
                    (*params, page_size, (page - 1) * page_size),
                ).fetchall()
                tags_map = self._fetch_tags(db, [row["id"] for row in rows])
            return [
                (self._row_record(row, tags_map), bool(row["healthy"])) for row in rows
            ], int(total)

        return await self._run(run)

    async def is_healthy(self, record_id: str) -> bool:
        def run() -> bool:
            with self._read() as db:
                row = db.execute(
                    f"SELECT {_HEALTHY} AS healthy FROM records r WHERE r.id = ?",
                    (record_id,),
                ).fetchone()
            return bool(row and row["healthy"])

        return await self._run(run)

    # 统计 -------------------------------------------------------------

    _SUMMARY = f"""
        SELECT r.group_id AS group_id,
               COUNT(*) AS total,
               SUM(r.type = 'message') AS messages,
               SUM(r.type = 'forward') AS forwards,
               SUM(r.has_media) AS with_images,
               SUM(r.starred) AS starred,
               SUM(NOT {_HEALTHY}) AS broken,
               MIN(r.recorded_at) AS earliest,
               MAX(r.recorded_at) AS latest
        FROM records r"""

    @staticmethod
    def _image_bytes(db: sqlite3.Connection, group_id: str) -> int:
        (value,) = db.execute(
            "SELECT COALESCE(SUM(size), 0) FROM media WHERE sha256 IN ("
            "SELECT rm.sha256 FROM record_media rm JOIN records r ON r.id = rm.record_id"
            " WHERE r.group_id = ? AND r.deleted_at IS NULL)",
            (group_id,),
        ).fetchone()
        return int(value)

    @staticmethod
    def _trash_count(db: sqlite3.Connection, group_id: str) -> int:
        (value,) = db.execute(
            "SELECT COUNT(*) FROM records WHERE group_id = ? AND deleted_at IS NOT NULL",
            (group_id,),
        ).fetchone()
        return int(value)

    @staticmethod
    def _summary_row(row: sqlite3.Row | None, group_id: str) -> dict[str, Any]:
        if row is None or not row["total"]:
            return {
                "group_id": group_id, "total": 0, "messages": 0, "forwards": 0,
                "with_images": 0, "starred": 0, "broken": 0, "earliest": None, "latest": None,
            }  # fmt: skip
        return {
            "group_id": row["group_id"],
            "total": int(row["total"]),
            "messages": int(row["messages"] or 0),
            "forwards": int(row["forwards"] or 0),
            "with_images": int(row["with_images"] or 0),
            "starred": int(row["starred"] or 0),
            "broken": int(row["broken"] or 0),
            "earliest": row["earliest"],
            "latest": row["latest"],
        }

    async def info(self, group_id: str) -> dict[str, Any]:
        """当前群统计，不返回正文。"""

        def run() -> dict[str, Any]:
            with self._read() as db:
                row = db.execute(
                    self._SUMMARY
                    + " WHERE r.group_id = ? AND r.deleted_at IS NULL GROUP BY r.group_id",
                    (group_id,),
                ).fetchone()
                result = self._summary_row(row, group_id)
                result["image_bytes"] = self._image_bytes(db, group_id)
                result["trash"] = self._trash_count(db, group_id)
            return result

        return await self._run(run)

    async def summaries(self) -> list[dict[str, Any]]:
        """全部群的统计（包含仅有回收站记录的群）。"""

        def run() -> list[dict[str, Any]]:
            with self._read() as db:
                rows = db.execute(
                    self._SUMMARY
                    + " WHERE r.deleted_at IS NULL GROUP BY r.group_id ORDER BY r.group_id"
                ).fetchall()
                by_group = {
                    row["group_id"]: self._summary_row(row, row["group_id"])
                    for row in rows
                }
                for (gid,) in db.execute(
                    "SELECT DISTINCT group_id FROM records WHERE deleted_at IS NOT NULL ORDER BY group_id"
                ):
                    by_group.setdefault(gid, self._summary_row(None, gid))
                result = [by_group[gid] for gid in sorted(by_group)]
                for item in result:
                    item["image_bytes"] = self._image_bytes(db, item["group_id"])
                    item["trash"] = self._trash_count(db, item["group_id"])
            return result

        return await self._run(run)

    async def count(self, group_id: str) -> int:
        def run() -> int:
            with self._read() as db:
                (value,) = db.execute(
                    "SELECT COUNT(*) FROM records WHERE group_id = ? AND deleted_at IS NULL",
                    (group_id,),
                ).fetchone()
            return int(value)

        return await self._run(run)

    async def existing_keys(self, group_id: str) -> tuple[set[str], set[str], int]:
        """导入预检用：当前群未删记录的内容哈希、记录 ID 与条数。"""

        def run() -> tuple[set[str], set[str], int]:
            with self._read() as db:
                rows = db.execute(
                    "SELECT id, content_hash FROM records WHERE group_id = ? AND deleted_at IS NULL",
                    (group_id,),
                ).fetchall()
            return (
                {row["content_hash"] for row in rows},
                {row["id"] for row in rows},
                len(rows),
            )

        return await self._run(run)

    async def all_record_ids(self) -> set[str]:
        def run() -> set[str]:
            with self._read() as db:
                return {row["id"] for row in db.execute("SELECT id FROM records")}

        return await self._run(run)

    async def export_rows(
        self, *, group_id: str | None = None
    ) -> list[tuple[str, str]]:
        """导出用：未删记录的 (group_id, payload JSON)，支持按单群过滤。"""

        def run() -> list[tuple[str, str]]:
            with self._read() as db:
                if group_id:
                    rows = db.execute(
                        "SELECT id, group_id, payload, starred, starred_at, note FROM records"
                        " WHERE group_id = ? AND deleted_at IS NULL ORDER BY recorded_at, id",
                        (group_id,),
                    ).fetchall()
                else:
                    rows = db.execute(
                        "SELECT id, group_id, payload, starred, starred_at, note FROM records"
                        " WHERE deleted_at IS NULL ORDER BY group_id, recorded_at, id"
                    ).fetchall()
                tags_map = self._fetch_tags(db, [r["id"] for r in rows])
                result: list[tuple[str, str]] = []
                for r in rows:
                    rec = self._row_record(r, tags_map)
                    result.append(
                        (
                            r["group_id"],
                            json.dumps(
                                rec.to_dict(), ensure_ascii=False, separators=(",", ":")
                            ),
                        )
                    )
                return result

        return await self._run(run)

    # 媒体 -------------------------------------------------------------

    async def media_usage(self) -> int:
        """群典媒体与头像缓存的合计字节数。"""

        def run() -> int:
            with self._read() as db:
                (media,) = db.execute(
                    "SELECT COALESCE(SUM(size), 0) FROM media"
                ).fetchone()
                (avatars,) = db.execute(
                    "SELECT COALESCE(SUM(size), 0) FROM avatars"
                ).fetchone()
            return int(media) + int(avatars)

        return await self._run(run)

    async def media_rows(
        self, hashes: Iterable[str] | None = None
    ) -> dict[str, dict[str, Any]]:
        """媒体登记信息；hashes 为 None 时返回全部。"""
        wanted = None if hashes is None else sorted(set(hashes))

        def run() -> dict[str, dict[str, Any]]:
            with self._read() as db:
                if wanted is None:
                    rows = db.execute("SELECT * FROM media").fetchall()
                else:
                    rows = []
                    for start in range(0, len(wanted), 500):
                        chunk = wanted[start : start + 500]
                        rows.extend(
                            db.execute(
                                f"SELECT * FROM media WHERE sha256 IN ({','.join('?' * len(chunk))})",
                                chunk,
                            )
                        )
            return {row["sha256"]: dict(row) for row in rows}

        return await self._run(run)

    async def group_media_hashes(self, group_id: str) -> set[str]:
        def run() -> set[str]:
            with self._read() as db:
                return {
                    row["sha256"]
                    for row in db.execute(
                        "SELECT DISTINCT rm.sha256 FROM record_media rm"
                        " JOIN records r ON r.id = rm.record_id"
                        " WHERE r.group_id = ? AND r.deleted_at IS NULL",
                        (group_id,),
                    )
                }

        return await self._run(run)

    async def set_media_state(
        self, states: dict[str, bool], *, verified: bool = False
    ) -> None:
        """批量更新媒体缺失标记；verified 时同时刷新校验时间。"""

        def run() -> None:
            now = now_iso()
            with self._tx() as db:
                for sha256, missing in states.items():
                    if verified:
                        db.execute(
                            "UPDATE media SET missing = ?, verified_at = ? WHERE sha256 = ?",
                            (int(missing), now, sha256),
                        )
                    else:
                        db.execute(
                            "UPDATE media SET missing = ? WHERE sha256 = ?",
                            (int(missing), sha256),
                        )

        if states:
            await self._run(run)

    async def referenced_user_ids(self) -> set[str]:
        """全部未删记录中出现过的 QQ（含回复作者），用于头像清理。"""

        def run() -> set[str]:
            with self._read() as db:
                return {
                    row["user_id"]
                    for row in db.execute(
                        "SELECT DISTINCT p.user_id FROM record_participants p"
                        " JOIN records r ON r.id = p.record_id WHERE r.deleted_at IS NULL"
                    )
                }

        return await self._run(run)

    # 头像索引 ---------------------------------------------------------

    async def avatar_rows(self) -> dict[str, dict[str, Any]]:
        def run() -> dict[str, dict[str, Any]]:
            with self._read() as db:
                return {
                    row["user_id"]: dict(row)
                    for row in db.execute("SELECT * FROM avatars")
                }

        return await self._run(run)

    async def avatar_upsert(self, rows: dict[str, tuple[float, float, int]]) -> None:
        """写入头像索引：user_id → (fetched_at, last_used, size)。"""

        def run() -> None:
            with self._tx() as db:
                db.executemany(
                    "INSERT INTO avatars VALUES (?, ?, ?, ?) ON CONFLICT(user_id) DO UPDATE SET"
                    " fetched_at = excluded.fetched_at, last_used = excluded.last_used,"
                    " size = excluded.size",
                    [(user_id, *values) for user_id, values in rows.items()],
                )

        if rows:
            await self._run(run)

    async def avatar_delete(self, user_ids: Iterable[str]) -> None:
        ids = list(user_ids)

        def run() -> None:
            with self._tx() as db:
                db.executemany(
                    "DELETE FROM avatars WHERE user_id = ?", [(item,) for item in ids]
                )

        if ids:
            await self._run(run)

    # 审计 -------------------------------------------------------------

    async def audit_entries(
        self,
        *,
        group_id: str = "",
        operator: str = "",
        source: str = "",
        page: int = 1,
        page_size: int = 50,
    ) -> tuple[list[dict[str, Any]], int, dict[str, int]]:
        """按条件分页读取审计；返回当前页、筛选后总数与全部审计的来源计数。"""

        def run() -> tuple[list[dict[str, Any]], int, dict[str, int]]:
            where: list[str] = []
            params: list[Any] = []
            if group_id:
                where.append("instr(group_id, ?) > 0")
                params.append(group_id)
            if operator:
                where.append("instr(lower(deleted_by), ?) > 0")
                params.append(operator.lower())
            if source:
                where.append("source = ?")
                params.append(source)
            clause = f" WHERE {' AND '.join(where)}" if where else ""
            with self._read() as db:
                (total,) = db.execute(
                    f"SELECT COUNT(*) FROM audit_log{clause}", params
                ).fetchone()
                rows = db.execute(
                    f"SELECT * FROM audit_log{clause} ORDER BY id DESC LIMIT ? OFFSET ?",
                    (*params, page_size, (page - 1) * page_size),
                ).fetchall()
                counts = {
                    row["source"]: int(row["total"])
                    for row in db.execute(
                        "SELECT source, COUNT(*) AS total FROM audit_log GROUP BY source"
                    )
                }
            result = []
            for row in rows:
                item = {
                    key: row[key]
                    for key in (
                        "group_id",
                        "record_id",
                        "content_hash",
                        "deleted_by",
                        "deleted_at",
                        "source",
                    )
                }
                if row["node_path"] is not None:
                    item["node_path"] = json.loads(row["node_path"])
                    item["removed_nodes"] = row["removed_nodes"]
                    item["record_deleted"] = bool(row["record_deleted"])
                result.append(item)
            return result, int(total), counts

        return await self._run(run)

    async def import_audit(self, entries: list[dict[str, Any]]) -> None:
        """旧版 audit.json 迁移。"""

        def run() -> None:
            with self._tx() as db:
                db.executemany(
                    "INSERT INTO audit_log (group_id, record_id, content_hash, deleted_by,"
                    " deleted_at, source, node_path, removed_nodes, record_deleted)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        (
                            str(item.get("group_id") or ""),
                            str(item.get("record_id") or ""),
                            str(item.get("content_hash") or ""),
                            str(item.get("deleted_by") or ""),
                            str(item.get("deleted_at") or ""),
                            str(item.get("source") or ""),
                            json.dumps(item["node_path"])
                            if isinstance(item.get("node_path"), list)
                            else None,
                            item.get("removed_nodes"),
                            None
                            if item.get("record_deleted") is None
                            else int(bool(item["record_deleted"])),
                        )
                        for item in entries
                        if isinstance(item, dict)
                    ],
                )

        if entries:
            await self._run(run)

    # 群级设置 ---------------------------------------------------------

    async def group_settings(
        self,
    ) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, list[str]]]]:
        """读取群级覆盖与作者别名。"""

        def run() -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, list[str]]]]:
            with self._read() as db:
                overrides = {
                    row["group_id"]: json.loads(row["value"])
                    for row in db.execute("SELECT group_id, value FROM group_overrides")
                }
                aliases: dict[str, dict[str, list[str]]] = {}
                for row in db.execute(
                    "SELECT group_id, user_id, alias FROM author_aliases ORDER BY group_id, position"
                ):
                    aliases.setdefault(row["group_id"], {}).setdefault(
                        row["user_id"], []
                    ).append(row["alias"])
            return overrides, aliases

        return await self._run(run)

    async def save_group_settings(
        self,
        overrides: dict[str, dict[str, Any]],
        aliases: dict[str, dict[str, list[str]]],
    ) -> None:
        """整体替换群级覆盖与作者别名（调用方已校验）。"""

        def run() -> None:
            now = now_iso()
            with self._tx() as db:
                db.execute("DELETE FROM group_overrides")
                db.executemany(
                    "INSERT INTO group_overrides VALUES (?, ?, ?)",
                    [
                        (group_id, json.dumps(value, ensure_ascii=False), now)
                        for group_id, value in overrides.items()
                        if value
                    ],
                )
                db.execute("DELETE FROM author_aliases")
                rows = []
                for group_id, targets in aliases.items():
                    position = 0
                    for user_id, values in targets.items():
                        for alias in values:
                            rows.append(
                                (
                                    group_id,
                                    user_id,
                                    alias,
                                    normalize_search(alias),
                                    position,
                                )
                            )
                            position += 1
                db.executemany(
                    "INSERT INTO author_aliases VALUES (?, ?, ?, ?, ?)", rows
                )

        await self._run(run)


def _split_sql(script: str) -> list[str]:
    """按分号拆分迁移脚本；脚本中不使用触发器等含内部分号的语句。"""
    lines = [line for line in script.splitlines() if not line.strip().startswith("--")]
    return [
        statement.strip()
        for statement in "\n".join(lines).split(";")
        if statement.strip()
    ]
