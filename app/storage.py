"""成品音频的存储与生命周期管理。

存储约束：
- 一批成品（一次上传的 WAV）只在 ``audio_blobs`` 中存 **一份** 原始 WAV；
- 每句成品 ``deliverables`` 只记录 ``[sample_start, sample_end)`` 采样帧区间，
  下载时按区间裁剪，绝不按句复制整份录音。

生命周期：
- 正在下载的成品通过进程内读计数 ``_readers`` 保护；替换成品后，若旧音频
  已不被任何成品引用，则等正在使用它的下载结束后再从数据库删除；
- 进程重启时扫描并清理无引用残留（重启后仍被引用的成品照常可取）；
- ``os`` 级文件不参与：WAV 存在 SQLite 中，删除行即释放，WAL 会保证在途
  读事务仍能看到开始时的版本。
"""

from __future__ import annotations

import threading
from typing import Any

from . import db as dbmod


class AudioStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._readers: dict[int, int] = {}
        self._pending_free: set[int] = set()

    # ------------------------------------------------------------------ #
    # 下载快照
    # ------------------------------------------------------------------ #
    def open_snapshot(
        self, conn: Any, meeting_id: int, statement_no: int
    ) -> Any | None:
        """在调用方连接上开启读事务，取成品/音频元数据并登记读计数。

        必须先登记再返回：上传替换成品后的清理会拿同一把锁判断读计数，
        因此不会出现"刚取到旧成品、旧音频已被删"的窗口。
        """
        with self._lock:
            conn.execute("BEGIN")
            row = conn.execute(
                "SELECT d.statement_no, d.audio_blob_id, d.sample_start, "
                "d.sample_end, d.created_at, "
                "b.nchannels, b.sampwidth, b.framerate, b.nframes "
                "FROM deliverables d "
                "JOIN audio_blobs b ON b.id = d.audio_blob_id "
                "WHERE d.meeting_id=? AND d.statement_no=?",
                (meeting_id, statement_no),
            ).fetchone()
            if row is not None:
                blob_id = row["audio_blob_id"]
                self._readers[blob_id] = self._readers.get(blob_id, 0) + 1
            return row

    def release(self, blob_id: int) -> None:
        """下载结束（含异常/中断）时释放读计数。"""
        should_delete = False
        with self._lock:
            count = self._readers.get(blob_id, 0) - 1
            if count > 0:
                self._readers[blob_id] = count
            else:
                self._readers.pop(blob_id, None)
                should_delete = blob_id in self._pending_free
                self._pending_free.discard(blob_id)
        if should_delete:
            self._delete_unreferenced([blob_id])

    # ------------------------------------------------------------------ #
    # 旧音频释放
    # ------------------------------------------------------------------ #
    def free_when_unreferenced(self, blob_ids: set[int] | list[int]) -> None:
        """成品替换提交后调用：旧音频若无下载在途且已无成品引用则删除。"""
        delete_now: list[int] = []
        with self._lock:
            for blob_id in set(blob_ids):
                if self._readers.get(blob_id, 0) > 0:
                    self._pending_free.add(blob_id)
                else:
                    delete_now.append(blob_id)
        if delete_now:
            self._delete_unreferenced(delete_now)

    def _delete_unreferenced(self, blob_ids: list[int]) -> int:
        """条件删除：只有确实没有 deliverables 引用时才删（防并发误删）。"""
        conn = dbmod.connect()
        deleted = 0
        try:
            with dbmod.transaction(conn):
                for blob_id in blob_ids:
                    cur = conn.execute(
                        "DELETE FROM audio_blobs WHERE id=? AND NOT EXISTS ("
                        "SELECT 1 FROM deliverables WHERE audio_blob_id=?)",
                        (blob_id, blob_id),
                    )
                    deleted += cur.rowcount
        finally:
            conn.close()
        return deleted

    def sweep_orphans(self) -> int:
        """启动时清理重启前遗留的无引用音频。"""
        conn = dbmod.connect()
        try:
            rows = conn.execute(
                "SELECT b.id FROM audio_blobs b WHERE NOT EXISTS ("
                "SELECT 1 FROM deliverables d WHERE d.audio_blob_id=b.id)"
            ).fetchall()
            ids = [r["id"] for r in rows]
        finally:
            conn.close()
        return self._delete_unreferenced(ids) if ids else 0

    # ------------------------------------------------------------------ #
    # 观测（测试/诊断）
    # ------------------------------------------------------------------ #
    def active_readers(self, blob_id: int) -> int:
        with self._lock:
            return self._readers.get(blob_id, 0)

    def pending_free_ids(self) -> set[int]:
        with self._lock:
            return set(self._pending_free)

    def is_free_deferred(self, blob_id: int) -> bool:
        """有下载在途、删除已推迟到下载结束。"""
        with self._lock:
            return (
                blob_id in self._pending_free
                and self._readers.get(blob_id, 0) > 0
            )
